#!/usr/bin/env python3
"""Loopback web controls for the V22 VER=2 UART bench."""
import argparse
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import signal
import termios
import threading
import time

from stepper_bench import (
    BenchClient, BenchError, Code, Op, Phase, SerialLink, Snapshot, State,
    DEFAULT_HZ, LEGACY_OPEN_PULSES, MAX_HZ, MAX_OPEN_PULSES, SPEED_CONTROL, STOP_LATCH,
    code_name, open_pulse_limit, serial_port,
)
from pushrod_control import Conflict as PushrodConflict, PushrodPanel


PAGE_TIMEOUT = 3.0


class StopRequested(Exception):
    pass


class Conflict(Exception):
    pass


class PanelLink(SerialLink):
    """Let the UART worker stop waiting without another thread using the port."""

    def __init__(self, fd, stopping, on_motion_reply):
        super().__init__(fd)
        self.stopping = stopping
        self.on_motion_reply = on_motion_reply
        self.motion_key = None
        self.motion_done = False

    def send(self, frame):
        if self.stopping():
            raise StopRequested()
        super().send(frame)
        if frame.op == Op.OPEN:
            self.motion_key = frame.key
            self.motion_done = False

    def receive(self, deadline):
        while True:
            if self.stopping():
                raise StopRequested()
            frame = super().receive(min(deadline, time.monotonic() + 0.015))
            if frame is not None:
                if frame.key == self.motion_key:
                    status = Snapshot.decode(frame.data)
                    self.motion_done = status.phase == Phase.DONE and status.code == Code.OK
                    self.on_motion_reply(status)
                return frame
            if time.monotonic() >= deadline:
                return None


def movement(body):
    target = body.get("target")
    pulses = body.get("pulses")
    speed_hz = body.get("speed_hz", DEFAULT_HZ)
    right, left = body.get("right"), body.get("left")
    if target not in ("right", "left", "both"):
        raise ValueError("请选择右侧、左侧或双轴。")
    if type(pulses) is not int or not 1 <= pulses <= MAX_OPEN_PULSES:
        raise ValueError(f"每轴总脉冲数必须是 1～{MAX_OPEN_PULSES} 的整数。")
    if type(speed_hz) is not int or not DEFAULT_HZ <= speed_hz <= MAX_HZ:
        raise ValueError(f"速度范围为 {DEFAULT_HZ}～{MAX_HZ} Hz。")
    if right not in ("cw", "ccw") or left not in ("cw", "ccw"):
        raise ValueError("请选择顺时针或逆时针。")
    axis = {"right": 1, "left": 2, "both": 3}[target]
    # Right-axis bench calibration: PB0 high rotates clockwise.
    mask = int(bool(axis & 1) and right == "cw") | (
        int(bool(axis & 2) and left == "cw") << 1)
    return axis, pulses, mask, speed_hz


class Panel:
    """Exactly one serial worker, with a separate high-priority stop request."""

    def __init__(self, port):
        self.port = port
        self.condition = threading.Condition()
        self.stop_signal = threading.Event()
        self.stop_pending = False
        self.stop_latched = False
        self.pending = None
        self.active = None
        self.snapshot = None
        self.interrupted_key = None
        self.page = None
        self.page_deadline = 0.0
        self.events = deque(maxlen=12)
        self.stage = "idle"
        self.closed = False
        self.telemetry_error = None
        self.worker = threading.Thread(target=self.run, name="v22-uart", daemon=True)
        self.worker.start()

    def add_event(self, level, message):
        self.events.appendleft({
            "time": int(time.time() * 1000), "level": level, "message": message})

    def request_stop(self, message):
        self.pending = None
        self.page = None
        self.stop_signal.set()
        self.stop_latched = True
        self.stop_pending = True
        self.stage = "stopping"
        self.add_event("stop", message)

    def stopping(self):
        if self.page is not None:
            with self.condition:
                if self.page is not None and time.monotonic() >= self.page_deadline:
                    self.request_stop("控制页失联 · 已请求软件急停")
        return self.stop_signal.is_set()

    def submit(self, action, parameters=(), page=None):
        with self.condition:
            if action == "stop":
                if self.stop_pending or self.active == "stop":
                    return
                self.request_stop("软件急停已请求")
            else:
                if self.pending or self.active not in (None, "status") or self.stop_pending:
                    raise Conflict("有命令正在执行，请等待结果。")
                if self.snapshot is None:
                    raise Conflict("等待 STM32 状态应答。")
                if self.snapshot.state == State.MOVING:
                    raise Conflict("STM32 正在运动。")
                if action == "move" and (self.snapshot.state != State.READY
                        or self.snapshot.fault != Code.OK
                        or self.snapshot.flags & STOP_LATCH or self.stop_latched):
                    raise Conflict("STM32 暂未就绪，请查看状态。")
                if action == "move":
                    axis, count, mask, speed_hz = parameters
                    if speed_hz != DEFAULT_HZ and not self.snapshot.flags & SPEED_CONTROL:
                        raise Conflict("STM32 固件尚不支持调速。")
                    if count > LEGACY_OPEN_PULSES:
                        if not re.fullmatch(r"[0-9a-f]{32}", page or ""):
                            raise ValueError("请刷新控制页后再启动长行程试转。")
                        self.page = page
                        self.page_deadline = time.monotonic() + PAGE_TIMEOUT
                    self.stage = "starting"
                    label = {1: "右侧", 2: "左侧", 3: "双轴"}[axis]
                    self.add_event("info", f"{label} · {count} 脉冲 · DIR {mask} · {speed_hz} Hz")
                else:
                    self.stage = "clearing"
                self.pending = (action, parameters)
            self.condition.notify()

    def state(self, page=None):
        with self.condition:
            now = time.monotonic()
            if self.page is not None and page == self.page and now < self.page_deadline:
                self.page_deadline = now + PAGE_TIMEOUT
            status = self.snapshot
            return {
                "port": self.port,
                "connected": status is not None,
                "state": status.state.name if status else None,
                "fault": code_name(status.fault) if status else None,
                "estop": bool(status.flags & STOP_LATCH) if status else None,
                "stop_requested": self.stop_latched,
                "speed_control": bool(status and status.flags & SPEED_CONTROL),
                "max_open_pulses": open_pulse_limit(status.flags) if status else None,
                "stage": self.stage,
                "error": self.telemetry_error,
                "events": list(self.events),
            }

    def update_snapshot(self, status):
        self.snapshot = status
        self.telemetry_error = None

    def motion_reply(self, status):
        with self.condition:
            self.update_snapshot(status)
            if status.phase == Phase.ACK and status.code == Code.OK and self.stage != "stopping":
                self.stage = "moving"
                self.add_event("info", "ACK · STM32 已接收运动命令")
            elif status.phase in (Phase.ABORTED, Phase.REJECTED):
                self.add_event("error", f"{status.phase.name} · {code_name(status.code)}")

    def run(self):
        poll_at = 0.0
        while True:
            with self.condition:
                until_poll = max(0, poll_at - time.monotonic())
                self.condition.wait_for(lambda: self.closed or self.stop_pending or self.pending,
                                        timeout=until_poll)
                if self.closed:
                    return
                if self.stop_pending:
                    operation, args = "stop", ()
                    self.stop_pending = False
                    self.stop_signal.clear()
                elif self.pending:
                    operation, args = self.pending
                    self.pending = None
                else:
                    operation, args = "status", ()
                self.active = operation
            try:
                self.execute(operation, args)
            except StopRequested:
                pass
            except (BenchError, OSError, termios.error) as error:
                with self.condition:
                    first_error = self.telemetry_error != str(error)
                    self.snapshot = None
                    self.telemetry_error = str(error)
                    if operation != "status" or first_error:
                        name = {"status": "UART 查询", "move": "运动",
                                "stop": "急停应答", "clear": "清故障"}[operation]
                        self.add_event("error", f"{name} · {error}")
            finally:
                with self.condition:
                    if operation == "move":
                        self.page = None
                    self.active = None
                    if not (self.stop_pending or self.pending):
                        self.stage = "idle"
                poll_at = time.monotonic() + (1.0 if operation == "status" else 0.0)

    def execute_move(self, client, link, axis, total, mask, speed_hz):
        limit = open_pulse_limit(client.status().flags)
        segmented = total > limit
        completed = 0
        while completed < total:
            count = min(limit, total - completed)
            try:
                complete = client.open(axis, count, mask, speed_hz)
            except StopRequested:
                self.interrupted_key = link.motion_key
                raise
            with self.condition:
                if not complete or (segmented and not link.motion_done):
                    self.add_event("error", "本次运动未完成确认，剩余脉冲已取消")
                    return
                completed += count
                if segmented:
                    self.add_event("ok", f"DONE · 已确认 {completed} / {total} 脉冲/轴")
                else:
                    self.add_event("ok", "DONE · STEP 脉冲已发完")

    def execute(self, operation, args):
        with serial_port(self.port) as fd:
            link = PanelLink(fd, self.stopping, self.motion_reply)
            client = BenchClient(link)
            if operation == "move":
                self.execute_move(client, link, *args)
            elif operation == "stop":
                link.motion_key = self.interrupted_key
                self.interrupted_key = None
                client.estop()
                with self.condition:
                    self.snapshot = None
                    self.add_event("stop", "DONE · STM32 已确认软件急停")
            elif operation == "clear":
                result = client.clear_fault()
                with self.condition:
                    self.update_snapshot(result)
                    if not self.stop_pending and not result.flags & STOP_LATCH:
                        self.stop_latched = False
                    self.add_event("ok", "STM32 已应答清故障")
                return
            else:
                result = client.status()
                with self.condition:
                    self.update_snapshot(result)

    def close(self):
        with self.condition:
            self.closed = True
            self.stop_signal.set()
            self.condition.notify()
        self.worker.join(timeout=2)


ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/panel.css": ("panel.css", "text/css; charset=utf-8"),
    "/panel.js": ("panel.js", "text/javascript; charset=utf-8"),
}
SITE = Path(__file__).with_name("motor_panel")


class Handler(BaseHTTPRequestHandler):
    def state(self, page=None):
        state = self.server.panel.state(page)
        state["pushrods"] = self.server.pushrods.state(page)
        return state

    def allowed_host(self):
        host = self.headers.get("Host", "")
        return re.fullmatch(r"(?:localhost|127\.0\.0\.1)(?::\d{1,5})?", host) is not None

    def write_response(self, status, body, mime):
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, status, body):
        self.write_response(status, json.dumps(body, ensure_ascii=False).encode("utf-8"),
                            "application/json; charset=utf-8")

    def do_GET(self):
        if not self.allowed_host():
            return self.json(HTTPStatus.FORBIDDEN, {"error": "请访问本地控制台地址。"})
        if self.path == "/api/state":
            page = self.headers.get("X-V22-Page")
            return self.json(HTTPStatus.OK, self.state(page))
        if self.path not in ASSETS:
            return self.json(HTTPStatus.NOT_FOUND, {"error": "页面不存在。"})
        name, mime = ASSETS[self.path]
        self.write_response(HTTPStatus.OK, (SITE / name).read_bytes(), mime)

    def do_POST(self):
        origin = self.headers.get("Origin")
        if not self.allowed_host() or (origin is not None
                and origin != "http://" + self.headers.get("Host", "")):
            return self.json(HTTPStatus.FORBIDDEN, {"error": "仅接受本地页面发出的命令。"})
        routes = {
            "/api/move": "move", "/api/stop": "stop", "/api/clear": "clear",
            "/api/pushrods/targets": "pushrod_targets",
            "/api/pushrods/extend": "pushrod_extend",
            "/api/pushrods/stop": "pushrod_stop",
        }
        if self.path not in routes:
            return self.json(HTTPStatus.NOT_FOUND, {"error": "命令不存在。"})
        if self.headers.get_content_type() != "application/json":
            return self.json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "需要 JSON 请求。"})
        try:
            size = int(self.headers.get("Content-Length", ""))
            if not 1 <= size <= 4096:
                raise ValueError("无效的请求长度。")
            body = json.loads(self.rfile.read(size))
            if not isinstance(body, dict):
                raise ValueError("请求应为 JSON 对象。")
            action = routes[self.path]
            page = self.headers.get("X-V22-Page")
            if action == "pushrod_targets":
                self.server.pushrods.save_targets(body.get("targets"))
                return self.json(HTTPStatus.OK, self.state())
            if action == "pushrod_extend":
                self.server.pushrods.submit(body.get("group"), page)
            elif action == "pushrod_stop":
                self.server.pushrods.stop()
            else:
                args = movement(body) if action == "move" else ()
                self.server.panel.submit(action, args, page)
        except (ValueError, UnicodeError) as error:
            return self.json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
        except (Conflict, PushrodConflict) as error:
            return self.json(HTTPStatus.CONFLICT, {"error": str(error)})
        except OSError:
            return self.json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "无法保存推杆目标。"})
        self.json(HTTPStatus.ACCEPTED, self.state())

    def log_message(self, fmt, *args):
        if self.path not in ("/api/state", "/favicon.ico"):
            super().log_message(fmt, *args)


class PanelServer(ThreadingHTTPServer):
    def __init__(self, port, serial, rs485="/dev/ttyS0", pushrod_mode="observe"):
        super().__init__(("127.0.0.1", port), Handler)
        self.panel = Panel(serial)
        self.pushrods = PushrodPanel(rs485, pushrod_mode)

    def server_close(self):
        if hasattr(self, "pushrods"):
            self.pushrods.close()
        if hasattr(self, "panel"):
            self.panel.close()
        super().server_close()


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description="V22 本地电机控制台")
    parser.add_argument("--port", type=int, default=8765, help="网页端口")
    parser.add_argument("--serial", default="/dev/ttyS6", help="UART 设备")
    parser.add_argument("--rs485-port", default="/dev/ttyS0", help="推杆 RS485 设备")
    parser.add_argument("--pushrod-mode", choices=("observe", "simulate", "live"),
                        default="observe", help="推杆模式，默认实物只读")
    args = parser.parse_args()
    if args.pushrod_mode != "simulate" and Path(args.rs485_port).resolve() == Path(args.serial).resolve():
        parser.error("步进 UART 和推杆 RS485 必须是不同的设备。")
    signal.signal(signal.SIGTERM, interrupt)
    with PanelServer(args.port, args.serial, args.rs485_port, args.pushrod_mode) as server:
        print(f"V22 电机控制台 http://127.0.0.1:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
