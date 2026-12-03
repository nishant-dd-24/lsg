"""Pure stdlib Linux Netlink Process Connector (cn_proc) packet packing and parsing."""
from __future__ import annotations

import os
import socket
import struct
from typing import Any

# Linux <linux/netlink.h> constants
NETLINK_CONNECTOR = 11
NLMSG_NOOP = 0x1
NLMSG_ERROR = 0x2
NLMSG_DONE = 0x3
NLMSG_OVERRUN = 0x4

# Linux <linux/connector.h> constants
CN_IDX_PROC = 0x1
CN_VAL_PROC = 0x1

# Linux <linux/cn_proc.h> constants
PROC_CN_MCAST_LISTEN = 1
PROC_CN_MCAST_IGNORE = 2

PROC_EVENT_NONE = 0x00000000
PROC_EVENT_FORK = 0x00000001
PROC_EVENT_EXEC = 0x00000002
PROC_EVENT_UID = 0x00000004
PROC_EVENT_GID = 0x00000040
PROC_EVENT_SID = 0x00000080
PROC_EVENT_PTRACE = 0x00000100
PROC_EVENT_COMM = 0x00000200
PROC_EVENT_NONZERO_EXIT = 0x20000000
PROC_EVENT_COREDUMP = 0x40000000
PROC_EVENT_EXIT = 0x80000000

# Kernel ABI structs verified on x86_64/arm64 Linux headers
_NLMSG_HDR = struct.Struct("=IHHII")      # 16 bytes: len, type, flags, seq, pid
_NLMSG_ERR = struct.Struct("=i")          # 4 bytes: error code
_CN_MSG_HDR = struct.Struct("=IIIIHH")    # 20 bytes: idx, val, seq, ack, len, flags
_PROC_EV_HDR = struct.Struct("=IIQ")      # 16 bytes: what, cpu, timestamp_ns
_PROC_FORK = struct.Struct("=iiii")       # 16 bytes: parent_pid, parent_tgid, child_pid, child_tgid
_PROC_EXEC = struct.Struct("=ii")         # 8 bytes:  process_pid, process_tgid
_PROC_EXIT = struct.Struct("=iiIIii")     # 24 bytes: process_pid, process_tgid, exit_code, exit_signal, parent_pid, parent_tgid
_PROC_ACK = struct.Struct("=I")           # 4 bytes:  err
_MCAST_OP = struct.Struct("=I")           # 4 bytes:  mcast_op
_PROC_INPUT = struct.Struct("=II")        # 8 bytes:  mcast_op, event_type


def nlmsg_align(length: int) -> int:
    """Align a Netlink message length to 4-byte NLMSG_ALIGNTO boundary."""
    return (int(length) + 3) & ~3


def pack_proc_cn_mcast(
    op: int = PROC_CN_MCAST_LISTEN,
    seq: int = 0,
    pid: int = 0,
    event_mask: int | None = None,
) -> bytes:
    """Pack a Netlink connector PROC_CN_MCAST_* control message."""
    if event_mask is None:
        payload = _MCAST_OP.pack(int(op))
    else:
        payload = _PROC_INPUT.pack(int(op), int(event_mask))

    cn_hdr = _CN_MSG_HDR.pack(
        CN_IDX_PROC,
        CN_VAL_PROC,
        int(seq),
        0,
        len(payload),
        0,
    )
    total_len = _NLMSG_HDR.size + len(cn_hdr) + len(payload)
    nl_hdr = _NLMSG_HDR.pack(total_len, NLMSG_DONE, 0, int(seq), int(pid))
    return nl_hdr + cn_hdr + payload


def pack_proc_event(
    what: int,
    event_payload: bytes,
    cpu: int = 0,
    timestamp_ns: int = 0,
    seq: int = 0,
    pid: int = 0,
) -> bytes:
    """Pack a complete Netlink + cn_msg + proc_event frame (useful for testing)."""
    proc_hdr = _PROC_EV_HDR.pack(int(what), int(cpu), int(timestamp_ns))
    body = proc_hdr + event_payload
    cn_hdr = _CN_MSG_HDR.pack(CN_IDX_PROC, CN_VAL_PROC, int(seq), 0, len(body), 0)
    total_len = _NLMSG_HDR.size + len(cn_hdr) + len(body)
    nl_hdr = _NLMSG_HDR.pack(total_len, NLMSG_DONE, 0, int(seq), int(pid))
    pad = nlmsg_align(total_len) - total_len
    return nl_hdr + cn_hdr + body + (b"\x00" * pad)


def parse_netlink_proc_events(buf: bytes) -> list[dict[str, Any]]:
    """Parse one or more Netlink connector process events from a raw socket buffer."""
    events: list[dict[str, Any]] = []
    offset = 0
    buf_len = len(buf)

    while offset + _NLMSG_HDR.size <= buf_len:
        nlmsg_len, nlmsg_type, _nlmsg_flags, _nlmsg_seq, _nlmsg_pid = _NLMSG_HDR.unpack_from(buf, offset)
        if nlmsg_len < _NLMSG_HDR.size or offset + nlmsg_len > buf_len:
            break

        msg_start = offset + _NLMSG_HDR.size
        msg_end = offset + nlmsg_len
        step = nlmsg_align(nlmsg_len)
        offset += step if step > 0 else _NLMSG_HDR.size

        if nlmsg_type in (NLMSG_NOOP, NLMSG_OVERRUN):
            continue

        if nlmsg_type == NLMSG_ERROR:
            if msg_start + _NLMSG_ERR.size <= msg_end:
                (err_code,) = _NLMSG_ERR.unpack_from(buf, msg_start)
                if err_code != 0:
                    events.append({"kind": "error", "errno": -err_code if err_code < 0 else err_code})
            continue

        if msg_start + _CN_MSG_HDR.size > msg_end:
            continue

        idx, val, _cn_seq, _cn_ack, cn_len, _cn_flags = _CN_MSG_HDR.unpack_from(buf, msg_start)
        if idx != CN_IDX_PROC or val != CN_VAL_PROC:
            continue

        ev_start = msg_start + _CN_MSG_HDR.size
        ev_end = min(msg_end, ev_start + cn_len)
        if ev_start + _PROC_EV_HDR.size > ev_end:
            continue

        what, cpu, timestamp_ns = _PROC_EV_HDR.unpack_from(buf, ev_start)
        data_start = ev_start + _PROC_EV_HDR.size

        if what == PROC_EVENT_FORK and data_start + _PROC_FORK.size <= ev_end:
            parent_pid, parent_tgid, child_pid, child_tgid = _PROC_FORK.unpack_from(buf, data_start)
            events.append(
                {
                    "kind": "fork",
                    "what": what,
                    "cpu": cpu,
                    "timestamp_ns": timestamp_ns,
                    "parent_pid": parent_pid,
                    "parent_tgid": parent_tgid,
                    "child_pid": child_pid,
                    "child_tgid": child_tgid,
                }
            )
        elif what == PROC_EVENT_EXEC and data_start + _PROC_EXEC.size <= ev_end:
            process_pid, process_tgid = _PROC_EXEC.unpack_from(buf, data_start)
            events.append(
                {
                    "kind": "exec",
                    "what": what,
                    "cpu": cpu,
                    "timestamp_ns": timestamp_ns,
                    "process_pid": process_pid,
                    "process_tgid": process_tgid,
                }
            )
        elif what == PROC_EVENT_EXIT and data_start + _PROC_EXIT.size <= ev_end:
            process_pid, process_tgid, exit_code, exit_signal, parent_pid, parent_tgid = _PROC_EXIT.unpack_from(
                buf, data_start
            )
            events.append(
                {
                    "kind": "exit",
                    "what": what,
                    "cpu": cpu,
                    "timestamp_ns": timestamp_ns,
                    "process_pid": process_pid,
                    "process_tgid": process_tgid,
                    "exit_code": exit_code,
                    "exit_signal": exit_signal,
                    "parent_pid": parent_pid,
                    "parent_tgid": parent_tgid,
                }
            )

    return events


class NetlinkProcConnector:
    """Blocking Netlink connector reader for kernel process lifecycle events."""

    def __init__(self, rcvbuf_bytes: int = 4 * 1024 * 1024) -> None:
        self._rcvbuf_bytes = int(rcvbuf_bytes)
        self._sock: socket.socket | None = None
        self._pid: int = os.getpid()
        self._seq: int = 0

    def open(self) -> None:
        if self._sock is not None:
            return
        sock = socket.socket(socket.AF_NETLINK, socket.SOCK_DGRAM, NETLINK_CONNECTOR)
        try:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self._rcvbuf_bytes)
            except OSError:
                pass
            sock.bind((self._pid, CN_IDX_PROC))
            self._seq += 1
            sock.sendall(pack_proc_cn_mcast(PROC_CN_MCAST_LISTEN, seq=self._seq, pid=self._pid))
        except BaseException:
            sock.close()
            raise
        self._sock = sock

    def recv_events(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        if self._sock is None:
            raise RuntimeError("NetlinkProcConnector is not open")
        self._sock.settimeout(timeout)
        try:
            data = self._sock.recv(65536)
        except TimeoutError:
            return []
        if not data:
            return []
        return parse_netlink_proc_events(data)

    def close(self) -> None:
        if self._sock is None:
            return
        try:
            self._seq += 1
            self._sock.sendall(pack_proc_cn_mcast(PROC_CN_MCAST_IGNORE, seq=self._seq, pid=self._pid))
        except OSError:
            pass
        finally:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
