#!/usr/bin/env python3
"""V22 upper-controller UART client for the version 2 bench firmware."""
import argparse
import binascii
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from enum import IntEnum
import fcntl
import os
import secrets
import select
import struct
import sys
import termios
import time

MAGIC = b"\xaa\x55"
VERSION = 2
REQUEST, REPLY = 1, 2
HEADER = struct.Struct("<BBBBIIB")
RESPONSE = struct.Struct("<BBBHBIIBi")
MAX_DATA = 24
FRAME_TIMEOUT = 0.020
REPLY_TIMEOUT = 0.150
POLL_INTERVAL = 0.100
BENCH_MODE = 1 << 15
SPEED_CONTROL = 1 << 14
LONG_OPEN = 1 << 13
LEGACY_OPEN_PULSES = 1600
MAX_OPEN_PULSES = 25000
DEFAULT_HZ = 200
MAX_HZ = 1000
STOP_LATCH = 1 << 5


def open_pulse_limit(flags):
    return MAX_OPEN_PULSES if flags & LONG_OPEN else LEGACY_OPEN_PULSES


class Op(IntEnum):
    GET_STATUS = 1
    HOME = 2
    OPEN = 3
    E_STOP = 4
    CLEAR_FAULT = 5


class Phase(IntEnum):
    STATUS = 0
    ACK = 1
    DONE = 2
    REJECTED = 3
    ABORTED = 4


class State(IntEnum):
    READY = 2
    MOVING = 4
    INHIBITED = 5


class Code(IntEnum):
    OK = 0
    BAD_REQUEST = 1
    UNSUPPORTED_AXIS = 2
    NO_SESSION = 3
    STALE_SEQ = 4
    BUSY = 5
    PRECONDITION = 6
    SW_ESTOP = 7
    LINK_LOSS = 12
    TIMER_ERROR = 14
    UART_ERROR = 15


class BenchError(Exception):
    pass


class LinkError(BenchError):
    pass


@dataclass(frozen=True)
class Frame:
    op: int
    axis: int
    sid: int
    seq: int
    data: bytes = b""

    @property
    def key(self):
        return self.op, self.axis, self.sid, self.seq

    def encode(self, frame_type=REQUEST):
        if len(self.data) > MAX_DATA:
            raise ValueError("UART data too long")
        payload = HEADER.pack(VERSION, frame_type, self.op, self.axis,
                              self.sid, self.seq, len(self.data)) + self.data
        return MAGIC + payload + struct.pack("<H", binascii.crc_hqx(payload, 0xFFFF))


class FrameReader:
    def __init__(self, frame_type):
        self.frame_type = frame_type
        self.buffer = bytearray()
        self.started = None

    def feed(self, data, now):
        if self.started is not None and now - self.started >= FRAME_TIMEOUT:
            self.buffer.clear()
            self.started = None
        self.buffer.extend(data)
        frames = []
        header_end = len(MAGIC) + HEADER.size
        while self.buffer:
            start = self.buffer.find(MAGIC)
            if start < 0:
                self.buffer[:] = self.buffer[-1:] if self.buffer[-1] == MAGIC[0] else b""
                self.started = now if self.buffer else None
                break
            if start:
                del self.buffer[:start]
                self.started = None
            if self.started is None:
                self.started = now
            if len(self.buffer) < header_end:
                break
            version, frame_type, op, axis, sid, seq, size = HEADER.unpack_from(
                self.buffer, len(MAGIC))
            if version != VERSION or frame_type != self.frame_type or size > MAX_DATA:
                del self.buffer[0]
                self.started = None
                continue
            data_end = header_end + size
            if len(self.buffer) < data_end + 2:
                break
            crc, = struct.unpack_from("<H", self.buffer, data_end)
            if crc != binascii.crc_hqx(self.buffer[len(MAGIC):data_end], 0xFFFF):
                del self.buffer[0]
            else:
                frames.append(Frame(op, axis, sid, seq, bytes(self.buffer[header_end:data_end])))
                del self.buffer[:data_end + 2]
            self.started = None
        return frames


@dataclass(frozen=True)
class Snapshot:
    phase: Phase
    code: int
    state: State
    flags: int
    fault: int
    active_seq: int
    last_motion_seq: int
    last_motion_phase: Phase
    cmd_pos: int

    @classmethod
    def decode(cls, data):
        if len(data) != RESPONSE.size:
            raise LinkError("应答数据不是 VER=2 规定的 19 字节")
        phase, code, state, flags, fault, active, last, last_phase, pos = RESPONSE.unpack(data)
        if not flags & BENCH_MODE:
            raise LinkError("应答未标记为 VER=2 台架模式")
        try:
            return cls(Phase(phase), code, State(state), flags, fault,
                       active, last, Phase(last_phase), pos)
        except ValueError as error:
            raise LinkError("应答含未知阶段或状态") from error


@contextmanager
def serial_port(path):
    if os.path.realpath(path) == "/dev/ttyS0":
        raise BenchError("/dev/ttyS0 分配给 P2 的 RS485，请指定 UART1")
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        original = termios.tcgetattr(fd)
        attrs = termios.tcgetattr(fd)
        attrs[:6] = [0, 0, termios.CS8 | termios.CLOCAL | termios.CREAD,
                     0, termios.B115200, termios.B115200]
        attrs[6][termios.VMIN] = 1
        attrs[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        try:
            yield fd
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, original)
            except (OSError, termios.error):
                pass
    finally:
        os.close(fd)


class SerialLink:
    def __init__(self, fd):
        self.fd = fd
        self.reader = FrameReader(REPLY)
        self.frames = deque()

    def send(self, frame):
        data = memoryview(frame.encode())
        deadline = time.monotonic() + REPLY_TIMEOUT
        while data:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [self.fd], [], remaining)[1]:
                raise LinkError("串口写入超时")
            try:
                written = os.write(self.fd, data)
            except BlockingIOError:
                continue
            if not written:
                raise LinkError("串口写入中断")
            data = data[written:]

    def receive(self, deadline):
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            if self.frames:
                return self.frames.popleft()
            if not select.select([self.fd], [], [], remaining)[0]:
                return None
            try:
                chunk = os.read(self.fd, 1024)
            except BlockingIOError:
                continue
            if not chunk:
                raise LinkError("串口已断开")
            self.frames.extend(self.reader.feed(chunk, time.monotonic()))


def code_name(value):
    try:
        return Code(value).name
    except ValueError:
        return str(value)


def report(result, seq=None):
    sequence = "" if seq is None else f" seq={seq}"
    print(f"{result.phase.name}{sequence} state={result.state.name} "
          f"code={code_name(result.code)} fault={code_name(result.fault)} "
          f"active={result.active_seq} last_motion={result.last_motion_seq}:"
          f"{result.last_motion_phase.name} flags=0x{result.flags:04x} cmd_pos={result.cmd_pos} "
          f"estop={'locked' if result.flags & STOP_LATCH else 'clear'}",
          flush=True)


class BenchClient:
    def __init__(self, link):
        self.link = link
        self.sid = 0
        self.seq = 0

    def next_request(self, op, axis=0, data=b""):
        self.seq += 1
        return Frame(op, axis, self.sid, self.seq, data)

    def exchange(self, frame):
        self.link.send(frame)
        deadline = time.monotonic() + REPLY_TIMEOUT
        while True:
            reply = self.link.receive(deadline)
            if reply is None:
                raise LinkError(f"等待 {Op(frame.op).name} 应答超时，seq={frame.seq}")
            if reply.key == frame.key:
                return Snapshot.decode(reply.data)

    def status(self):
        return self.status_reply(self.exchange(Frame(Op.GET_STATUS, 0, 0, 1, b"\0")))

    @staticmethod
    def status_reply(result):
        if result.phase != Phase.STATUS or result.code != Code.OK:
            raise BenchError(f"状态请求返回 {result.phase.name}/{code_name(result.code)}")
        return result

    def bind(self):
        self.status()
        sid = secrets.randbelow(0xFFFFFFFF) + 1
        binding = Frame(Op.GET_STATUS, 0, sid, 1, b"\1")
        result = self.status_reply(self.exchange(binding))
        self.sid, self.seq = sid, 1
        return result

    def poll(self):
        return self.status_reply(self.exchange(self.next_request(Op.GET_STATUS, data=b"\0")))

    def clear_fault(self):
        self.bind()
        command = self.next_request(Op.CLEAR_FAULT)
        if not self.finish(self.exchange(command), command.seq):
            raise BenchError("清故障未获得成功结果")
        return self.poll()

    def estop(self):
        command = (self.next_request(Op.E_STOP) if self.sid
                   else Frame(Op.E_STOP, 0, 0, 1))
        if not self.finish(self.exchange(command), command.seq):
            raise BenchError("软件急停未获得成功结果")

    @staticmethod
    def finish(result, seq, historical=False):
        if historical:
            print(f"{result.last_motion_phase.name} seq={seq} "
                  f"（状态回报）fault={code_name(result.fault)}", flush=True)
            return result.last_motion_phase == Phase.DONE
        report(result, seq)
        return result.phase == Phase.DONE and result.code == Code.OK

    def open(self, axis, pulses, directions, speed_hz=DEFAULT_HZ):
        if axis not in (1, 2, 3) or not 1 <= pulses <= MAX_OPEN_PULSES or not 0 <= directions <= 3:
            raise BenchError(f"OPEN 要求轴号 1/2/3、脉冲 1～{MAX_OPEN_PULSES}、方向掩码 0～3")
        if type(speed_hz) is not int or not DEFAULT_HZ <= speed_hz <= MAX_HZ:
            raise BenchError(f"速度范围为 {DEFAULT_HZ}～{MAX_HZ} Hz")
        self.bind()
        last_poll = time.monotonic()
        initial = self.poll()
        if initial.state != State.READY or initial.fault or initial.flags & STOP_LATCH:
            raise BenchError("下位机未就绪，先查询状态")
        limit = open_pulse_limit(initial.flags)
        if pulses > limit:
            raise BenchError(f"当前 STM32 固件单次最多接受 {limit} 个脉冲")
        payload = struct.pack("<HB", pulses, directions)
        if speed_hz != DEFAULT_HZ:
            if not initial.flags & SPEED_CONTROL:
                raise BenchError("STM32 固件尚不支持调速")
            payload += struct.pack("<H", speed_hz)
        command = self.next_request(Op.OPEN, axis, payload)
        try:
            self.link.send(command)
            return self.wait_motion(command, pulses, last_poll + POLL_INTERVAL, speed_hz)
        except KeyboardInterrupt:
            try:
                self.estop()
                print("已收到软件急停应答，仍需确认电机状态", file=sys.stderr)
            except (BenchError, OSError, termios.error, KeyboardInterrupt) as error:
                print(f"急停应答未确认，需现场处置：{error}", file=sys.stderr)
            raise
        except (LinkError, OSError, termios.error) as error:
            return self.confirm_motion(command, error)

    def wait_motion(self, command, pulses, poll_at, speed_hz):
        started = time.monotonic()
        ack_by = started + REPLY_TIMEOUT
        # The 100 Hz start/stop ramp adds over 1 s at a 1000 Hz target.
        # Allow 2 s for the ramp and replies, plus 10% runtime margin.
        done_by = started + 1.1 * pulses / speed_hz + 2.0
        pending_polls = {}
        while True:
            deadline = min([poll_at, done_by, ack_by] + list(pending_polls.values()))
            reply = self.link.receive(deadline)
            if reply is None:
                now = time.monotonic()
                if now >= ack_by:
                    raise LinkError("OPEN 首个应答超时")
                if now >= done_by:
                    raise LinkError("OPEN 完成应答超时")
                if any(now >= due for due in pending_polls.values()):
                    raise LinkError("运行状态查询超时")
                if now >= poll_at:
                    poll = self.next_request(Op.GET_STATUS, data=b"\0")
                    self.link.send(poll)
                    poll_at = now + POLL_INTERVAL
                    pending_polls[poll.seq] = now + REPLY_TIMEOUT
                continue
            if reply.key == command.key:
                result = Snapshot.decode(reply.data)
                if result.phase in (Phase.DONE, Phase.REJECTED, Phase.ABORTED):
                    return self.finish(result, command.seq)
                if result.phase != Phase.ACK or result.code != Code.OK:
                    raise LinkError("收到异常的 OPEN 应答")
                report(result, command.seq)
                ack_by = float("inf")
            elif (reply.op, reply.axis, reply.sid) == (Op.GET_STATUS, 0, self.sid):
                if reply.seq not in pending_polls:
                    continue
                del pending_polls[reply.seq]
                try:
                    snapshot = self.status_reply(Snapshot.decode(reply.data))
                except BenchError as error:
                    raise LinkError(f"轮询失效：{error}") from error
                if snapshot.last_motion_seq == command.seq and snapshot.last_motion_phase in (
                        Phase.DONE, Phase.ABORTED):
                    return self.finish(snapshot, command.seq, historical=True)

    def confirm_motion(self, command, error):
        print(f"{error}。停止心跳，尝试一次 SID=0 状态确认。", file=sys.stderr)
        try:
            snapshot = self.status()
        except (BenchError, OSError, termios.error):
            snapshot = None
        if snapshot is not None and snapshot.last_motion_seq == command.seq and (
                snapshot.last_motion_phase in (Phase.DONE, Phase.ABORTED)):
            return self.finish(snapshot, command.seq, historical=True)
        raise BenchError(f"OPEN seq={command.seq} 的结果未知，请确认现场状态") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description="V22 步进电机 VER=2 串口台架")
    parser.add_argument("--port", default="/dev/ttyS6", help="Linux UART 设备节点")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("status", help="只读查询，默认动作，不绑定会话")
    commands.add_parser("bind", help="探测并验证会话绑定")
    commands.add_parser("home", help="显示台架原点状态")
    motion = commands.add_parser("open", help="台架限步，Ctrl+C 发软件急停")
    motion.add_argument("--axis", type=int, choices=(1, 2, 3), required=True)
    motion.add_argument("--pulses", type=int, required=True)
    motion.add_argument("--dir-mask", type=lambda value: int(value, 0), default=0)
    commands.add_parser("estop", help="立即发送软件急停")
    commands.add_parser("clear-fault", help="静止时清除故障锁存")
    args = parser.parse_args(argv)
    if args.command == "home":
        print("台架原点未接入，HOME 不可用。")
        return 2
    if args.command == "open" and (not 1 <= args.pulses <= MAX_OPEN_PULSES or not 0 <= args.dir_mask <= 3):
        parser.error(f"OPEN 要求脉冲 1～{MAX_OPEN_PULSES}，方向掩码 0～3")
    try:
        with serial_port(args.port) as fd:
            client = BenchClient(SerialLink(fd))
            if args.command == "open":
                return 0 if client.open(args.axis, args.pulses, args.dir_mask) else 2
            if args.command == "estop":
                client.estop()
            elif args.command == "bind":
                report(client.bind())
                print(f"绑定成功 sid={client.sid} seq={client.seq}")
            elif args.command == "clear-fault":
                report(client.clear_fault())
            else:
                report(client.status())
    except KeyboardInterrupt:
        return 130
    except (BenchError, OSError, termios.error) as error:
        print(f"串口台架失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
