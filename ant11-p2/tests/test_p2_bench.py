"""Exercise the production CLI over a Linux pseudoterminal."""

import io
import os
import pty
import select
import struct
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import p2_bench as bench

READ_STATUS = "05 04 00 00 00 05 31 8D"
READ_LIMITS = "05 03 00 01 00 03 55 8F"
RESET = "05 05 00 05 FF 00 9D BF"
TARGET_52 = "05 06 00 07 00 34 38 58"
RUN_TARGET = "05 05 00 09 FF 00 5D BC"
STOP = "05 05 00 04 FF 00 CC 7F"


def registers(function, *values):
    payload = bytes([5, function, len(values) * 2]) + struct.pack(f">{len(values)}H", *values)
    return payload + bench.crc_bytes(payload)


def status(position, motion=0, lower_reached=0, alarm=0):
    return registers(0x04, 0, lower_reached, position, motion, alarm)


class BenchTests(unittest.TestCase):
    def run_bench(self, exchanges, *args):
        master, slave = pty.openpty()
        errors = []

        def respond():
            try:
                for request, response in exchanges:
                    actual = bench.read_exact(master, 8, time.monotonic() + 2)
                    self.assertEqual(actual, bytes.fromhex(request))
                    if isinstance(response, str):
                        response = bytes.fromhex(response)
                    if response is not None:
                        os.write(master, response[:2])
                        os.write(master, response[2:])
                if select.select([master], [], [], 0.15)[0]:
                    self.fail(f"unexpected request: {os.read(master, 256).hex()}")
            except Exception as error:
                errors.append(error)

        device = threading.Thread(target=respond, daemon=True)
        device.start()
        stdout, stderr = io.StringIO(), io.StringIO()
        try:
            with patch.multiple(bench, RESPONSE_TIMEOUT=0.18, RESET_SETTLE=0,
                                POLL_INTERVAL=0.01), redirect_stdout(stdout), redirect_stderr(stderr):
                code = bench.main([*args, "--port", os.ttyname(slave)])
            device.join(3)
            self.assertFalse(device.is_alive(), "simulated controller did not finish")
            if errors:
                raise errors[0]
        finally:
            os.close(slave)
            os.close(master)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_default_is_one_read(self):
        code, result, _ = self.run_bench([(READ_STATUS, status(25))])
        self.assertEqual(code, 0)
        self.assertIn("位置 25 mm", result)

    def test_cycle_waits_for_reset_and_uses_actual_zero(self):
        arrived_home = status(2, lower_reached=1)
        code, result, _ = self.run_bench([
            (READ_STATUS, status(24)),
            (READ_LIMITS, registers(0x03, 100, 2, 0)),
            (RESET, RESET),
            (READ_STATUS, status(9, motion=3)),
            (READ_STATUS, status(2)),  # stopping alone does not qualify as home
            (READ_STATUS, arrived_home),
            (READ_STATUS, arrived_home),
            (TARGET_52, TARGET_52),
            (RUN_TARGET, RUN_TARGET),
            (READ_STATUS, status(31, motion=1)),
            (READ_STATUS, status(52)),
            (READ_STATUS, status(52)),
        ], "cycle")
        self.assertEqual(code, 0)
        self.assertIn("反馈伸出 50 mm", result)

    def test_invalid_crc_cannot_start_a_cycle(self):
        response = status(25)
        code, _, error = self.run_bench([
            (READ_STATUS, response[:-1] + bytes([response[-1] ^ 1])),
        ], "cycle")
        self.assertEqual(code, 1)
        self.assertIn("CRC 错误", error)

    def test_target_beyond_limit_is_not_written(self):
        home = status(2, lower_reached=1)
        code, _, error = self.run_bench([
            (READ_STATUS, status(24)),
            (READ_LIMITS, registers(0x03, 51, 2, 0)),
            (RESET, RESET),
            (READ_STATUS, home),
            (READ_STATUS, home),
            (STOP, STOP),
        ], "cycle")
        self.assertEqual(code, 1)
        self.assertIn("超出控制盒设置的限位", error)

    def test_lost_reset_ack_sends_stop_without_retrying_reset(self):
        code, _, error = self.run_bench([
            (READ_STATUS, status(24)),
            (READ_LIMITS, registers(0x03, 100, 2, 0)),
            (RESET, None),
            (STOP, STOP),
        ], "cycle")
        self.assertEqual(code, 1)
        self.assertIn("等待 Modbus 应答超时", error)

    def test_alarm_during_extension_sends_stop(self):
        home = status(2, lower_reached=1)
        code, _, error = self.run_bench([
            (READ_STATUS, status(24)),
            (READ_LIMITS, registers(0x03, 100, 2, 0)),
            (RESET, RESET),
            (READ_STATUS, home),
            (READ_STATUS, home),
            (TARGET_52, TARGET_52),
            (RUN_TARGET, RUN_TARGET),
            (READ_STATUS, status(35, motion=1, alarm=0x0002)),
            (STOP, STOP),
        ], "cycle")
        self.assertEqual(code, 1)
        self.assertIn("告警 0x0002", error)
