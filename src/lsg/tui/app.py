"""Stdlib curses TUI controller and non-blocking event loop for LSG."""
from __future__ import annotations

import curses
import os
from pathlib import Path
import sqlite3
import sys
import threading
import time
import uuid
from typing import Any, Callable

from lsg.common.client import query_daemon
from lsg.daemon.service import default_socket_path
from lsg.storage.db import Storage
from lsg.tui.theme import TuiPalette, init_theme
from lsg.tui.views_events import (
    cycle_event_category,
    fetch_events_log,
    filter_events_by_category,
    render_events_view,
)
from lsg.tui.views_history import (
    boot_choice_ids,
    build_history_query_params,
    cycle_boot_selection,
    cycle_time_window,
    fetch_boot_sessions,
    fetch_process_history,
    fetch_process_timeline,
    render_history_view,
)
from lsg.tui.views_live import (
    SORT_KEYS,
    TuiState,
    extract_dgpu_pill,
    filter_and_sort_tui_processes,
    render_hardware_view,
    render_inspector_view,
    render_overview_view,
)
from lsg.tui.widgets import (
    VIEW_TABS,
    draw_footer,
    draw_header,
    draw_section_rule,
    render_scrollable_lines,
)
from lsg.workloads.manager import snapshot_workloads

VALID_VIEWS = ("overview", "hardware", "inspector", "history", "events")
_VIEW_BY_KEY = {num: key for num, key, _ in VIEW_TABS}


def subscription_for_view(view: str | None) -> tuple[int, list[str]]:
    """Map active TUI view to daemon subscribe (tier, scopes)."""
    if view == "hardware":
        return 2, ["hardware"]
    if view == "inspector":
        return 2, ["hardware", "tasks"]
    return 1, []


def _resolve_socket_label(offline: bool = False) -> str:
    if offline:
        return "sqlite (offline)"
    env_sock = os.environ.get("LSG_SOCKET", "").strip()
    if env_sock:
        return env_sock
    return "local"


def build_help_lines() -> list[tuple[str, str]]:
    """Build keybinding reference lines for the (?) Help overlay."""
    return [
        ("section", "GLOBAL KEYBINDINGS"),
        ("normal", "  1 .. 5       Switch views (Overview, Hardware, Inspector, History, Events)"),
        ("normal", "  r            Refresh active view (re-queries History or Events + Workloads)"),
        ("normal", "  ?            Toggle this keybindings help overlay"),
        ("normal", "  q            Quit LSG TUI (releases daemon lease with tier=0)"),
        ("section", "VIEW 3 — LIVE KERNEL INSPECTOR"),
        ("normal", "  j / k / Pg   Move cursor across live processes (or scroll /proc modal)"),
        ("normal", "  /            Inline filter by comm, PID, or cmdline (Enter:apply, Esc:clear)"),
        ("normal", "  s            Cycle sort order (Runnable -> RSS -> Threads -> PID)"),
        ("normal", "  Enter        Inspect /proc/<pid> internals on demand (Esc to close)"),
        ("section", "VIEW 4 — 90-DAY PROCESS HISTORY"),
        ("normal", "  b / B        Cycle boot session (b) or open full Boot Session Picker modal (B)"),
        ("normal", "  t            Cycle time window (1h -> 24h -> 7d -> 30d -> 90d)"),
        ("normal", "  /            Inline search filter (comm, cmdline, PID, or cgroup unit)"),
        ("normal", "  j / k / Pg   Navigate process history table"),
        ("normal", "  Enter        Open Start-to-End Lifecycle Detail View"),
        ("section", "VIEW 4 — LIFECYCLE DETAIL VIEW"),
        ("normal", "  p            Jump directly to Parent process timeline"),
        ("normal", "  1 .. 9       Jump to direct Child process #1..#9"),
        ("normal", "  Tab / [ / ]  Select child process in list, then Enter to open"),
        ("normal", "  Backspace    Pop navigation stack back to previous process"),
        ("normal", "  j / k / Pg   Scroll lifecycle details, sparklines, and overlapping events"),
        ("normal", "  Esc          Return to Process History table"),
        ("section", "VIEW 5 — EVENTS & ACTIVE WORKLOADS"),
        ("normal", "  f            Cycle event category (ALL -> gpu_wake -> threshold -> daemon -> recovery)"),
        ("normal", "  j / k / Pg   Navigate events (expands gpu_wake culprit details when selected)"),
        ("normal", "  r            Refresh events log (limit 100) and on-demand workloads summary"),
    ]


class LsgTuiApp:
    """Interactive curses TUI controller with scoped daemon leases and offline fallback."""

    def __init__(
        self,
        initial_view: str = "overview",
        interval: float | None = None,
        query_fn: Callable[[str, dict[str, Any] | None, float], dict[str, Any] | None] | None = None,
        offline: bool = False,
        db_path: Path | None = None,
        workloads_fn: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.client_id = str(uuid.uuid4())
        self._offline = bool(offline)
        self._db_path = db_path
        self._query_fn = query_fn or (
            lambda cmd, extra=None, timeout=2.0: query_daemon(cmd, extra=extra, timeout=timeout)
        )
        self._workloads_fn = workloads_fn or snapshot_workloads
        self._interval_override = max(0.2, float(interval)) if interval is not None else None
        view = initial_view if initial_view in VALID_VIEWS else "overview"
        self.state = TuiState(
            client_id=self.client_id,
            active_view=view,
            socket_label=_resolve_socket_label(offline=self._offline),
            offline=self._offline,
        )
        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._worker_thread: threading.Thread | None = None
        self._subscribe_needed = not self._offline
        self._last_subscribe_mono = -1e9
        self._heartbeat_sec = 5.0
        self._inspect_seq = 0
        self._hist_seq = 0
        self._tl_seq = 0
        self._events_seq = 0
        self._workloads_seq = 0
        self._offline_seeded = False
        self._dirty = True
        self._shutdown_sent = False

    def current_subscription(self) -> tuple[int, list[str]]:
        if self._offline:
            return 0, []
        with self._state_lock:
            return subscription_for_view(self.state.active_view)

    def effective_poll_interval(self) -> float:
        if self._offline:
            return 5.0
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
        if self._offline:
            return None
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

    def _load_offline_snapshot(self) -> None:
        try:
            st = Storage(self._db_path) if self._db_path is not None else Storage()
            with st:
                readings = st.latest_readings()
                events = st.recent_events(limit=100)
                daemon_state = st.get_state("daemon") or {}
        except (sqlite3.Error, OSError) as exc:
            with self._state_lock:
                self.state.daemon_up = False
                self.state.last_error = str(exc)
                self._dirty = True
            return

        with self._state_lock:
            self.state.daemon_up = False
            self.state.paused = bool(daemon_state.get("paused", False)) if isinstance(daemon_state, dict) else False
            self.state.status_data = {
                "readings": readings,
                "deep": None,
                "procmon_connected": False,
            }
            self.state.events = list(events)
            if not self.state.events_view.loaded:
                self.state.events_view.events = list(events)
                self.state.events_view.source_mode = "sqlite"
            self.state.last_error = ""
            self._offline_seeded = True
            self._dirty = True

    def poll_once(self, now_mono: float | None = None) -> None:
        """Send subscribe (if needed or >=5s heartbeat) and fetch status + events.

        In History view (View 4), never polls boot_sessions, process_history,
        process_timeline, or workload subprocesses. In --offline mode, skips
        daemon RPCs completely and loads cached SQLite readings read-only once.
        """
        if self._offline:
            if not self._offline_seeded:
                self._load_offline_snapshot()
            return

        now_t = time.monotonic() if now_mono is None else now_mono
        if self._subscribe_needed or (now_t - self._last_subscribe_mono) >= self._heartbeat_sec:
            self._subscribe_needed = False
            self.send_subscribe()
            self._last_subscribe_mono = now_t

        with self._state_lock:
            active_view = self.state.active_view

        live = self._query_fn("status", None, 2.0)
        if isinstance(live, dict) and live.get("ok", True):
            events: list[dict[str, Any]] | None = None
            if active_view != "history":
                ev_limit = 100 if active_view == "events" else 40
                ev_resp = self._query_fn("events", {"limit": ev_limit}, 2.0)
                if isinstance(ev_resp, dict):
                    events = list(ev_resp.get("events") or [])
            with self._state_lock:
                self.state.daemon_up = True
                self.state.paused = bool(live.get("paused", False))
                self.state.status_data = live
                if events is not None:
                    self.state.events = events
                    if active_view == "events":
                        self.state.events_view.events = list(events)
                        self.state.events_view.source_mode = "daemon"
                        self.state.events_view.loaded = True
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
        self._subscribe_needed = not self._offline
        self._worker_thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker_thread.start()
        with self._state_lock:
            view = self.state.active_view
            hist_loaded = self.state.history.loaded
            ev_loaded = self.state.events_view.loaded
        if view == "history" and not hist_loaded:
            self.trigger_refresh_history(reload_boots=True)
        elif view == "events" and not ev_loaded:
            self.trigger_refresh_events(include_workloads=True)

    def shutdown(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=0.5)
        if not self._offline and not self._shutdown_sent:
            self._shutdown_sent = True
            try:
                self.send_subscribe(tier=0, scopes=[])
            except Exception:
                pass

    def switch_view(self, view: str) -> None:
        if view not in VALID_VIEWS:
            return
        load_history = False
        load_events = False
        with self._state_lock:
            self.state.active_view = view
            self.state.scroll_offset = 0
            self.state.help_open = False
            self.state.inspector_filtering = False
            self.state.inspect_modal_open = False
            self.state.history.filtering = False
            self.state.history.boot_modal_open = False
            self._subscribe_needed = not self._offline
            self._dirty = True
            if view == "history" and not self.state.history.loaded:
                load_history = True
            elif view == "events":
                load_events = True
        self._wake_event.set()
        if load_history:
            self.trigger_refresh_history(reload_boots=True)
        elif load_events:
            self.trigger_refresh_events(include_workloads=True)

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

    def trigger_refresh_history(self, reload_boots: bool = True) -> None:
        """On-demand boot_sessions + process_history fetch on a background thread."""
        with self._state_lock:
            self._hist_seq += 1
            seq = self._hist_seq
            hist = self.state.history
            hist.loading_boots = bool(reload_boots)
            hist.loading_procs = True
            hist.error_msg = ""
            sel_boot = hist.selected_boot_id
            search_txt = hist.search_text
            win_key = hist.time_window
            self._dirty = True

        def worker() -> None:
            boot_id_for_query = sel_boot
            boots_res: list[dict[str, Any]] | None = None
            src_mode = "sqlite" if self._offline else "daemon"
            err_msg = ""

            if reload_boots:
                boots_res, b_src, b_err = fetch_boot_sessions(
                    self._query_fn,
                    limit=30,
                    offline=self._offline,
                    db_path=self._db_path,
                )
                src_mode = b_src
                if b_err:
                    err_msg = b_err
                if boot_id_for_query is not None:
                    valid_ids = {str(b.get("boot_id") or "") for b in boots_res}
                    if boot_id_for_query not in valid_ids:
                        boot_id_for_query = None

            params = build_history_query_params(
                boot_id=boot_id_for_query,
                search_text=search_txt,
                time_window=win_key,
                limit=200,
            )
            procs_res, p_src, p_err = fetch_process_history(
                self._query_fn,
                params,
                offline=self._offline,
                db_path=self._db_path,
            )
            src_mode = p_src or src_mode
            if p_err:
                err_msg = p_err

            with self._state_lock:
                if seq != self._hist_seq:
                    return
                hist_state = self.state.history
                if boots_res is not None:
                    hist_state.boots = boots_res
                    hist_state.selected_boot_id = boot_id_for_query
                hist_state.processes = procs_res
                hist_state.source_mode = src_mode
                hist_state.error_msg = err_msg
                hist_state.loaded = True
                hist_state.loading_boots = False
                hist_state.loading_procs = False
                hist_state.selected_idx = 0 if not procs_res else min(hist_state.selected_idx, len(procs_res) - 1)
                self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    def trigger_load_timeline(
        self,
        boot_id: str | None,
        pid: int,
        start_ticks: int | None = None,
        push_current: bool = False,
    ) -> None:
        """Fetch process_timeline on demand (with optional navigation stack push)."""
        with self._state_lock:
            hist = self.state.history
            if push_current and hist.detail_target is not None:
                hist.nav_stack.append(hist.detail_target)
            self._tl_seq += 1
            seq = self._tl_seq
            eff_boot = boot_id or hist.selected_boot_id or (
                self.state.status_data.get("boot_id") if isinstance(self.state.status_data, dict) else None
            )
            hist.detail_open = True
            hist.detail_loading = True
            hist.detail_target = (str(eff_boot or ""), int(pid), start_ticks)
            hist.detail_payload = None
            hist.detail_scroll = 0
            hist.detail_child_idx = 0
            self._dirty = True

        def worker() -> None:
            resp = fetch_process_timeline(
                self._query_fn,
                boot_id=eff_boot,
                pid=int(pid),
                start_ticks=start_ticks,
                offline=self._offline,
                db_path=self._db_path,
            )
            with self._state_lock:
                if seq != self._tl_seq:
                    return
                hist_state = self.state.history
                hist_state.detail_loading = False
                hist_state.detail_payload = resp
                hist_state.detail_child_idx = 0
                if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("instance"), dict):
                    inst = resp["instance"]
                    hist_state.detail_target = (
                        str(inst.get("boot_id") or eff_boot or ""),
                        int(inst["pid"]),
                        int(inst["start_ticks"]) if inst.get("start_ticks") is not None else start_ticks,
                    )
                self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    def trigger_refresh_events(self, include_workloads: bool = True) -> None:
        """On-demand events log (limit=100) fetch with SQLite fallback."""
        with self._state_lock:
            self._events_seq += 1
            seq = self._events_seq
            self.state.events_view.loading_events = True
            self.state.events_view.error_msg = ""
            self._dirty = True

        def worker() -> None:
            ev_list, src_mode, err_msg = fetch_events_log(
                self._query_fn,
                limit=100,
                offline=self._offline,
                db_path=self._db_path,
            )
            with self._state_lock:
                if seq != self._events_seq:
                    return
                ev_state = self.state.events_view
                ev_state.events = ev_list
                ev_state.source_mode = src_mode
                ev_state.error_msg = err_msg
                ev_state.loaded = True
                ev_state.loading_events = False
                self.state.events = list(ev_list)
                self._dirty = True

        threading.Thread(target=worker, daemon=True).start()
        if include_workloads:
            self.trigger_refresh_workloads()

    def trigger_refresh_workloads(self) -> None:
        """On-demand active workloads snapshot (only called on View 5 entry / refresh)."""
        with self._state_lock:
            self._workloads_seq += 1
            seq = self._workloads_seq
            self.state.events_view.loading_workloads = True
            self._dirty = True

        def worker() -> None:
            try:
                wl = self._workloads_fn()
            except Exception:
                wl = {"ollama_models": [], "docker": {"available": False, "containers": []}, "vms": {"available": False, "vms": []}}
            with self._state_lock:
                if seq != self._workloads_seq:
                    return
                ev_state = self.state.events_view
                ev_state.workloads = wl if isinstance(wl, dict) else {}
                ev_state.workloads_loaded = True
                ev_state.loading_workloads = False
                self._dirty = True

        threading.Thread(target=worker, daemon=True).start()

    def _current_inspector_rows(self) -> list[dict[str, Any]]:
        deep = self.state.status_data.get("deep")
        procs = (deep.get("processes") or []) if isinstance(deep, dict) else []
        return filter_and_sort_tui_processes(procs, self.state.inspector_filter, self.state.inspector_sort)

    @staticmethod
    def _nav_delta_index(key: int, current: int, max_idx: int, page_size: int) -> int | None:
        """Compute updated clamped index/scroll for j/k/arrows/PgUp/PgDn, or None if unhandled."""
        if key in (ord("j"), getattr(curses, "KEY_DOWN", 258)):
            return min(max_idx, current + 1)
        if key in (ord("k"), getattr(curses, "KEY_UP", 259)):
            return max(0, current - 1)
        if key == getattr(curses, "KEY_NPAGE", 338):
            return min(max_idx, current + max(1, page_size))
        if key == getattr(curses, "KEY_PPAGE", 339):
            return max(0, current - max(1, page_size))
        return None

    def _handle_filter_key(self, key: int, view: str) -> bool:
        if view == "inspector":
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

        # History inline filter typing mode
        hist = self.state.history
        if key == 27:
            had_text = bool(hist.search_text)
            hist.search_text = ""
            hist.filtering = False
            hist.selected_idx = 0
            hist.scroll_offset = 0
            self._dirty = True
            if had_text:
                self.trigger_refresh_history(reload_boots=False)
            return True
        if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
            hist.filtering = False
            hist.selected_idx = 0
            hist.scroll_offset = 0
            self._dirty = True
            self.trigger_refresh_history(reload_boots=False)
            return True
        if key in (8, 127, getattr(curses, "KEY_BACKSPACE", 263)):
            hist.search_text = hist.search_text[:-1]
            hist.selected_idx = 0
            self._dirty = True
            return True
        if 32 <= key <= 126:
            hist.search_text += chr(key)
            hist.selected_idx = 0
            self._dirty = True
            return True
        return True

    def _handle_history_detail_key(self, key: int, page_size: int) -> bool:
        hist = self.state.history
        if key in (ord("q"), ord("Q")):
            return False
        if key == 27:  # Esc returns to process history table
            hist.detail_open = False
            hist.nav_stack.clear()
            self._dirty = True
            return True
        if key == ord("?"):
            self.state.help_open = True
            self.state.help_scroll = 0
            self._dirty = True
            return True
        if key in (ord("r"), ord("R")):
            if hist.detail_target is not None:
                b_id, pid, ticks = hist.detail_target
                self.trigger_load_timeline(b_id or None, pid, ticks, push_current=False)
            return True
        if key in (8, 127, getattr(curses, "KEY_BACKSPACE", 263)):
            if hist.nav_stack:
                prev_boot, prev_pid, prev_ticks = hist.nav_stack.pop()
                self.trigger_load_timeline(prev_boot or None, prev_pid, prev_ticks, push_current=False)
            return True

        payload = hist.detail_payload if isinstance(hist.detail_payload, dict) else {}
        cur_boot = hist.detail_target[0] if hist.detail_target else ""
        if key in (ord("p"), ord("P")):
            parent = payload.get("parent")
            if isinstance(parent, dict) and parent.get("pid") is not None:
                self.trigger_load_timeline(
                    str(parent.get("boot_id") or cur_boot or ""),
                    int(parent["pid"]),
                    int(parent["start_ticks"]) if parent.get("start_ticks") is not None else None,
                    push_current=True,
                )
            return True

        children = payload.get("children") or []
        if ord("1") <= key <= ord("9"):
            c_idx = key - ord("1")
            if 0 <= c_idx < len(children):
                ch = children[c_idx]
                self.trigger_load_timeline(
                    str(ch.get("boot_id") or cur_boot or ""),
                    int(ch["pid"]),
                    int(ch["start_ticks"]) if ch.get("start_ticks") is not None else None,
                    push_current=True,
                )
            return True

        if key in (9, ord("]")):  # Tab or ] selects next child
            if children:
                hist.detail_child_idx = (hist.detail_child_idx + 1) % len(children)
                self._dirty = True
            return True
        if key == ord("["):
            if children:
                hist.detail_child_idx = (hist.detail_child_idx - 1) % len(children)
                self._dirty = True
            return True
        if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
            if children:
                sel = max(0, min(hist.detail_child_idx, len(children) - 1))
                ch = children[sel]
                self.trigger_load_timeline(
                    str(ch.get("boot_id") or cur_boot or ""),
                    int(ch["pid"]),
                    int(ch["start_ticks"]) if ch.get("start_ticks") is not None else None,
                    push_current=True,
                )
            return True

        new_scroll = self._nav_delta_index(key, hist.detail_scroll, 100_000, page_size)
        if new_scroll is not None:
            hist.detail_scroll = new_scroll
            self._dirty = True
            return True
        return True

    def _handle_overlay_or_modal_key(self, key: int, page_size: int) -> bool | None:
        """Handle active overlays/modals; returns None if no modal consumed the key."""
        if self.state.help_open:
            if key in (ord("q"), ord("Q")):
                return False
            if key in (27, ord("?")):
                self.state.help_open = False
                self._dirty = True
                return True
            nxt = self._nav_delta_index(key, self.state.help_scroll, 100_000, page_size)
            if nxt is not None:
                self.state.help_scroll = nxt
                self._dirty = True
            return True

        if self.state.inspect_modal_open:
            if key in (ord("q"), ord("Q")):
                return False
            if key == 27:
                self.state.inspect_modal_open = False
                self._dirty = True
                return True
            if key == ord("?"):
                self.state.help_open = True
                self.state.help_scroll = 0
                self._dirty = True
                return True
            if key in (ord("r"), ord("R")) and self.state.inspector_selected_pid is not None:
                self.trigger_inspect_pid(self.state.inspector_selected_pid)
                return True
            nxt = self._nav_delta_index(key, self.state.inspect_scroll, 100_000, page_size)
            if nxt is not None:
                self.state.inspect_scroll = nxt
                self._dirty = True
            return True

        if self.state.active_view == "history" and self.state.history.boot_modal_open:
            hist = self.state.history
            choices = boot_choice_ids(hist.boots)
            if key in (ord("q"), ord("Q")):
                return False
            if key in (27, ord("b"), ord("B")):
                hist.boot_modal_open = False
                self._dirty = True
                return True
            nxt = self._nav_delta_index(key, hist.boot_modal_idx, len(choices) - 1, page_size)
            if nxt is not None:
                hist.boot_modal_idx = nxt
                self._dirty = True
                return True
            if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                idx = max(0, min(hist.boot_modal_idx, len(choices) - 1))
                hist.selected_boot_id = choices[idx]
                hist.boot_modal_open = False
                hist.selected_idx = 0
                hist.scroll_offset = 0
                self.trigger_refresh_history(reload_boots=False)
            return True

        if self.state.active_view == "history" and self.state.history.detail_open:
            return self._handle_history_detail_key(key, page_size)
        return None

    def handle_key(self, key: int, page_size: int = 15) -> bool:
        """Handle a single curses key code; return False to exit TUI."""
        if key == -1:
            return True
        if key == getattr(curses, "KEY_RESIZE", -2):
            self._dirty = True
            return True

        with self._state_lock:
            # 1. Inline filter typing mode (Inspector or History)
            if self.state.inspector_filtering:
                return self._handle_filter_key(key, "inspector")
            if self.state.active_view == "history" and self.state.history.filtering:
                return self._handle_filter_key(key, "history")

            # 2. Overlays & modals (Help, /proc Inspect, Boot Picker, Lifecycle Detail)
            modal_res = self._handle_overlay_or_modal_key(key, page_size)
            if modal_res is not None:
                return modal_res

            # 3. Global quit & help
            if key in (ord("q"), ord("Q")):
                return False
            if key == ord("?"):
                self.state.help_open = True
                self.state.help_scroll = 0
                self._dirty = True
                return True

            # 4. View switch 1..5
            ch = chr(key) if 0 <= key <= 255 else ""
            if ch in _VIEW_BY_KEY:
                self.switch_view(_VIEW_BY_KEY[ch])
                return True

            # 5. Manual refresh
            if key in (ord("r"), ord("R")):
                if self.state.active_view == "history":
                    self.trigger_refresh_history(reload_boots=True)
                    if not self._offline:
                        self._wake_event.set()
                elif self.state.active_view == "events":
                    self.trigger_refresh_events(include_workloads=True)
                    if not self._offline:
                        self._wake_event.set()
                else:
                    if self._offline:
                        self._offline_seeded = False
                    self._wake_event.set()
                self._dirty = True
                return True

            # 6. View 3: Inspector navigation / filter / sort / inspect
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
                    nxt = self._nav_delta_index(key, self.state.inspector_selected_idx, len(rows) - 1, page_size)
                    if nxt is not None:
                        self.state.inspector_selected_idx = nxt
                        self.state.inspector_selected_pid = int(rows[nxt]["pid"])
                        self._dirty = True
                        return True
                    if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                        sel = max(0, min(self.state.inspector_selected_idx, len(rows) - 1))
                        pid = int(rows[sel]["pid"])
                        self.trigger_inspect_pid(pid)
                        return True

            # 7. View 4: History navigation / boot / time window / search / detail
            elif self.state.active_view == "history":
                hist = self.state.history
                if key == ord("b"):
                    hist.selected_boot_id = cycle_boot_selection(hist.selected_boot_id, hist.boots)
                    hist.selected_idx = 0
                    hist.scroll_offset = 0
                    self.trigger_refresh_history(reload_boots=False)
                    return True
                if key == ord("B"):
                    choices = boot_choice_ids(hist.boots)
                    hist.boot_modal_idx = choices.index(hist.selected_boot_id) if hist.selected_boot_id in choices else 0
                    hist.boot_modal_open = True
                    self._dirty = True
                    return True
                if key in (ord("t"), ord("T")):
                    hist.time_window = cycle_time_window(hist.time_window)
                    hist.selected_idx = 0
                    hist.scroll_offset = 0
                    self.trigger_refresh_history(reload_boots=False)
                    return True
                if key == ord("/"):
                    hist.filtering = True
                    self._dirty = True
                    return True
                if key == 27 and hist.search_text:
                    hist.search_text = ""
                    hist.selected_idx = 0
                    hist.scroll_offset = 0
                    self.trigger_refresh_history(reload_boots=False)
                    return True

                procs = hist.processes
                if procs:
                    nxt = self._nav_delta_index(key, hist.selected_idx, len(procs) - 1, page_size)
                    if nxt is not None:
                        hist.selected_idx = nxt
                        self._dirty = True
                        return True
                    if key in (10, 13, getattr(curses, "KEY_ENTER", 343)):
                        sel = max(0, min(hist.selected_idx, len(procs) - 1))
                        proc = procs[sel]
                        self.trigger_load_timeline(
                            proc.get("boot_id"),
                            int(proc["pid"]),
                            int(proc["start_ticks"]) if proc.get("start_ticks") is not None else None,
                            push_current=False,
                        )
                        return True

            # 8. View 5: Events category filter & navigation
            elif self.state.active_view == "events":
                ev_state = self.state.events_view
                if key in (ord("f"), ord("F")):
                    ev_state.category_filter = cycle_event_category(ev_state.category_filter)
                    ev_state.selected_idx = 0
                    ev_state.scroll_offset = 0
                    self._dirty = True
                    return True
                raw_ev = ev_state.events if (ev_state.loaded or ev_state.events) else (self.state.events or [])
                filtered = filter_events_by_category(raw_ev, ev_state.category_filter)
                if filtered:
                    nxt = self._nav_delta_index(key, ev_state.selected_idx, len(filtered) - 1, page_size)
                    if nxt is not None:
                        ev_state.selected_idx = nxt
                        self._dirty = True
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
            if self.state.help_open:
                if y_start < y_end:
                    draw_section_rule(
                        win, y_start, 1, max(1, max_x - 2),
                        "LSG TUI Keybindings Reference",
                        palette,
                        "Esc/?:Close",
                    )
                help_lines = build_help_lines()
                self.state.help_scroll = render_scrollable_lines(
                    win, help_lines, self.state.help_scroll, palette, y_start + 1, y_end, max_x
                )
                hints = "Esc/?:Close  j/k:Scroll  q:Quit"
            elif view == "overview":
                render_overview_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  ?:Help  q:Quit"
            elif view == "hardware":
                render_hardware_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  r:Refresh  ?:Help  q:Quit"
            elif view == "inspector":
                render_inspector_view(win, self.state, palette, y_start, y_end, max_x)
                if self.state.inspect_modal_open:
                    hints = "Esc:Close  r:Refresh PID  j/k:Scroll  ?:Help  q:Quit"
                elif self.state.inspector_filtering:
                    hints = "Type filter  Enter:Apply  Esc:Clear"
                else:
                    hints = "1-5:Views  j/k:Move  /:Filter  s:Sort  Enter:Inspect  r:Refresh  ?:Help  q:Quit"
            elif view == "history":
                render_history_view(win, self.state, palette, y_start, y_end, max_x)
                if self.state.history.detail_open:
                    hints = "Esc:Back  p:Parent  1-9:Child  Bksp:Pop  j/k:Scroll  ?:Help  q:Quit"
                elif self.state.history.boot_modal_open:
                    hints = "j/k:Select Boot  Enter:Apply  Esc:Close  q:Quit"
                elif self.state.history.filtering:
                    hints = "Type filter (comm/cmdline/pid/cgroup)  Enter:Query  Esc:Clear"
                else:
                    hints = "1-5:Views  b/B:Boot  t:Win  /:Filt  Enter:Trace  r:Ref  ?:Help  q:Quit"
            else:
                render_events_view(win, self.state, palette, y_start, y_end, max_x)
                hints = "1-5:Views  f:Filter Category  j/k:Move  r:Refresh  ?:Help  q:Quit"

            footer_status = "offline DB" if self._offline else (self.state.last_error if not self.state.daemon_up else "")
            draw_footer(win, hints, palette, status_msg=footer_status)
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


TuiApp = LsgTuiApp


def run_tui(
    initial_view: str = "overview",
    interval: float | None = None,
    offline: bool = False,
) -> int:
    os.environ.setdefault("ESCDELAY", "25")
    app = LsgTuiApp(initial_view=initial_view, interval=interval, offline=offline)
    try:
        return curses.wrapper(app._curses_main)
    except KeyboardInterrupt:
        return 0
    except curses.error as exc:
        print(f"TUI terminal error (requires interactive TTY): {exc}", file=sys.stderr)
        return 1
    finally:
        app.shutdown()
