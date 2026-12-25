"""An invisible GNOME desktop for the tests, so their windows neither appear on yours nor take its focus.

It is the real compositor drawing to a monitor that does not exist: windows are placed, resized,
maximized and drawn as on a visible desktop. Set LSG_TEST_DISPLAY=desktop to watch the tests instead.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

START_SECONDS = 20.0
# GTK expects this one. Nothing else of a desktop, such as a keyring or a file manager, is started for the tests
_ACCESSIBILITY = Path("/usr/share/dbus-1/services/org.a11y.Bus.service")
_BUS = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig><type>session</type><listen>unix:path={path}</listen><servicedir>{services}</servicedir><policy context="default">
<allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>
"""


def _end_with_parent() -> None:
    """Have the kernel stop this program when the tests are killed."""
    ctypes.CDLL(None).prctl(1, signal.SIGTERM)


class HiddenDesktop:
    def __init__(self) -> None:
        self._folder = Path(tempfile.mkdtemp(prefix="lsg-ui-"))  # short, because socket paths have a length limit
        self._running: list[subprocess.Popen[bytes]] = []

    def start(self) -> None:
        """Start the desktop and point this process at it."""
        bus, screen, home = (self._folder / name for name in ("bus", "screen", "home"))
        services = self._folder / "services"
        home.mkdir()
        services.mkdir()
        if _ACCESSIBILITY.exists():
            shutil.copy(_ACCESSIBILITY, services)
        (self._folder / "bus.conf").write_text(_BUS.format(path=bus, services=services))
        own = {f"XDG_{name}_HOME": str(home / name.lower()) for name in ("CONFIG", "DATA", "STATE", "CACHE")}
        shared = {"DBUS_SESSION_BUS_ADDRESS": f"unix:path={bus}", "GSETTINGS_BACKEND": "memory"}
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        env |= {**own, **shared, "HOME": str(home), "XDG_RUNTIME_DIR": str(self._folder)}
        self._run(["dbus-daemon", f"--config-file={self._folder / 'bus.conf'}", "--nofork"], env, bus)
        self._run(["gnome-shell", "--headless", "--wayland", "--no-x11", "--mode=user", "--virtual-monitor=1920x1080", f"--wayland-display={screen.name}"], env, screen)
        os.environ.pop("DISPLAY", None)
        os.environ.update(shared, WAYLAND_DISPLAY=str(screen), GDK_BACKEND="wayland")

    def _run(self, command: list[str], env: dict[str, str], ready: Path) -> None:
        log = self._folder / f"{command[0]}.log"
        with log.open("wb") as out:
            program = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=out, preexec_fn=_end_with_parent)
        self._running.append(program)
        until = time.monotonic() + START_SECONDS
        while not ready.exists():
            if program.poll() is not None or time.monotonic() > until:
                raise RuntimeError(f"{command[0]} did not start:\n{log.read_text(errors='replace')[-2000:]}")
            time.sleep(0.02)

    def stop(self) -> None:
        for program in reversed(self._running):
            program.terminate()
            try:
                program.wait(5)
            except subprocess.TimeoutExpired:
                program.kill()
                program.wait()
        shutil.rmtree(self._folder, ignore_errors=True)


def wanted() -> bool:
    """Whether to hide the tests. Without GNOME Shell they use whatever display there is."""
    return os.environ.get("LSG_TEST_DISPLAY") != "desktop" and all(map(shutil.which, ("gnome-shell", "dbus-daemon")))
