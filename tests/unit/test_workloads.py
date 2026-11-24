"""Tests for workload manager: signal_process protection, pkexec hygiene, and workload parsing."""
from __future__ import annotations

import os
from unittest.mock import patch

from lsg.common.runner import CommandResult
from lsg.workloads.manager import (
    classify_gpu_process,
    list_docker_containers,
    list_libvirt_vms,
    list_ollama_models,
    signal_process,
    unload_ollama_model,
)


def _make_fake_proc(tmp_path, pid: int, comm: str = "", cmdline: str = "", cgroup: str = "0::/user.slice\n"):
    pdir = tmp_path / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    if comm:
        (pdir / "comm").write_text(f"{comm}\n")
    if cmdline:
        (pdir / "cmdline").write_bytes(cmdline.encode())
    (pdir / "cgroup").write_text(cgroup)
    return pdir


def test_refuses_invalid_and_self_pids(tmp_path):
    for bad_pid in (-1, 0, 1, os.getpid()):
        ok, msg = signal_process(bad_pid, force=True, proc_root=tmp_path)
        assert ok is False
        assert "refused" in msg.lower()


def test_protected_process_cannot_be_signalled(tmp_path):
    """signal_process refuses compositor/session processes including 15-char truncated comm."""
    for idx, comm in enumerate(("gnome-shell", "mutter", "systemd", "xwayland", "gdm-wayland-ses"), start=5000):
        _make_fake_proc(tmp_path, idx, comm=comm)
        with patch("os.kill") as mock_kill, patch("lsg.workloads.manager.run_command") as mock_cmd:
            ok, msg = signal_process(idx, force=True, proc_root=tmp_path)
            assert ok is False, f"Expected refusal for {comm}, got: {msg}"
            assert "protected" in msg.lower()
            mock_kill.assert_not_called()
            mock_cmd.assert_not_called()


def test_protected_process_detected_via_cmdline(tmp_path):
    _make_fake_proc(tmp_path, 5100, comm="MainThread", cmdline="/usr/libexec/gdm-wayland-session\x00--display")
    with patch("os.kill") as mock_kill:
        ok, msg = signal_process(5100, force=False, proc_root=tmp_path)
        assert ok is False
        assert "protected" in msg.lower()
        mock_kill.assert_not_called()


def test_signal_process_refuses_pkexec_when_identity_unreadable(tmp_path):
    """Do not elevate via pkexec if /proc/<pid> identity could not be verified."""
    with patch("os.kill", side_effect=PermissionError), patch("lsg.workloads.manager.run_command") as mock_cmd:
        ok, msg = signal_process(99999, force=False, proc_root=tmp_path)
        assert ok is False
        assert "unable to verify" in msg.lower()
        mock_cmd.assert_not_called()


def test_signal_process_pkexec_uses_double_dash_for_verified_pid(tmp_path):
    _make_fake_proc(tmp_path, 6001, comm="ollama")
    ok_res = CommandResult(("pkexec", "kill", "-TERM", "--", "6001"), 0, "", "", False, 20)
    with patch("os.kill", side_effect=PermissionError), patch("lsg.workloads.manager.run_command", return_value=ok_res) as mock_cmd:
        ok, msg = signal_process(6001, force=False, proc_root=tmp_path)
        assert ok is True
        mock_cmd.assert_called_once_with(["pkexec", "kill", "-TERM", "--", "6001"], timeout=15.0)


def test_signal_process_already_exited(tmp_path):
    _make_fake_proc(tmp_path, 99999, comm="dead_process")
    with patch("os.kill", side_effect=ProcessLookupError):
        ok, msg = signal_process(99999, force=False, proc_root=tmp_path)
        assert ok is True
        assert "already exited" in msg.lower()


def test_classify_gpu_process_variants(tmp_path):
    _make_fake_proc(tmp_path, 1234, comm="python3", cmdline="python3\x00train.py", cgroup="0::/docker/abc123\n")
    assert classify_gpu_process(1234, "python3", "C", proc_root=tmp_path) == {"tag": "Docker", "protected": False}

    _make_fake_proc(tmp_path, 5678, comm="ollama_llama", cmdline="ollama_llama_server\x00--model\x00llama3")
    assert classify_gpu_process(5678, "ollama_llama_server", "C", proc_root=tmp_path) == {"tag": "LLM", "protected": False}

    _make_fake_proc(tmp_path, 1111, comm="gnome-shell", cmdline="/usr/bin/gnome-shell")
    assert classify_gpu_process(1111, "gnome-shell", "G", proc_root=tmp_path)["protected"] is True

    _make_fake_proc(tmp_path, 2222, comm="wine", cmdline="wine\x00game.exe")
    assert classify_gpu_process(2222, "wine", "G", proc_root=tmp_path) == {"tag": "Game", "protected": False}


def test_docker_unavailable_and_timeout():
    result = CommandResult(
        argv=("docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}"),
        returncode=None,
        stdout="",
        stderr="",
        timed_out=True,
        duration_ms=3000,
        error="command timed out after 3.0s",
    )
    with patch("lsg.workloads.manager.run_command", return_value=result):
        dk = list_docker_containers()
    assert dk["available"] is False
    assert "timed out" in dk["reason"]


def test_docker_parses_containers():
    result = CommandResult(
        argv=("docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Image}}"),
        returncode=0,
        stdout="abc123\tmy-app\tUp 2 hours\tnginx:latest\nmalformed_line\n",
        stderr="",
        timed_out=False,
        duration_ms=50,
    )
    with patch("lsg.workloads.manager.run_command", return_value=result):
        dk = list_docker_containers()
    assert dk["available"] is True
    assert len(dk["containers"]) == 1
    assert dk["containers"][0]["name"] == "my-app"
    assert dk["containers"][0]["image"] == "nginx:latest"


def test_libvirt_timeout_and_success():
    timeout_res = CommandResult(("virsh", "list", "--all", "--name"), None, "", "", True, 2000, "timeout")
    with patch("lsg.workloads.manager.run_command", return_value=timeout_res):
        assert list_libvirt_vms() == {"available": False, "vms": []}

    ok_res = CommandResult(("virsh", "list", "--all", "--name"), 0, "win11\n\ndev-vm\n", "", False, 30)
    with patch("lsg.workloads.manager.run_command", return_value=ok_res):
        assert list_libvirt_vms() == {"available": True, "vms": ["win11", "dev-vm"]}


def test_ollama_error_and_malformed_json():
    with patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
        assert list_ollama_models(base_url="http://127.0.0.1:11434", timeout=0.1) == []

    class _FakeResp:
        def __init__(self, body: bytes, status: int = 200):
            self._body = body
            self.status = status
        def read(self):
            return self._body
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    with patch("urllib.request.urlopen", return_value=_FakeResp(b'{"models": null}')):
        assert list_ollama_models() == []

    with patch("urllib.request.urlopen", return_value=_FakeResp(b'{"models": [{"name": "qwen2.5", "size_vram": 4294967296}]}')):
        models = list_ollama_models()
        assert len(models) == 1
        assert models[0]["name"] == "qwen2.5"
        assert models[0]["vram_mib"] == 4096

    ok, msg = unload_ollama_model("")
    assert ok is False
    with patch("urllib.request.urlopen", return_value=_FakeResp(b"{}", status=200)):
        ok, msg = unload_ollama_model("qwen2.5")
        assert ok is True
