"""V22 pushrod jobs and status on the single Modbus RTU bus."""

from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import re
import tempfile
import termios
import threading
import time
from typing import NamedTuple


# Use the same RTU implementation as the standalone P2 bench command.
_bench_file = Path(__file__).resolve().parents[1] / "ant11-p2" / "p2_bench.py"
_spec = importlib.util.spec_from_file_location("v22_p2_bench", _bench_file)
bench = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench)

POLL_INTERVAL = 0.2
PAGE_TIMEOUT = 3.0
POSITION_TOLERANCE = 1
START_GRACE = 2.0
MOTION_TIMEOUT = 30.0
SERIAL_ERRORS = (OSError, termios.error)
BUS_ERRORS = (bench.BenchError,) + SERIAL_ERRORS


class Group(NamedTuple):
    key: str
    label: str
    box: str
    station: int
    p2: bool


GROUPS = (
    Group("left", "左门", "10722 · ANT11-P2", 5, True),
    Group("inside", "内部", "双路同步盒", 7, False),
    Group("front", "前门", "10724 · ANT11-P1", 8, False),
    Group("right", "右门", "10723 · ANT11-P2", 6, True),
)
BY_KEY = {group.key: group for group in GROUPS}


class Conflict(Exception):
    pass


class ActionError(Exception):
    pass


def validate_targets(targets):
    if not isinstance(targets, dict) or targets.keys() != BY_KEY.keys():
        raise ValueError("请提交四组推杆目标。")
    for value in targets.values():
        if value is not None and (type(value) is not int or not 0 <= value <= 65535):
            raise ValueError("目标须为空或 0～65535 的整数毫米值。")
    return dict(targets)


def save_atomically(path, targets):
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                         dir=path.parent, delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(targets, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class SimulatedBus:
    """Four independent P2-like devices with motion based on elapsed time."""

    def __init__(self):
        self.positions = {group.station: 0 for group in GROUPS}
        self.targets = dict(self.positions)
        self.started = {}

    def exchange(self, station, function, address, value):
        position = self.positions[station]
        target = self.targets[station]
        if station in self.started:
            elapsed = time.monotonic() - self.started[station][1]
            position = min(target, self.started[station][0] + int(elapsed * 120))
            self.positions[station] = position
            if position == target:
                self.started.pop(station)
        if (function, address, value) == (0x04, 0, 5):
            return (int(position == 230), int(position == 0), position,
                    int(station in self.started), 0)
        if (function, address, value) == (0x03, 1, 3):
            return (230, 0, 1)
        if (function, address) == (0x06, bench.TARGET4_REGISTER):
            self.targets[station] = value
        elif (function, address, value) == (0x05, bench.RUN_TARGET4_COIL, 0xFF00):
            self.started[station] = (position, time.monotonic())
        elif (function, address, value) == (0x05, bench.STOP_COIL, 0xFF00):
            self.started.pop(station, None)
        else:
            raise bench.BenchError("模拟控制盒不支持该请求")


class PushrodPanel:
    def __init__(self, port, mode, targets_path=None):
        self.port = port
        self.mode = mode
        self.simulator = SimulatedBus() if mode == "simulate" else None
        if targets_path is None:
            state_dir = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
            name = "pushrod-targets.sim.json" if self.simulator else "pushrod-targets.json"
            targets_path = state_dir / "v22-motor-panel" / name
        self.targets_path = targets_path
        self.targets = dict.fromkeys(BY_KEY)
        self.config_error = ""
        try:
            self.targets = validate_targets(json.loads(targets_path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            self.config_error = "目标配置读取失败，请重新保存网页中的目标。"

        self.condition = threading.Condition()
        self.rows = {
            group.key: dict(group._asdict(), link="checking", status=None,
                            error="", action="idle")
            for group in GROUPS
        }
        self.pending = None
        self.stage = "idle"
        self.message = ""
        self.bus_error = ""
        self.page = None
        self.page_deadline = 0.0
        self.cancel_requested = False
        self.closed = False
        self.worker = threading.Thread(target=self.run, name="v22-rs485", daemon=True)
        self.worker.start()

    def supports_motion(self, group):
        return self.mode == "simulate" or (self.mode == "live" and group.p2)

    def save_targets(self, targets):
        targets = validate_targets(targets)
        with self.condition:
            if self.stage != "idle":
                raise Conflict("动作进行中，请停止后再保存。")
            save_atomically(self.targets_path, targets)
            self.targets = targets
            self.config_error = ""
            for row in self.rows.values():
                if row["action"] == "reached":
                    row["action"] = "idle"

    def submit(self, key, page):
        if not isinstance(key, str) or (key not in BY_KEY and key != "both"):
            raise ValueError("推杆动作无效。")
        if not re.fullmatch(r"[0-9a-f]{32}", page or ""):
            raise ValueError("请刷新控制页再启动推杆。")
        groups = (BY_KEY["left"], BY_KEY["right"]) if key == "both" else (BY_KEY[key],)
        with self.condition:
            if self.mode == "observe":
                raise Conflict("实物只读模式禁止推杆运动。")
            if self.stage != "idle":
                raise Conflict("已有推杆动作正在执行。")
            for group in groups:
                if not self.supports_motion(group):
                    raise Conflict(f"{group.label}控制盒的写入协议待确认。")
                if self.targets[group.key] is None:
                    raise Conflict(f"请先保存{group.label}目标。")
            self.pending = tuple((group, self.targets[group.key]) for group in groups)
            for group in groups:
                self.rows[group.key]["action"] = "checking"
            self.stage = "starting"
            self.message = "正在检查所选控制盒"
            self.page = page
            self.page_deadline = time.monotonic() + PAGE_TIMEOUT
            self.condition.notify_all()

    def stop(self):
        with self.condition:
            if self.stage != "idle":
                self.cancel_requested = True
                self.stage = "stopping"
                self.message = "正在停止推杆"
                self.condition.notify_all()

    def state(self, page=None):
        with self.condition:
            now = time.monotonic()
            if self.page is not None and page == self.page and now < self.page_deadline:
                self.page_deadline = now + PAGE_TIMEOUT
            groups = []
            for group in GROUPS:
                row = dict(self.rows[group.key])
                status = row["status"]
                row["status"] = status._asdict() if status else None
                row["target"] = self.targets[group.key]
                row["can_extend"] = bool(self.supports_motion(group) and status
                                         and status.motion == 0 and status.alarm == 0)
                groups.append(row)
            return dict(mode=self.mode, port=self.port, stage=self.stage, groups=groups,
                        message=self.message, error=self.bus_error or self.config_error)

    @contextmanager
    def bus(self):
        if self.simulator:
            yield self.simulator.exchange
        else:
            with bench.serial_port(self.port) as fd:
                yield lambda station, function, address, value: bench.exchange(
                    fd, function, address, value, station=station,
                )

    def read_status(self, exchange, group):
        status = None
        error = ""
        try:
            values = exchange(group.station, 0x04, 0, 5)
            if not group.p2 and not self.simulator:
                link = "unverified"
            else:
                status = bench.Status(*values)
                link = "online"
        except bench.ModbusTimeout as exc:
            link, error = "no_reply", str(exc)
        except bench.BenchError as exc:
            link, error = "protocol_error", str(exc)
        with self.condition:
            row = self.rows[group.key]
            row.update(link=link, status=status, error=error)
            if row["action"] == "stop_unconfirmed" and status and status.motion == 0:
                row["action"] = "stopped"
        return status

    def mark(self, group, action):
        with self.condition:
            self.rows[group.key]["action"] = action

    def set_bus_error(self, error):
        with self.condition:
            self.bus_error = str(error)
            if self.bus_error:
                for row in self.rows.values():
                    row.update(link="port_error", status=None, error=self.bus_error)

    def scan(self):
        with self.bus() as exchange:
            self.set_bus_error("")
            for group in GROUPS:
                with self.condition:
                    if self.pending or self.closed:
                        break
                self.read_status(exchange, group)

    def check_action(self):
        with self.condition:
            if self.cancel_requested or self.closed:
                raise ActionError("推杆动作已取消")
            if time.monotonic() >= self.page_deadline:
                raise ActionError("控制页失联，推杆动作已取消")

    def checked_status(self, exchange, group, allowed_motion):
        self.check_action()
        status = self.read_status(exchange, group)
        if status is None:
            raise ActionError(f"{group.label}未收到有效状态")
        if status.alarm:
            raise ActionError(f"{group.label}告警 0x{status.alarm:04X}")
        if status.motion not in allowed_motion:
            raise ActionError(f"{group.label}未就绪，运动状态 0x{status.motion:04X}")
        return status

    def prepare(self, exchange, job):
        moves = []
        for group, target in job:
            status = self.checked_status(exchange, group, (0,))
            upper, lower, _sensor_enable = exchange(group.station, 0x03, 1, 3)
            if lower >= upper or not lower <= target <= upper:
                raise ActionError(f"{group.label}目标 {target} mm 超出有效限位 {lower}～{upper} mm")
            if abs(status.position_mm - target) <= POSITION_TOLERANCE:
                self.mark(group, "reached")
            elif target < status.position_mm:
                raise ActionError(f"{group.label}目标低于当前位置")
            else:
                moves.append((group, target))
        for group, target in moves:
            self.check_action()
            exchange(group.station, 0x06, bench.TARGET4_REGISTER, target)
        return moves

    def monitor(self, exchange, job, moves):
        remaining = {group for group, _target in moves}
        settled = {}
        started = time.monotonic()
        while remaining:
            if time.monotonic() - started >= MOTION_TIMEOUT:
                raise ActionError("推杆到位超时")
            for group, target in job:
                moving = group in remaining
                status = self.checked_status(exchange, group, (0, 1) if moving else (0,))
                within = abs(status.position_mm - target) <= POSITION_TOLERANCE
                if not moving:
                    if not within:
                        raise ActionError(f"{group.label}偏离已确认的目标位置")
                    continue
                if status.motion != 0:
                    settled.pop(group, None)
                    self.mark(group, "moving")
                    continue
                if not within and time.monotonic() - started < START_GRACE:
                    settled.pop(group, None)
                    continue
                if settled.get(group) == within:
                    if not within:
                        raise ActionError(f"{group.label}提前停止，位置 {status.position_mm} mm")
                    self.mark(group, "reached")
                    remaining.remove(group)
                settled[group] = within
            if remaining:
                with self.condition:
                    self.condition.wait_for(lambda: self.cancel_requested, timeout=POLL_INTERVAL)
        self.check_action()

    def stop_attempted(self, exchange, attempted):
        with self.condition:
            self.stage = "stopping"
        for group in attempted:
            self.mark(group, "stopping")
            try:
                exchange(group.station, 0x05, bench.STOP_COIL, 0xFF00)
            except BUS_ERRORS:
                pass
        for group in attempted:
            try:
                status = self.read_status(exchange, group)
            except SERIAL_ERRORS:
                status = None
            self.mark(group, "stopped" if status and status.motion == 0 else "stop_unconfirmed")

    def execute(self, exchange, job):
        attempted = []
        try:
            moves = self.prepare(exchange, job)
            for group, _target in moves:
                self.check_action()
                # The controller may start even if its write response is lost.
                attempted.append(group)
                exchange(group.station, 0x05, bench.RUN_TARGET4_COIL, 0xFF00)
                self.mark(group, "accepted")
            with self.condition:
                if moves and not self.cancel_requested:
                    self.stage = "moving"
                    self.message = "启动指令已收到应答，等待到位反馈"
            self.monitor(exchange, job, moves)
            with self.condition:
                self.message = "所选推杆均已确认到位"
        except (ActionError, *BUS_ERRORS) as error:
            with self.condition:
                self.message = str(error)
                for group, _target in job:
                    row = self.rows[group.key]
                    if row["action"] != "reached":
                        row["action"] = "failed"
            if attempted:
                self.stop_attempted(exchange, attempted)

    def run(self):
        while True:
            with self.condition:
                if self.closed:
                    return
                job, self.pending = self.pending, None
            try:
                if job:
                    self.check_action()
                    with self.bus() as exchange:
                        self.set_bus_error("")
                        self.execute(exchange, job)
                else:
                    self.scan()
            except (ActionError, *SERIAL_ERRORS) as error:
                if not isinstance(error, ActionError):
                    self.set_bus_error(error)
                if job:
                    with self.condition:
                        self.message = str(error)
                        for group, _target in job:
                            self.rows[group.key]["action"] = "failed"
            finally:
                if job:
                    with self.condition:
                        self.stage, self.page = "idle", None
                        self.cancel_requested = False
            with self.condition:
                self.condition.wait_for(lambda: self.pending or self.closed, timeout=1.0)

    def close(self):
        with self.condition:
            self.closed = self.cancel_requested = True
            self.condition.notify_all()
        self.worker.join(timeout=5)
