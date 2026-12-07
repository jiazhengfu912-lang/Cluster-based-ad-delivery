"""Exercise the pushrod worker through a Linux pseudoterminal."""

from contextlib import contextmanager
import os
from pathlib import Path
import pty
import select
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pushrod_control as panel


PAGE = "a" * 32
TARGETS = {"left": 75, "right": 110, "inside": 90, "front": 70}


class VirtualRS485:
    def __init__(self):
        self.master, self.slave = pty.openpty()
        self.path = os.ttyname(self.slave)
        self.frames = []
        self.targets = {}
        self.positions = {station: 10 for station in range(5, 9)}
        self.motions = {}
        self.status_ticks = {}
        self.alarms = {}
        self.start_timeout = set()
        self.stop_timeout = set()
        self.hold = set()
        self.early = set()
        self.bad_status = {}
        self.errors = []
        self.closed = threading.Event()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        buffer = bytearray()
        try:
            while not self.closed.is_set():
                if not select.select([self.master], [], [], 0.05)[0]:
                    continue
                buffer.extend(os.read(self.master, 1024))
                while len(buffer) >= 8:
                    frame = bytes(buffer[:8])
                    del buffer[:8]
                    assert frame[6:] == panel.bench.crc_bytes(frame[:6]), frame.hex()
                    station, function, address, value = struct.unpack(">BBHH", frame[:6])
                    request = (station, function, address, value)
                    self.frames.append(request)
                    reply = self.response(request, frame)
                    if reply:
                        os.write(self.master, reply)
        except Exception as error:
            self.errors.append(error)

    def response(self, request, frame):
        station, function, address, value = request
        if function == 0x04:
            assert (address, value) == (0, 5)
            if self.bad_status.get(station) == "timeout":
                return None
            if self.motions.get(station) == 1 and station not in self.hold:
                self.status_ticks[station] += 1
                if self.status_ticks[station] >= 2:
                    self.motions[station] = 0
                    if station not in self.early:
                        self.positions[station] = self.targets[station]
            response_station = 5 if self.bad_status.get(station) == "other_station" else station
            body = struct.pack(">BBBHHHHH", response_station, function, 10,
                               0, 0, self.positions[station], self.motions.get(station, 0),
                               self.alarms.get(station, 0))
            crc = panel.bench.crc_bytes(body)
            return body + (bytes((crc[0] ^ 1, crc[1]))
                           if self.bad_status.get(station) == "crc" else crc)
        if function == 0x03:
            assert (address, value) == (1, 3)
            body = struct.pack(">BBBHHH", station, function, 6, 230, 0, 1)
            return body + panel.bench.crc_bytes(body)
        if (function, address) == (0x06, 7):
            self.targets[station] = value
        elif (function, address, value) == (0x05, 9, 0xFF00):
            self.motions[station] = 1
            self.status_ticks[station] = 0
            if station in self.start_timeout:
                return None
        elif (function, address, value) == (0x05, 4, 0xFF00):
            if station in self.stop_timeout:
                self.bad_status[station] = "timeout"
                return None
            self.motions[station] = 0
        else:
            raise AssertionError(request)
        return frame

    def writes(self):
        return [frame for frame in self.frames if frame[1] in (0x05, 0x06)]

    def close(self):
        self.closed.set()
        self.thread.join(1)
        os.close(self.master)
        os.close(self.slave)
        if self.errors:
            raise self.errors[0]


class PushrodTest(unittest.TestCase):
    def setUp(self):
        self.storage = tempfile.TemporaryDirectory()
        self.addCleanup(self.storage.cleanup)
        self.path = Path(self.storage.name) / "targets.json"
        self.addCleanup(patch.stopall)
        patch.object(panel.bench, "RESPONSE_TIMEOUT", 0.095).start()
        patch.object(panel, "POLL_INTERVAL", 0.035).start()
        patch.object(panel, "START_GRACE", 0.08).start()

    @contextmanager
    def controller(self, bus, mode="live"):
        controller = panel.PushrodPanel(bus.path, mode, self.path)
        try:
            yield controller
        finally:
            controller.close()

    def make_bus(self):
        bus = VirtualRS485()
        self.addCleanup(bus.close)
        return bus

    def wait(self, controller, predicate, heartbeat=True):
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            state = controller.state(PAGE if heartbeat else None)
            rows = {row["key"]: row for row in state["groups"]}
            if predicate(state, rows):
                return state, rows
            time.sleep(0.015)
        self.fail(controller.state())

    def finished(self, controller, heartbeat=True):
        return self.wait(controller, lambda state, _rows: state["stage"] == "idle", heartbeat)

    def test_observation_checks_each_station_without_writes(self):
        bus = self.make_bus()
        bus.alarms[5] = 2
        bus.bad_status.update({6: "other_station", 7: "timeout", 8: "crc"})
        with self.controller(bus, "observe") as ctl:
            _, rows = self.wait(ctl, lambda _state, groups: groups["front"]["link"] != "checking")
            self.assertEqual(rows["left"]["link"], "online")
            self.assertEqual(rows["left"]["status"]["alarm"], 2)
            self.assertEqual(rows["right"]["link"], "protocol_error")
            self.assertIsNone(rows["right"]["status"])
            self.assertEqual(rows["inside"]["link"], "no_reply")
            self.assertEqual(rows["front"]["link"], "protocol_error")
            with self.assertRaises(panel.Conflict):
                ctl.submit("left", PAGE)
            self.assertEqual({frame[0] for frame in bus.frames}, {5, 6, 7, 8})
            self.assertEqual(bus.writes(), [])

    def test_targets_keep_original_after_invalid_save_and_restart(self):
        bus = self.make_bus()
        with self.controller(bus, "observe") as ctl:
            self.assertTrue(all(row["target"] is None for row in ctl.state()["groups"]))
            ctl.save_targets(TARGETS)
            with self.assertRaises(ValueError):
                ctl.save_targets(dict(TARGETS, left=True))
        with self.controller(bus, "observe") as ctl:
            self.assertEqual({row["key"]: row["target"] for row in ctl.state()["groups"]}, TARGETS)
            self.assertEqual(bus.writes(), [])

    def test_sync_writes_both_targets_before_starting_either(self):
        bus = self.make_bus()
        with self.controller(bus) as ctl:
            ctl.save_targets(TARGETS)
            ctl.submit("both", PAGE)
            state, rows = self.finished(ctl)
            self.assertEqual(rows["left"]["action"], "reached")
            self.assertEqual(rows["right"]["action"], "reached")
            self.assertIn("均已确认到位", state["message"])
            self.assertEqual(bus.writes(), [
                (5, 6, 7, 75), (6, 6, 7, 110), (5, 5, 9, 0xFF00), (6, 5, 9, 0xFF00),
            ])

    def test_preflight_refuses_unavailable_or_unsafe_motion(self):
        bus = self.make_bus()
        with self.controller(bus) as ctl:
            with self.assertRaisesRegex(panel.Conflict, "保存"):
                ctl.submit("left", PAGE)
            ctl.save_targets(TARGETS)
            with self.assertRaisesRegex(panel.Conflict, "协议"):
                ctl.submit("inside", PAGE)
            with self.assertRaisesRegex(panel.Conflict, "协议"):
                ctl.submit("front", PAGE)
            bus.alarms[6] = 2
            ctl.submit("both", PAGE)
            state, _ = self.finished(ctl)
            self.assertIn("右门告警", state["message"])
            bus.alarms[6] = 0
            bus.motions[5] = 0x10
            ctl.submit("left", PAGE)
            state, _ = self.finished(ctl)
            self.assertIn("未就绪", state["message"])
            bus.motions[5] = 0
            ctl.save_targets(dict(TARGETS, left=231))
            ctl.submit("left", PAGE)
            state, _ = self.finished(ctl)
            self.assertIn("超出有效限位", state["message"])
            ctl.save_targets(dict(TARGETS, left=0))
            ctl.submit("left", PAGE)
            state, _ = self.finished(ctl)
            self.assertIn("低于当前位置", state["message"])
            self.assertEqual(bus.writes(), [])

    def test_lost_second_start_ack_stops_both_attempted_stations(self):
        bus = self.make_bus()
        bus.start_timeout.add(6)
        bus.hold.update((5, 6))
        with self.controller(bus) as ctl:
            ctl.save_targets(TARGETS)
            ctl.submit("both", PAGE)
            _, rows = self.finished(ctl)
            self.assertEqual(bus.writes()[-2:], [(5, 5, 4, 0xFF00), (6, 5, 4, 0xFF00)])
            self.assertEqual(rows["left"]["action"], "stopped")
            self.assertEqual(rows["right"]["action"], "stopped")

    def test_early_stop_and_operator_stop(self):
        bus = self.make_bus()
        bus.early.add(5)
        with self.controller(bus) as ctl:
            ctl.save_targets(TARGETS)
            ctl.submit("left", PAGE)
            state, _ = self.finished(ctl)
            self.assertIn("提前停止", state["message"])
            bus.hold.add(6)
            ctl.submit("right", PAGE)
            self.wait(ctl, lambda _state, rows: rows["right"]["action"] == "moving")
            ctl.stop()
            _, rows = self.finished(ctl)
            self.assertEqual(rows["right"]["action"], "stopped")
            self.assertEqual(bus.writes()[-1], (6, 5, 4, 0xFF00))

    def test_expired_page_stops_and_reports_unconfirmed_stop(self):
        bus = self.make_bus()
        bus.hold.add(5)
        bus.stop_timeout.add(5)
        patch.object(panel, "PAGE_TIMEOUT", 0.28).start()
        with self.controller(bus) as ctl:
            ctl.save_targets(TARGETS)
            ctl.submit("left", PAGE)
            state, rows = self.finished(ctl, heartbeat=False)
            self.assertIn("控制页失联", state["message"])
            self.assertEqual(rows["left"]["action"], "stop_unconfirmed")
            self.assertEqual(bus.writes()[-1], (5, 5, 4, 0xFF00))

    def test_alarm_after_start_and_motion_timeout_request_stop(self):
        bus = self.make_bus()
        bus.hold.update((5, 6))
        patch.object(panel, "MOTION_TIMEOUT", 0.4).start()
        with self.controller(bus) as ctl:
            ctl.save_targets(TARGETS)
            ctl.submit("both", PAGE)
            self.wait(ctl, lambda _state, rows: rows["right"]["action"] == "moving")
            bus.alarms[6] = 2
            state, _ = self.finished(ctl)
            self.assertIn("右门告警", state["message"])
            self.assertEqual(bus.writes()[-2:], [(5, 5, 4, 0xFF00), (6, 5, 4, 0xFF00)])
            ctl.submit("left", PAGE)
            state, rows = self.finished(ctl)
            self.assertIn("到位超时", state["message"])
            self.assertEqual(rows["left"]["action"], "stopped")
            self.assertEqual(bus.writes()[-1], (5, 5, 4, 0xFF00))


if __name__ == "__main__":
    unittest.main()
