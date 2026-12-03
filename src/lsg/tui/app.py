"""Stdlib curses TUI controller and non-blocking event loop for LSG."""
from __future__ import annotations

import curses
import os
import sys
import threading
import time
import uuid
from typing import Any, Callable

from lsg.common.client import query_daemon
from lsg.daemon.service import default_socket_path
from lsg.tui.theme import TuiPalette, init_theme
from lsg.tui.views_live import (
    SORT_KEYS,
    TuiState,
    extract_dgpu_pill,
    filter_and_sort_tui_processes,
    render_events_stub_view,
    render_hardware_view,
    render_history_stub_view,
    render_inspector_view,
    render_overview_view,
)
from lsg.tui.widgets import VIEW_TABS, draw_footer, draw_header

VALID_VIEWS = ("overview", "hardware", "inspector", "history", "events")
_VIEW_BY_KEY = {num: key for num, key, _ in VIEW_TABS}


def subscription_for_view(view: str | None) -> tuple[int, list[str]]:
    """Map active TUI view to daemon subscribe (tier, scopes)."""
    if view == "hardware":
        return 2, ["hardware"]
    if view == "inspector":
        return 2, ["hardware", "tasks"]
    return 1, []


def _resolve_socket_label() -> str:
    env_sock = os.environ.get("LSG_SOCKET", "").strip()
    if env_sock:
        return env_sock
    return "local"


class LsgTuiApp:
    """Interactive curses TUI controller with scoped daemon leases and worker polling."""

    def __init__(
        self,
        initial_view: str = "overview",
        interval: float | None = None,
        query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None = None,
    ) -> None:
        self.client_id = str(uuid.uuid4())
        self._query_fn = query_fn or (
            lambda cmd, extra=None, timeout=2.0: query_daemon(cmd, extra=extra, timeout=timeout)
        )
        self._interval_override = max(0.2, float(interval)) if interval is not None else None
        view = initial_view if initial_view in VALID_VIEWS else "overview"
        self.state = TuiState(
            client_id=self.client_id,
            active_view=view,
            socket_label=_resolve_socket_label(),
        )
        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._subscribe_needed = True
        self._last_subscribe_mono = -1e9
        self._heartbeat_sec = 5.0
        self._inspect_seq = 0
        self._dirty = True
        self._shutdown_sent = False

    def current_subscription(self) -> tuple[int, list[str]]:
        with self._state_lock:
            return subscription_for_view(self.state.active_view)

    def effective_poll_interval(self) -> float:
        with self._state_lock:
            if not self.state.daemon_up:
                return 3.0
            if self._interval_override is not None:
                return self._interval_override
            tier, _ = subscription_for_view(self.state.active_view)
            return 1.0 if tier >= 2 else 1.5

    def send_subscribe(
        self,
        tier: int | None = None,
        scopes: list[str] | None = None,
    ) -> dict[str, Any] | None:
        if tier is None:
            t, sc = self.current_subscription()
        else:
            t = int(tier)
            sc = list(scopes) if (scopes is not None and t >= 2) else []
        payload = {
            "client_id": self.client_id,
            "tier": t,
            "scopes": sc,
        }
        return self._query_fn("subscribe", payload, 0.5 if t == 0 else 2.0)

    def poll_once(self, now_mono: float | None = None) -> None:
        """Send subscribe (if needed or >=5s heartbeat) and fetch status + events."""
        now_t = time.monotonic() if now_mono is None else now_mono
        if self._subscribe_needed or (now_t - self._last_subscribe_mono) >= self._heartbeat_sec:
            self._subscribe_needed = False
            self.send_subscribe()
            self._last_subscribe_mono = now_t

        live = self._query_fn("status", None, 2.0)
        if isinstance(live, dict) and live.get("ok", True):
            ev_resp = self._query_fn("events", {"limit": 40}, 2.0)
            events = (ev_resp.get("events") or []) if isinstance(ev_resp, dict) else []
            with self._state_lock:
                self.state.daemon_up = True
                self.state.paused = bool(live.get("paused", False))
                self.state.status_data = live
                self.state.events = list(events)
                self.state.last_error = ""
        else:
            with self._state_lock:
                self.state.daemon_up = False
                self.state.last_error = f"offline ({default_socket_path()})"
        self._dirty = True

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            try:
                self.poll_once()
            except Exception as exc:
                with self._state_lock:
                    self.state.last_error = str(exc)
                    self._dirty = True
            wait_sec = self.effective_poll_interval()
            self._wake_event.wait(timeout=wait_sec)

    def start(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._shutdown_sent = False
        self._subscribe_needed = True
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=0.5)
        if not self._shutdown_sent:
            self._shutdown_sent = True
            try:
                self.send_subscribe(tier=0, scopes=[])
            except Exception:
                pass

    def switch_view(self, view: str) -> None:
        if view not in VALID_VIEWS:
            return
        with self._state_lock:
            self.state.active_view = view
            self.state.scroll_offset = 0
            self.state.inspector_filtering = False
            self.state.inspect_modal_open = False
            self._subscribe_needed = True
            self._dirty = True
        self._wake_event.set()

    def trigger_inspect_pid(self, pid: int) -> None:
        with self._state_lock:
            self._inspect_seq += 1
            seq = self._inspect_seq
            self.state.inspector_selected_pid = int(pid)
            self.state.inspect_modal_open = True
            self.state.inspect_loading = True
            self.state.inspect_payload = None
            self.state.inspect_scroll = 0
            self._dirty = True

        def worker() -> None:
            try:
                resp = self._query_fn("inspect_pid", {"pid": int(pid)}, 3.0)
            except Exception as exc:
                resp = {"ok": False, "pid": int(pid), "error": str(exc)}
            with self._state_lock:
                if seq == self._inspect_seq:
                    self.state.inspect_loading = False
                    self.state.inspect_payload = resp
                    self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    def _current_inspector_rows(self) -> list[dict[str, Any]]:
        deep = self.state.status_data.get("deep")
        procs = (deep.get("processes") or []) if isinstance(deep, dict) else []
        return filter_and_sort_tui_processes(procs, self.state.inspector_filter, self.state.inspector_sort)

    def handle_key(self, key: int, page_size: int = 15) -> bool:
        """Handle a single curses key code; return False to exit TUI."""
        if key == -1:
            return True
        if key == getattr(curses, "KEY_RESIZE", -2):
            self._dirty = True
            return True

        with self._state_lock:
            # Filter typing mode in Inspector
            if self.state.inspector_filtering:
                if key == 27:  # Esc clears & exits filter mode
                    self.state.inspector_filter = ""
                    self.state.inspector_filtering = False
                    self.state.inspector_selected_idx = 0
                    self.state.scroll_offset = 0
                elif key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                    self.state.inspector_filtering = False
                elif key in (8, 127, getattr(curses, "KEY_BACKSPACE", 263)):
                    self.state.inspector_filter = self.state.inspector_filter[:-1]
                    self.state.inspector_selected_idx = 0
                elif 32 <= key <= 126:
                    self.state.inspector_filter += chr(key)
                    self.state.inspector_selected_idx = 0
                self._dirty = True
                return True

            # Modal open inside Inspector
            if self.state.inspect_modal_open:
                if key in (ord("q"), ord("Q")):
                    return False
                if key == 27:
                    self.state.inspect_modal_open = False
                    self._dirty = True
                    return True
                if key in (ord("r"), ord("R")) and self.state.inspector_selected_pid is not None:
                    self.trigger_inspect_pid(self.state.inspector_selected_pid)
                    return True
                if key in (ord("j"), getattr(curses, "KEY_DOWN", 258)):
                    self.state.inspect_scroll += 1
                    self._dirty = True
                    return True
                if key in (ord("k"), getattr(curses, "KEY_UP", 259)):
                    self.state.inspect_scroll = max(0, self.state.inspect_scroll - 1)
                    self._dirty = True
                    return True
                if key == getattr(curses, "KEY_NPAGE", 338):
                    self.state.inspect_scroll += max(1, page_size)
                    self._dirty = True
                    return True
                if key == getattr(curses, "KEY_PPAGE", 339):
                    self.state.inspect_scroll = max(0, self.state.inspect_scroll - max(1, page_size))
                    self._dirty = True
                    return True

            # Global quit
            if key in (ord("q"), ord("Q")):
                return False

            # View switch 1..5
            ch = chr(key) if 0 <= key <= 255 else ""
            if ch in _VIEW_BY_KEY:
                self.switch_view(_VIEW_BY_KEY[ch])
                return True

            # Manual refresh
            if key in (ord("r"), ord("R")):
                self._wake_event.set()
                self._dirty = True
                return True

            # Inspector navigation / filter / sort / inspect
            if self.state.active_view == "inspector":
                if key == ord("/"):
                    self.state.inspector_filtering = True
                    self._dirty = True
                    return True
                if key == 27 and self.state.inspector_filter:
                    self.state.inspector_filter = ""
                    self.state.inspector_selected_idx = 0
                    self.state.scroll_offset = 0
                    self._dirty = True
                    return True
                if key in (ord("s"), ord("S")):
                    cur = self.state.inspector_sort
                    idx = SORT_KEYS.index(cur) if cur in SORT_KEYS else 0
                    self.state.inspector_sort = SORT_KEYS[(idx + 1) % len(SORT_KEYS)]
                    self.state.inspector_selected_idx = 0
                    self._dirty = True
                    return True

                rows = self._current_inspector_rows()
                if rows:
                    if key in (ord("j"), getattr(curses, "KEY_DOWN", 258)):
                        self.state.inspector_selected_idx = min(len(rows) - 1, self.state.inspector_selected_idx + 1)
                        self.state.inspector_selected_pid = int(rows[self.state.inspector_selected_idx]["pid"])
                        self._dirty = True
                        return True
                    if key in (ord("k"), getattr(curses, "KEY_UP", 259)):
                        self.state.inspector_selected_idx = max(0, self.state.inspector_selected_idx - 1)
                        self.state.inspector_selected_pid = int(rows[self.state.inspector_selected_idx]["pid"])
                        self._dirty = True
                        return True
                    if key == getattr(curses, "KEY_NPAGE", 338):
                        self.state.inspector_selected_idx = min(len(rows) - 1, self.state.inspector_selected_idx + max(1, page_size))
                        self.state.inspector_selected_pid = int(rows[self.state.inspector_selected_idx]["pid"])
                        self._dirty = True
                        return True
                    if key == getattr(curses, "KEY_PPAGE", 339):
                        self.state.inspector_selected_idx = max(0, self.state.inspector_selected_idx - max(1, page_size))
                        self.state.inspector_selected_pid = int(rows[self.state.inspector_selected_idx]["pid"])
                        self._dirty = True
                        return True
                    if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                        sel = max(0, min(self.state.inspector_selected_idx, len(rows) - 1))
                        pid = int(rows[sel]["pid"])
                        self.trigger_inspect_pid(pid)
                        return True

        return True

    def render(self, win: Any, palette: TuiPalette) -> None:
        max_y, max_x = win.getmaxyx()
        win.erase()
        with self._state_lock:
            readings = self.state.status_data.get("readings") or {}
            tier, scopes = self.current_subscription()
            gpu_txt, gpu_st = extract_dgpu_pill(readings)
            status_meta = {
                "daemon_up": self.state.daemon_up,
                "paused": self.state.paused,
                "tier": self.state.status_data.get("tier", tier) if self.state.daemon_up else 0,
                "scopes": self.state.status_data.get("scopes", scopes) if self.state.daemon_up else [],
                "socket_label": self.state.socket_label,
                "gpu_pill_text": gpu_txt,
                "gpu_pill_status": gpu_st,
            }
            draw_header(win, self.state.active_view, status_meta, palette)

            y_start = 3
            y_end = max(y_start, max_y - 1)
            view = self.state.active_view
            if view == "overview":
                render_overview_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  q:Quit"
            elif view == "hardware":
                render_hardware_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  q:Quit"
            elif view == "inspector":
                render_inspector_view(win, self.state, palette, y_start, y_end, max_x)
                if self.state.inspect_modal_open:
                    hints = "Esc:Close  r:Refresh PID  j/k:Scroll  q:Quit"
                elif self.state.inspector_filtering:
                    hints = "Type filter  Enter:Apply  Esc:Clear"
                else:
                    hints = "1-5:Views  j/k:Move  /:Filter  s:Sort  Enter:Inspect  r:Refresh  q:Quit"
            elif view == "history":
                render_history_stub_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  q:Quit"
            else:
                render_events_stub_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  q:Quit"

            draw_footer(win, hints, palette, status_msg=self.state.last_error if not self.state.daemon_up else "")
            self._dirty = False
        win.refresh()

    def _curses_main(self, stdscr: Any) -> int:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.nodelay(True)
        stdscr.timeout(100)
        stdscr.keypad(True)
        palette = init_theme()
        self.start()
        try:
            while not self._stop_event.is_set():
                if self._dirty:
                    self.render(stdscr, palette)
                key = stdscr.getch()
                if key == curses.KEY_RESIZE:
                    try:
                        curses.update_lines_cols()
                    except Exception:
                        pass
                    self._dirty = True
                    continue
                if key != -1:
                    max_y, _ = stdscr.getmaxyx()
                    if not self.handle_key(key, page_size=max(5, max_y - 10)):
                        break
        finally:
            self.shutdown()
        return 0


def run_tui(initial_view: str = "overview", interval: float | None = None) -> int:
    os.environ.setdefault("ESCDELAY", "25")
    app = LsgTuiApp(initial_view=initial_view, interval=interval)
    try:
        return curses.wrapper(app._curses_main)
    except KeyboardInterrupt:
        return 0
    except curses.error as exc:
        print(f"TUI terminal error (requires interactive TTY): {exc}", file=sys.stderr)
        return 1
    finally:
        app.shutdown()
