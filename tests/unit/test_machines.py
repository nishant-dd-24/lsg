"""Tests for finding virtual machines, from their processes and from the programs that manage them."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from lsg.common.runner import CommandResult
from lsg.workloads import machines
from lsg.workloads.machines import libvirt_machines, list_machines, running_machines, virtualbox_machines


def start(proc, pid, *argv, parent=1, pages=25600):
    pdir = proc / str(pid)
    pdir.mkdir()
    (pdir / "cmdline").write_bytes(b"".join(a.encode() + b"\0" for a in argv))
    fields = ["S", str(parent), *["0"] * 17, "100", "0", str(pages), "0"]
    (pdir / "stat").write_text(f"{pid} (a (odd) name) {' '.join(fields)}\n")


def only(proc, *argv):
    start(proc, 50, *argv)
    found = running_machines(proc)
    return found[0] if found else None


@pytest.fixture
def managers(monkeypatch):
    """Pretend that the given commands are installed and answer like this."""
    answers = {}
    monkeypatch.setattr(machines.shutil, "which", lambda name: name if any(name in key for key in answers) else None)

    def run(argv, timeout):
        text = next((text for key, text in answers.items() if key in " ".join(argv)), None)
        return CommandResult(tuple(argv), 1 if text is None else 0, text or "", "", False, 1)

    with patch.object(machines, "run_command", run):
        yield answers


@pytest.mark.parametrize(("argv", "expected"), [
    (["qemu-system-x86_64", "-name", "gitbox-adv", "-enable-kvm", "-smp", "4", "-m", "2048", "-daemonize"], ("gitbox-adv", "KVM", 2048, 4)),
    (["/usr/bin/qemu-system-x86_64", "-name", "guest=win11,debug-threads=on", "-machine", "pc-q35-8.2,accel=kvm", "-m", "size=4194304k",
      "-smp", "8,sockets=1,cores=4,threads=2"], ("win11", "KVM", 4096, 8)),
    (["qemu-system-aarch64", "--name", "a,,b", "-accel", "tcg", "-smp", "sockets=2,cores=3", "-m", "1.5G"], ("a,b", "QEMU", 1536, 6)),
    (["qemu-system-x86_64", "-accel", "kvm,thread=multi", "-drive", "if=none,file=/vm/base.qcow2,format=qcow2"], ("base", "KVM", 128, 1)),
    (["/usr/libexec/qemu-kvm", "-hda", "/vm/old.img", "-m", "1G"], ("old", "KVM", 1024, 1)),
    (["kvm"], ("Unnamed KVM machine", "KVM", 128, 1)),
    (["/sdk/emulator/qemu/linux-x86_64/qemu-system-x86_64-headless", "-avd", "Pixel_9"], ("Pixel_9", "Android emulator", None, None)),
    (["/usr/lib/virtualbox/VirtualBoxVM", "--comment", "Win 11", "--startvm", "ABCD-1"], ("Win 11", "VirtualBox", None, None)),
    (["/usr/lib/virtualbox/VBoxHeadless", "-s", "server"], ("server", "VirtualBox", None, None)),
    (["/usr/lib/vmware/bin/vmware-vmx", "-x", "/gone/Debian.vmx"], ("Debian", "VMware", None, None)),
    (["firecracker", "--id", "fc-1", "--api-sock", "/s"], ("fc-1", "Firecracker", None, None)),
    (["cloud-hypervisor", "--kernel", "/k"], ("Unnamed Cloud Hypervisor machine", "Cloud Hypervisor", None, None)),
])
def test_a_machine_is_read_from_its_command_line(tmp_path, argv, expected):
    vm = only(tmp_path, *argv)
    assert (vm["name"], vm["kind"], vm["memory_mib"], vm["cpus"]) == expected
    assert vm["pid"] == 50 and vm["state"] == "running" and vm["started_at"] and vm["used_mib"] == 100


@pytest.mark.parametrize("argv", [
    ["pgrep", "-f", "qemu-system-x86_64 -name gitbox"], ["qemu-x86_64", "./program"], ["qemu-img", "create", "a.qcow2"],
    ["qemu-system-x86_64", "-S", "-machine", "none,accel=kvm:tcg"], ["/usr/lib/virtualbox/VirtualBox"], ["VBoxHeadless", "--version"],
    ["vmware-vmx", "--version"], [],
])
def test_other_programs_are_not_machines(tmp_path, argv):
    assert only(tmp_path, *argv) is None


def test_vmware_settings_file(tmp_path):
    (tmp_path / "vm").mkdir()
    vmx = tmp_path / "vm" / "x.vmx"
    vmx.write_text('.encoding = "UTF-8"\ndisplayName = "Debian 13"\nmemsize = "2048"\nnumvcpus = "2"\n')
    vm = only(tmp_path, "/usr/lib/vmware/bin/vmware-vmx", "-x", str(vmx))
    assert (vm["name"], vm["memory_mib"], vm["cpus"]) == ("Debian 13", 2048, 2)


def test_one_machine_with_several_processes_is_shown_once(tmp_path):
    daemon = ("qemu-system-x86_64", "-name", "a", "-daemonize")
    start(tmp_path, 10, *daemon, parent=9, pages=256)
    start(tmp_path, 12, *daemon, parent=1)
    start(tmp_path, 20, "crosvm", "run", "k", parent=9)
    start(tmp_path, 21, "crosvm", "run", "k", parent=20)
    start(tmp_path, 30, "qemu-system-x86_64", "-name", "twin")
    start(tmp_path, 31, "qemu-system-x86_64", "-name", "twin")
    assert sorted(vm["pid"] for vm in running_machines(tmp_path)) == [12, 20, 30, 31]


def test_a_process_that_ends_meanwhile_is_skipped(tmp_path):
    start(tmp_path, 10, "kvm")
    (tmp_path / "10" / "stat").unlink()
    (tmp_path / "11").mkdir()
    assert running_machines(tmp_path) == []


def test_managers_that_are_missing_or_fail(tmp_path, managers):
    assert libvirt_machines() == [] == virtualbox_machines()
    managers["virsh -c nothing"] = ""
    managers["VBoxManage nothing"] = ""
    assert libvirt_machines() == [] == virtualbox_machines()


def test_the_system_libvirt_is_never_asked_with_full_rights(managers):
    managers["virsh"] = ""
    with patch.object(machines, "run_command", return_value=CommandResult((), 1, "", "", False, 1)) as run:
        libvirt_machines()
    system = [call.args[0] for call in run.call_args_list if "qemu:///system" in call.args[0]]
    assert len(system) == 1 and "-r" in system[0]


def test_libvirt_and_processes_are_merged(tmp_path, managers):
    managers["qemu:///session"] = " Id   Name         State\n----------------------------\n 1    dev box      paused\n -    old          shut off\n"
    managers["virsh -r -c qemu:///system"] = " Id   Name    State\n---------------------\n 4    remote  running\n\n"
    start(tmp_path, 10, "qemu-system-x86_64", "-name", "guest=dev box,debug-threads=on", "-enable-kvm")
    start(tmp_path, 11, "qemu-system-x86_64", "-name", "old")  # started by hand under the same name
    assert [(vm["name"], vm["kind"], vm["state"], vm["pid"]) for vm in list_machines(tmp_path)] == [
        ("dev box", "KVM", "paused", 10), ("old", "QEMU", "running", 11), ("remote", "libvirt", "running", None), ("old", "libvirt", "off", None)]


def test_virtualbox_and_processes_are_merged(tmp_path, managers):
    managers["VBoxManage list vms"] = '"Win 11" {ABCD-1}\n"server" {abcd-2}\n"spare" {abcd-3}\n'
    start(tmp_path, 10, "VirtualBoxVM", "--comment", "Win 11", "--startvm", "abcd-1")
    start(tmp_path, 11, "VBoxHeadless", "-s", "server")
    assert [(vm["name"], vm["state"], vm["pid"]) for vm in list_machines(tmp_path)] == [("server", "running", 11), ("Win 11", "running", 10), ("spare", "off", None)]
