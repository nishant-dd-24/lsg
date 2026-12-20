from __future__ import annotations

import json
import os
import signal
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from lsg.common.config import ConfigError, load_config
from lsg.common.runner import run_command

OLLAMA_BASE = "http://127.0.0.1:11434"
PROTECTED_PROCS = {
    "gnome-shell",
    "xwayland",
    "xorg",
    "mutter",
    "gdm-wayland-session",
    "gdm-x-session",
    "gdm-session-worker",
    "gnome-session-binary",
    "gdm3",
    "systemd",
    "dbus-daemon",
    "dbus-broker",
}
_PROTECTED_COMM_PREFIXES = {p[:15] for p in PROTECTED_PROCS if len(p) > 15}


def _matches_protected_name(candidate: str) -> bool:
    low = os.path.basename(candidate.strip()).lower()
    if not low:
        return False
    return low in PROTECTED_PROCS or low in _PROTECTED_COMM_PREFIXES


def _read_proc_identities(pid: int, proc_root: Path = Path("/proc")) -> tuple[list[str], bool]:
    """Return candidate process names for pid and whether /proc/<pid> was inspectable."""
    pdir = proc_root / str(pid)
    names: list[str] = []
    readable = False

    try:
        comm = (pdir / "comm").read_text(errors="ignore").strip()
        if comm:
            names.append(comm)
        readable = True
    except OSError:
        pass

    try:
        raw_cmd = (pdir / "cmdline").read_bytes()
        argv0 = raw_cmd.split(b"\x00", 1)[0].decode(errors="ignore").strip()
        if argv0:
            names.append(os.path.basename(argv0))
        readable = True
    except OSError:
        pass

    try:
        exe = os.readlink(pdir / "exe")
        if exe:
            names.append(os.path.basename(exe))
        readable = True
    except OSError:
        pass

    return names, readable


def _is_protected_process(pid: int, name: str = "", proc_root: Path = Path("/proc")) -> tuple[bool, str]:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return True, f"system PID {pid}"
    if pid == os.getpid():
        return True, f"own LSG process (PID {pid})"
    if name and _matches_protected_name(name):
        return True, os.path.basename(name.strip()).lower()
    names, _ = _read_proc_identities(pid, proc_root=proc_root)
    for cand in names:
        if _matches_protected_name(cand):
            return True, cand.lower()
    return False, ""


def list_ollama_models(base_url: str = OLLAMA_BASE, timeout: float = 2.0) -> list[dict[str, Any]]:
    try:
        req = urllib.request.Request(f"{base_url}/api/ps", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        if not isinstance(data, dict):
            return []
        models = []
        for m in data.get("models") or []:
            if not isinstance(m, dict):
                continue
            vram_b = int(m.get("size_vram", m.get("size", 0)) or 0)
            models.append({
                "name": str(m.get("name", "unknown")),
                "vram_mib": round(vram_b / (1024 * 1024)),
                "expires_at": str(m.get("expires_at", "")),
            })
        return models
    except Exception:
        return []


def unload_ollama_model(model: str, base_url: str = OLLAMA_BASE, timeout: float = 5.0) -> tuple[bool, str]:
    if not model or not isinstance(model, str):
        return False, "Invalid model name"
    payload = json.dumps({"model": model, "keep_alive": 0}).encode()
    req = urllib.request.Request(
        f"{base_url}/api/generate",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200, f"Unloaded {model} via Ollama API"
    except Exception as exc:
        return False, f"Failed to unload {model}: {exc}"


def list_docker_containers(timeout: float = 3.0) -> dict[str, Any]:
    res = run_command(["docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}"], timeout=timeout)
    if not res.ok:
        return {"available": False, "containers": [], "reason": res.error or res.stderr.strip()}
    containers = []
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            containers.append({"id": parts[0], "name": parts[1], "status": parts[2], "image": parts[3]})
    return {"available": True, "containers": containers}


def list_libvirt_vms(timeout: float = 2.0) -> dict[str, Any]:
    res = run_command(["virsh", "list", "--all", "--name"], timeout=timeout)
    if not res.ok:
        return {"available": False, "vms": []}
    vms = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return {"available": True, "vms": vms}


def classify_gpu_process(pid: int, name: str, ptype: str, proc_root: Path = Path("/proc")) -> dict[str, Any]:
    low = name.lower()
    cmdline, cgroup = "", ""
    try:
        cmdline = (proc_root / str(pid) / "cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="ignore").lower()
    except OSError:
        pass
    try:
        cgroup = (proc_root / str(pid) / "cgroup").read_text(errors="ignore").lower()
    except OSError:
        pass

    if "docker" in cgroup or "containerd" in cgroup or "docker" in low:
        tag = "Docker"
    elif any(k in low or k in cmdline for k in ("ollama", "llama-server", "llama-cli", "vllm", "kobold", "lmstudio")):
        tag = "LLM"
    elif any(k in low for k in ("qemu", "virtualbox", "vmware", "virt-manager")):
        tag = "VM"
    elif any(k in low or k in cmdline for k in ("wine", "proton", "steam", "gamescope", ".exe")):
        tag = "Game"
    elif ptype == "C":
        tag = "Compute"
    elif ptype == "G":
        tag = "Graphics"
    else:
        tag = "GPU"

    protected, _ = _is_protected_process(pid, name, proc_root=proc_root)
    return {"tag": tag, "protected": protected}


def signal_process(pid: int, force: bool = False, proc_root: Path = Path("/proc")) -> tuple[bool, str]:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False, f"Refused invalid or system PID {pid}"
    if pid == os.getpid():
        return False, f"Refused to signal own LSG process (PID {pid})"

    protected, match = _is_protected_process(pid, proc_root=proc_root)
    if protected:
        return False, f"Refused to signal PID {pid} ({match}): compositor/session process is protected"

    sig = signal.SIGKILL if force else signal.SIGTERM
    sig_name = "SIGKILL" if force else "SIGTERM"
    try:
        os.kill(pid, sig)
        return True, f"Sent {sig_name} to PID {pid}"
    except PermissionError:
        _, readable = _read_proc_identities(pid, proc_root=proc_root)
        if not readable:
            return False, f"Refused elevated signal for PID {pid}: unable to verify process identity"
        flag = "-KILL" if force else "-TERM"
        res = run_command(["pkexec", "kill", flag, "--", str(pid)], timeout=15.0)
        return (res.ok, f"Sent {sig_name} (elevated) to PID {pid}" if res.ok else f"Denied/cancelled for PID {pid}")
    except ProcessLookupError:
        return True, f"PID {pid} already exited"
    except OSError as exc:
        return False, str(exc)


def _action_refusal(*, needs_ollama_unload: bool = False) -> str | None:
    """Return why the current config forbids workload actions, or None if they are allowed.

    The config is read on every call so a change applies to the next action. An unreadable
    config refuses the action.
    """
    try:
        cfg = load_config()
    except (ConfigError, OSError) as exc:
        return f"Refused: cannot verify permissions, config error: {exc}"
    if cfg["protection"]["observe_only"]:
        return "Refused: Observe-Only Mode is on (turn it off in Settings to allow actions)"
    if needs_ollama_unload and not cfg["workloads"]["allow_ollama_unload"]:
        return "Refused: Ollama unload is not allowed (enable it in Settings)"
    return None


def action_refusals() -> dict[str, str | None]:
    """Why each kind of workload action is off right now, or None, for showing in the dashboard."""
    reasons = {"signal": _action_refusal(), "unload": _action_refusal(needs_ollama_unload=True)}
    return {kind: why.removeprefix("Refused: ") if why else None for kind, why in reasons.items()}


def request_signal(pid: int, force: bool = False) -> tuple[bool, str]:
    """Signal a process on the user's behalf if the config allows it."""
    refusal = _action_refusal()
    return (False, refusal) if refusal else signal_process(pid, force)


def request_ollama_unload(model: str) -> tuple[bool, str]:
    """Unload an Ollama model on the user's behalf if the config allows it."""
    refusal = _action_refusal(needs_ollama_unload=True)
    return (False, refusal) if refusal else unload_ollama_model(model)


def snapshot_workloads() -> dict[str, Any]:
    return {
        "ollama_models": list_ollama_models(),
        "docker": list_docker_containers(),
        "vms": list_libvirt_vms(),
    }
