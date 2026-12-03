"""Unit tests for Netlink Process Connector binary struct parsing and ProcmonService."""
from __future__ import annotations

import struct

from lsg.procmon.netlink import (
    CN_IDX_PROC,
    CN_VAL_PROC,
    NLMSG_DONE,
    NLMSG_ERROR,
    NLMSG_NOOP,
    PROC_CN_MCAST_IGNORE,
    PROC_CN_MCAST_LISTEN,
    PROC_EVENT_EXEC,
    PROC_EVENT_EXIT,
    PROC_EVENT_FORK,
    PROC_EVENT_NONE,
    nlmsg_align,
    pack_proc_cn_mcast,
    pack_proc_event,
    parse_netlink_proc_events,
)


def test_pack_proc_cn_mcast_control_frame():
    frame = pack_proc_cn_mcast(PROC_CN_MCAST_LISTEN, seq=7, pid=4242)
    assert len(frame) == 40  # 16 nlmsghdr + 20 cn_msg + 4 mcast_op
    nl_len, nl_type, nl_flags, nl_seq, nl_pid = struct.unpack_from("=IHHII", frame, 0)
    assert (nl_len, nl_type, nl_flags, nl_seq, nl_pid) == (40, NLMSG_DONE, 0, 7, 4242)

    idx, val, c_seq, c_ack, c_len, c_flags = struct.unpack_from("=IIIIHH", frame, 16)
    assert (idx, val, c_seq, c_ack, c_len, c_flags) == (CN_IDX_PROC, CN_VAL_PROC, 7, 0, 4, 0)
    (op,) = struct.unpack_from("=I", frame, 36)
    assert op == PROC_CN_MCAST_LISTEN

    frame_ign = pack_proc_cn_mcast(PROC_CN_MCAST_IGNORE, seq=8, pid=4242, event_mask=0x3)
    assert len(frame_ign) == 44
    op2, mask2 = struct.unpack_from("=II", frame_ign, 36)
    assert (op2, mask2) == (PROC_CN_MCAST_IGNORE, 0x3)


def test_parse_netlink_fork_exec_exit_and_alignment():
    fork_payload = struct.pack("=iiii", 100, 100, 201, 200)
    exec_payload = struct.pack("=ii", 200, 200)
    exit_payload = struct.pack("=iiIIii", 200, 200, 256, 17, 100, 100)
    ack_payload = struct.pack("=I", 0)

    f_fork = pack_proc_event(PROC_EVENT_FORK, fork_payload, cpu=3, timestamp_ns=123456789)
    f_exec = pack_proc_event(PROC_EVENT_EXEC, exec_payload, cpu=4, timestamp_ns=223456789)
    f_exit = pack_proc_event(PROC_EVENT_EXIT, exit_payload, cpu=5, timestamp_ns=323456789)
    f_ack = pack_proc_event(PROC_EVENT_NONE, ack_payload, cpu=0, timestamp_ns=1)

    assert len(f_fork) == 68
    assert len(f_exec) == 60
    assert len(f_exit) == 76

    # Also interleave an NLMSG_NOOP frame and unaligned trailing padding test
    noop = struct.pack("=IHHII", 16, NLMSG_NOOP, 0, 0, 0)
    combined = noop + f_ack + f_fork + f_exec + f_exit
    parsed = parse_netlink_proc_events(combined)
    assert len(parsed) == 3

    assert parsed[0] == {
        "kind": "fork",
        "what": PROC_EVENT_FORK,
        "cpu": 3,
        "timestamp_ns": 123456789,
        "parent_pid": 100,
        "parent_tgid": 100,
        "child_pid": 201,
        "child_tgid": 200,
    }
    assert parsed[1] == {
        "kind": "exec",
        "what": PROC_EVENT_EXEC,
        "cpu": 4,
        "timestamp_ns": 223456789,
        "process_pid": 200,
        "process_tgid": 200,
    }
    assert parsed[2] == {
        "kind": "exit",
        "what": PROC_EVENT_EXIT,
        "cpu": 5,
        "timestamp_ns": 323456789,
        "process_pid": 200,
        "process_tgid": 200,
        "exit_code": 256,
        "exit_signal": 17,
        "parent_pid": 100,
        "parent_tgid": 100,
    }


def test_parse_netlink_handles_errors_wrong_connector_and_truncation():
    # Wrong connector id should be skipped
    wrong_cn = (
        struct.pack("=IHHII", 52, NLMSG_DONE, 0, 1, 1)
        + struct.pack("=IIIIHH", 99, CN_VAL_PROC, 1, 0, 16, 0)
        + b"\x00" * 16
    )
    assert parse_netlink_proc_events(wrong_cn) == []

    # NLMSG_ERROR with errno=-1 (EPERM)
    err_pkt = struct.pack("=IHHII", 20, NLMSG_ERROR, 0, 1, 1) + struct.pack("=i", -1)
    assert parse_netlink_proc_events(err_pkt) == [{"kind": "error", "errno": 1}]

    # Truncated buffer does not raise
    assert parse_netlink_proc_events(b"\x10\x00") == []
    assert parse_netlink_proc_events(b"\xff\x00\x00\x00" + b"\x00" * 12) == []
    assert nlmsg_align(17) == 20
