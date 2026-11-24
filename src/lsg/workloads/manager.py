from __future__ import annotations

import json
import os
import signal
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from lsg.common.runner import run_command

OLLAMA_BASE = "http://127.0.0.1:11434"
PROTECTED_PROCS = {"gnome-shell", "xwayland", "mutter", "gdm-wayland-session", "gdm3", "systemd"}


def list_ollama_models(base_url: str = OLLAMA_BASE, timeout: float = 2.0) -> list[dict[str, Any]]:
    try:
        req = urllib.request.Request(f"{base_url}/api/ps", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
        models = []
        for m in data.get("models", []):
            vram_b = int(m.get("size_vram", m.get("size", 0)) or 0)
            models.append({
                "name": m.get("name", "unknown"),
                "vram_mib": round(vram_b / (1024 * 1024)),
                "expires_at": m.get("expires_at", ""),
            })
        return models
    except Exception:
        return []


def unload_ollama_model(model: str, base_url: str = OLLAMA_BASE, timeout: float = 5.0) -> tuple[bool, str]:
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


def classify_gpu_process(pid: int, name: str, ptype: str) -> dict[str, Any]:
    low = name.lower()
    cmdline, cgroup = "", ""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode(errors="ignore").lower()
    except OSError:
        pass
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text(errors="ignore").lower()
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

    return {"tag": tag, "protected": low in PROTECTED_PROCS}


def signal_process(pid: int, force: bool = False) -> tuple[bool, str]:
    sig = signal.SIGKILL if force else signal.SIGTERM
    sig_name = "SIGKILL" if force else "SIGTERM"
    try:
        os.kill(pid, sig)
        return True, f"Sent {sig_name} to PID {pid}"
    except PermissionError:
        flag = "-KILL" if force else "-TERM"
        res = run_command(["pkexec", "kill", flag, str(pid)], timeout=15.0)
        return (res.ok, f"Sent {sig_name} (elevated) to PID {pid}" if res.ok else f"Denied/cancelled for PID {pid}")
    except ProcessLookupError:
        return True, f"PID {pid} already exited"
    except OSError as exc:
        return False, str(exc)


def snapshot_workloads() -> dict[str, Any]:
    return {
        "ollama_models": list_ollama_models(),
        "docker": list_docker_containers(),
        "vms": list_libvirt_vms(),
    }
