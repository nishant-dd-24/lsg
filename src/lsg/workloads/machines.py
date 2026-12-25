"""Virtual machines: running ones found by their process, and ones libvirt or VirtualBox know about.

Most machines are started without a manager that could be asked, so /proc is the main source.
"""
from __future__ import annotations

import math
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path, PurePath
from typing import Any

from lsg.common.runner import run_command

# The system connection is read-only, because a full one can make the desktop ask for a password
_LIBVIRT = (["-c", "qemu:///session"], ["-r", "-c", "qemu:///system"])
_LIBVIRT_ROW = re.compile(r"^\s*(-|\d+)\s+(.+?)\s{2,}(\S.*?)\s*$")
_LIBVIRT_STATES = {"shut off": "off", "crashed": "off", "paused": "paused", "pmsuspended": "paused"}
_VBOX_ROW = re.compile(r'^"(.*)" \{([0-9a-fA-F-]+)\}$')
_VMX_LINE = re.compile(r'^\s*([\w.:]+)\s*=\s*"(.*)"\s*$')
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)([bkmgt]?)", re.IGNORECASE)
_MIB = {"b": 1 / 1024**2, "k": 1 / 1024, "": 1, "m": 1, "g": 1024, "t": 1024**2}
_OTHER = {"firecracker": "Firecracker", "cloud-hypervisor": "Cloud Hypervisor", "crosvm": "crosvm"}


def _options(text: str, implied: str) -> dict[str, str]:
    """Split a QEMU option such as 'guest=win11,debug-threads=on'. A doubled comma is a literal one."""
    found: dict[str, str] = {}
    for i, part in enumerate(text.replace(",,", "\0").split(",")):
        key, sep, value = part.partition("=")
        if not sep and i == 0:
            key, value = implied, part
        found[key] = value.replace("\0", ",")
    return found


def _after(argv: list[str], *names: str) -> list[str]:
    """The values given to an option, which may be written with one dash or two."""
    return [value for flag, value in zip(argv, argv[1:]) if flag.startswith("-") and flag.lstrip("-") in names]


def _mib(text: str) -> int | None:
    match = _SIZE.match(text)
    return round(float(match[1]) * _MIB[match[2].lower()]) if match else None


def _whole(text: str) -> int | None:
    return int(text) if text.isdecimal() else None


def _qemu(argv: list[str]) -> dict[str, Any] | None:
    machine: dict[str, str] = {}
    for value in _after(argv, "machine", "M"):
        machine |= _options(value, "type")
    if machine.get("type") == "none":
        return None  # libvirt starts these for a moment to learn what QEMU can do

    avd = _after(argv, "avd") or [arg[1:] for arg in argv[1:] if arg.startswith("@")]
    if avd:
        return {"name": avd[0], "kind": "Android emulator"}

    named: dict[str, str] = {}
    for value in _after(argv, "name"):
        named |= _options(value, "guest")
    disks = [_options(value, "").get("file", "") for value in _after(argv, "drive")] + _after(argv, "hda", "cdrom")
    disk = next((PurePath(d).stem for d in disks if d), "")

    memory: dict[str, str] = {}
    for value in _after(argv, "m"):
        memory |= _options(value, "size")
    smp: dict[str, str] = {}
    for value in _after(argv, "smp"):
        smp |= _options(value, "cpus")
    parts = [_whole(smp[key]) or 1 for key in ("sockets", "dies", "clusters", "cores", "threads") if key in smp]

    accel = [machine.get("accel", ""), *(_options(value, "accel").get("accel", "") for value in _after(argv, "accel"))]
    kvm = any("kvm" in value.split(":") for value in accel) or any(arg.lstrip("-") == "enable-kvm" for arg in argv[1:])
    return {
        "name": named.get("guest") or disk,
        "kind": "KVM" if kvm or PurePath(argv[0]).name in ("kvm", "qemu-kvm") else "QEMU",
        "memory_mib": _mib(memory.get("size", "128")),  # QEMU's own default
        "cpus": _whole(smp.get("cpus", "")) or math.prod(parts),
    }


def _virtualbox(argv: list[str]) -> dict[str, Any] | None:
    started = _after(argv, "startvm", "s")
    if not started:
        return None  # only asked for its version or help
    return {"name": (_after(argv, "comment") or started)[0], "kind": "VirtualBox", "uuid": started[0].strip("{}").lower()}


def _vmware(argv: list[str]) -> dict[str, Any] | None:
    path = next((arg for arg in reversed(argv) if arg.endswith(".vmx")), None)
    if path is None:
        return None
    settings: dict[str, str] = {}
    try:
        for line in Path(path).read_text(errors="replace").splitlines():
            if match := _VMX_LINE.match(line):
                settings[match[1].lower()] = match[2]
    except OSError:
        pass  # another user's machine
    return {
        "name": settings.get("displayname") or PurePath(path).stem,
        "kind": "VMware",
        "memory_mib": _whole(settings.get("memsize", "")),
        "cpus": _whole(settings.get("numvcpus", "1")) if settings else None,
    }


def _describe(argv: list[str]) -> dict[str, Any] | None:
    """What a command line says about the machine it runs, or None when it does not run one."""
    program = PurePath(argv[0]).name
    if program.startswith("qemu-system-") or program in ("qemu-kvm", "kvm"):
        return _qemu(argv)
    if program in ("VirtualBoxVM", "VBoxHeadless", "VBoxSDL"):
        return _virtualbox(argv)
    if program.startswith("vmware-vmx"):
        return _vmware(argv)
    if program in _OTHER:
        return {"name": (_after(argv, "id", "name") or [""])[0], "kind": _OTHER[program]}
    return None


def _process_facts(pdir: Path) -> tuple[int, str, int]:
    """Parent PID, start time and memory in use."""
    fields = (pdir / "stat").read_text(errors="replace").rpartition(")")[2].split()
    age = time.clock_gettime(time.CLOCK_BOOTTIME) - int(fields[19]) / os.sysconf("SC_CLK_TCK")
    started = datetime.fromtimestamp(time.time() - age, timezone.utc).isoformat(timespec="seconds")
    return int(fields[1]), started, round(int(fields[21]) * os.sysconf("SC_PAGE_SIZE") / 1024**2)


def running_machines(proc_root: Path = Path("/proc")) -> list[dict[str, Any]]:
    """Every machine that has a process on this computer, whoever started it."""
    found: dict[int, tuple[list[str], int, dict[str, Any]]] = {}
    for pdir in proc_root.iterdir():
        if not pdir.name.isdecimal():
            continue
        try:
            argv = (pdir / "cmdline").read_bytes().decode(errors="replace").rstrip("\0").split("\0")
            about = _describe(argv) if argv[0] else None
            if about is None:
                continue
            parent, started, used = _process_facts(pdir)
        except (OSError, ValueError, IndexError):
            continue  # it ended meanwhile
        pid = int(pdir.name)
        vm = {"memory_mib": None, "cpus": None, **about, "state": "running", "pid": pid, "started_at": started, "used_mib": used}
        vm["name"] = vm["name"] or f"Unnamed {vm['kind']} machine"
        found[pid] = (argv, parent, vm)

    machines: list[dict[str, Any]] = []
    daemons: dict[tuple[str, ...], dict[str, Any]] = {}
    for argv, parent, vm in found.values():
        if parent in found and found[parent][0] == argv:
            continue  # a helper of the same machine
        if any(arg.lstrip("-") == "daemonize" for arg in argv):
            # While QEMU moves to the background, the process that started it is still there
            twin = daemons.get(tuple(argv))
            if twin is not None:
                if vm["used_mib"] > twin["used_mib"]:
                    twin.update(vm)
                continue
            daemons[tuple(argv)] = vm
        machines.append(vm)
    return machines


def _known(name: str, kind: str, state: str) -> dict[str, Any]:
    return {"name": name, "kind": kind, "state": state, "pid": None, "started_at": None, "memory_mib": None, "used_mib": None, "cpus": None}


def libvirt_machines(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Machines defined in libvirt, for this user and for the whole system."""
    if not shutil.which("virsh"):
        return []
    machines = []
    for connection in _LIBVIRT:
        res = run_command(["env", "LC_ALL=C", "virsh", *connection, "list", "--all"], timeout=timeout)
        for line in res.stdout.splitlines() if res.ok else ():
            if match := _LIBVIRT_ROW.match(line):
                machines.append(_known(match[2], "libvirt", _LIBVIRT_STATES.get(match[3], "running")))
    return machines


def virtualbox_machines(timeout: float = 2.0) -> list[dict[str, Any]]:
    """Machines registered in VirtualBox. Which of them run is known from their processes."""
    if not shutil.which("VBoxManage"):
        return []
    res = run_command(["VBoxManage", "list", "vms"], timeout=timeout)
    rows = [_VBOX_ROW.match(line.strip()) for line in res.stdout.splitlines()] if res.ok else []
    return [{**_known(row[1], "VirtualBox", "off"), "uuid": row[2].lower()} for row in rows if row]


def list_machines(proc_root: Path = Path("/proc")) -> list[dict[str, Any]]:
    """All known machines, each of them once, running ones first."""
    # The managers are asked first, so a machine that starts meanwhile is not missed
    libvirt, virtualbox = libvirt_machines(), virtualbox_machines()
    machines = running_machines(proc_root)

    unclaimed = [vm for vm in machines if vm["kind"] in ("KVM", "QEMU")]
    for known in libvirt:
        twin = next((vm for vm in unclaimed if vm["name"] == known["name"]), None) if known["state"] != "off" else None
        if twin is None:
            machines.append(known)
        else:
            unclaimed.remove(twin)
            twin["state"] = known["state"]

    running = {key for vm in machines if vm["kind"] == "VirtualBox" for key in (vm["uuid"], vm["name"])}
    machines += [vm for vm in virtualbox if vm["uuid"] not in running and vm["name"] not in running]
    return sorted(machines, key=lambda vm: (vm["state"] == "off", vm["name"].lower(), vm["pid"] or 0))
