from __future__ import annotations

from pathlib import Path
from typing import Any

from lsg.collectors.filesystems import parse_mountinfo
from lsg.common.runner import run_command

REISUB_MASK = 244
SYSRQ_BITS = {
    4: "keyboard(R)",
    16: "sync(S)",
    32: "remount-ro(U)",
    64: "signal(E/I)",
    128: "reboot(B/O)",
}


def decode_sysrq_mask(val: int) -> list[str]:
    if val == 0:
        return ["disabled"]
    if val == 1:
        return ["all-enabled"]
    return [label for bit, label in SYSRQ_BITS.items() if val & bit]


def _sysrq_target_met(val: int, target: int) -> bool:
    # 0 (disabled) and 1 (all functions) are special kernel values, not bitmask members
    if target in (0, 1):
        return val == target
    return val == 1 or (val & target) == target


def inspect_sysrq(proc_root: Path = Path("/proc"), target: int = REISUB_MASK) -> dict[str, Any]:
    path = proc_root / "sys/kernel/sysrq"
    try:
        val = int(path.read_text().strip())
    except Exception as exc:
        return {"value": None, "flags": [], "target": target, "target_met": False, "error": str(exc)}

    source = ""
    res = run_command(["systemd-analyze", "cat-config", "sysctl.d"], timeout=3.0)
    if res.ok:
        cur_file = ""
        for line in res.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("# /"):
                cur_file = stripped[2:].strip()
            elif stripped and not stripped.startswith(("#", ";")) and "=" in stripped:
                key = stripped.split("=", 1)[0].strip()
                if key == "kernel.sysrq":
                    source = f"{cur_file} ({stripped})"

    return {
        "value": val,
        "flags": decode_sysrq_mask(val),
        "persistent_source": source or "kernel default",
        "reisub_ready": _sysrq_target_met(val, REISUB_MASK),
        "target": target,
        "target_met": _sysrq_target_met(val, target),
    }


def inspect_writeback(proc_root: Path = Path("/proc")) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("dirty_expire_centisecs", "dirty_writeback_centisecs"):
        p = proc_root / "sys/vm" / key
        try:
            cs = int(p.read_text().strip())
            out[key] = cs
            out[key.replace("_centisecs", "_sec")] = round(cs / 100.0, 1)
        except Exception:
            out[key] = None
    return out


def inspect_ntfs_shared(mountpoint: str = "/mnt/shared", mountinfo_path: Path = Path("/proc/self/mountinfo")) -> dict[str, Any]:
    mounts = parse_mountinfo(mountinfo_path)
    info = mounts.get(mountpoint)
    if not info:
        return {"mountpoint": mountpoint, "mounted": False, "dirty_warning": False}

    dirty_warn = False
    res = run_command(["journalctl", "-b", "-k", "-g", "ntfs3.*dirty|volume is dirty", "-n", "1", "--no-pager", "-q"], timeout=2.0)
    if res.ok and res.stdout.strip():
        dirty_warn = True

    return {
        "mountpoint": mountpoint,
        "mounted": True,
        "fstype": info["fstype"],
        "mode": info["mode"],
        "dirty_warning": dirty_warn,
    }


def run_protection_audit(
    proc_root: Path = Path("/proc"),
    mountinfo_path: Path = Path("/proc/self/mountinfo"),
    target_sysrq: int = REISUB_MASK,
) -> dict[str, Any]:
    return {
        "sysrq": inspect_sysrq(proc_root=proc_root, target=target_sysrq),
        "writeback": inspect_writeback(proc_root=proc_root),
        "ntfs_shared": inspect_ntfs_shared(mountinfo_path=mountinfo_path),
    }
