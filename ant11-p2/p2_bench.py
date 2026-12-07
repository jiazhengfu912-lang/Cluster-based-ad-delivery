#!/usr/bin/env python3
"""Single-controller ANT-11-P2 bench check for Linux."""

import argparse
import fcntl
import os
import select
import signal
import struct
import sys
import termios
import time
from contextlib import contextmanager
from typing import NamedTuple

STATION = 0x05
RESPONSE_TIMEOUT = 0.8
POLL_INTERVAL = 0.2
RESET_SETTLE = 1.5
MOTION_TIMEOUT = 30
STROKE_MM = 50
POSITION_TOLERANCE_MM = 1

STOP_COIL = 0x0004
RESET_COIL = 0x0005
TARGET4_REGISTER = 0x0007
RUN_TARGET4_COIL = 0x0009


class BenchError(Exception):
    pass


class ModbusTimeout(BenchError):
    pass


class ModbusException(BenchError):
    pass


class Status(NamedTuple):
    upper_reached: int
    lower_reached: int
    position_mm: int
    motion: int
    alarm: int


def crc_bytes(data):
    crc = 0xFFFF
    for octet in data:
        crc ^= octet
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc.to_bytes(2, "little")


@contextmanager
def serial_port(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = termios.tcgetattr(fd)
        attrs = termios.tcgetattr(fd)
        attrs[:6] = [0, 0, termios.CS8 | termios.CLOCAL | termios.CREAD,
                     0, termios.B9600, termios.B9600]
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        try:
            yield fd
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
    finally:
        os.close(fd)


def read_exact(fd, length, deadline):
    data = bytearray()
    while len(data) < length:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([fd], [], [], remaining)[0]:
            raise ModbusTimeout("等待 Modbus 应答超时")
        try:
            chunk = os.read(fd, length - len(data))
        except BlockingIOError:
            continue
        if not chunk:
            raise BenchError("串口已关闭")
        data.extend(chunk)
    return bytes(data)


def exchange(fd, function, address, value, *, station=STATION):
    if type(station) is not int or not 1 <= station <= 247:
        raise ValueError("Modbus 从站地址必须是 1～247 的整数")
    payload = struct.pack(">BBHH", station, function, address, value)
    request = payload + crc_bytes(payload)
    # At 9600/8N1, 5 ms exceeds the 3.5-character RTU frame gap.
    time.sleep(0.005)
    termios.tcflush(fd, termios.TCIFLUSH)
    if os.write(fd, request) != len(request):
        raise BenchError("Modbus 请求未完整写入")
    deadline = time.monotonic() + RESPONSE_TIMEOUT
    header = read_exact(fd, 3, deadline)
    if header[0] != station:
        raise BenchError(f"意外的站号 0x{header[0]:02X}")
    if header[1] == (function | 0x80):
        tail_length = 2
    elif header[1] != function:
        raise BenchError(f"意外的功能码 0x{header[1]:02X}")
    elif function in (0x03, 0x04):
        if header[2] != value * 2:
            raise BenchError("Modbus 寄存器字节数错误")
        tail_length = header[2] + 2
    else:
        tail_length = 5
    reply = header + read_exact(fd, tail_length, deadline)
    if reply[-2:] != crc_bytes(reply[:-2]):
        raise BenchError("Modbus 应答 CRC 错误")
    if reply[1] & 0x80:
        raise ModbusException(f"P2 返回 Modbus 异常码 0x{reply[2]:02X}")
    if function in (0x03, 0x04):
        return struct.unpack(f">{value}H", reply[3:-2])
    if reply != request:
        raise BenchError("Modbus 写入应答与请求不符")
    return None


def read_status(fd, *, station=STATION):
    return Status(*exchange(fd, 0x04, 0x0000, 5, station=station))


def check_alarm(status):
    if status.alarm:
        raise BenchError(f"P2 告警 0x{status.alarm:04X}")


def wait_stopped(fd, description, at_position):
    deadline = time.monotonic() + MOTION_TIMEOUT
    previous = None
    while time.monotonic() < deadline:
        status = read_status(fd)
        check_alarm(status)
        if status.motion == 0 and at_position(status):
            if previous == status.position_mm:
                return status.position_mm
            previous = status.position_mm
        else:
            previous = None
        time.sleep(POLL_INTERVAL)
    raise BenchError(f"{description}超时")


def run_cycle(fd):
    initial = read_status(fd)
    check_alarm(initial)
    if initial.motion not in (0x00, 0x10, 0x11, 0x13):
        raise BenchError(f"启动前状态不明或正在运动，状态码 0x{initial.motion:04X}")
    upper, lower, _sensor_enable = exchange(fd, 0x03, 0x0001, 3)
    if lower >= upper:
        raise BenchError(f"上、下限位无效，下限 {lower} mm，上限 {upper} mm")

    try:
        print("发送回零请求", flush=True)
        exchange(fd, 0x05, RESET_COIL, 0xFF00)
        time.sleep(RESET_SETTLE)
        zero = wait_stopped(fd, "确认回零", lambda status: status.lower_reached == 1)
        target = zero + STROKE_MM
        if not lower <= target <= upper:
            raise BenchError(f"目标 {target} mm 超出控制盒设置的限位 {lower} 至 {upper} mm")

        print(f"回零坐标 {zero} mm，目标 {target} mm", flush=True)
        exchange(fd, 0x06, TARGET4_REGISTER, target)
        exchange(fd, 0x05, RUN_TARGET4_COIL, 0xFF00)
        final = wait_stopped(fd, "确认伸出到位", lambda status:
                             abs(status.position_mm - target) <= POSITION_TOLERANCE_MM)
        print(f"控制盒报告到位 {final} mm，反馈伸出 {final - zero} mm", flush=True)
    except (BenchError, OSError, termios.error, KeyboardInterrupt):
        try:
            exchange(fd, 0x05, STOP_COIL, 0xFF00)
            print("收到停止命令应答。请现场确认机构已停止。", file=sys.stderr, flush=True)
        except (BenchError, OSError, termios.error, KeyboardInterrupt) as stop_error:
            print(f"无法确认停止命令。请现场停机。{stop_error}", file=sys.stderr, flush=True)
        raise


def interrupt(_signum, _frame):
    raise KeyboardInterrupt


def main(argv=None):
    parser = argparse.ArgumentParser(description="单台 ANT-11-P2 台架验证，默认只读状态")
    parser.add_argument("command", choices=("status", "cycle"), nargs="?", default="status",
                        help="status 只读，cycle 请求一次回零及伸出 50 mm")
    parser.add_argument("--port", default="/dev/ttyS0", help="Linux RS485 设备节点")
    args = parser.parse_args(argv)
    try:
        with serial_port(args.port) as fd:
            if args.command == "cycle":
                run_cycle(fd)
            else:
                status = read_status(fd)
                print(f"位置 {status.position_mm} mm，状态 0x{status.motion:04X}，"
                      f"告警 0x{status.alarm:04X}，上到位 {status.upper_reached}，"
                      f"下到位 {status.lower_reached}")
    except KeyboardInterrupt:
        print("验证已中断", file=sys.stderr)
        return 130
    except (BenchError, OSError, termios.error) as error:
        print(f"验证失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGHUP, interrupt)
    signal.signal(signal.SIGTERM, interrupt)
    sys.exit(main())
