"""Recovery: how the last session ended, earlier sessions, and how to restart a frozen computer."""
from __future__ import annotations

import threading
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import GLib, Gtk

from lsg.ui import words
from lsg.ui.overview import problem_mark
from lsg.ui.processes import NO_ANSWER, Query, query_history_daemon, this_session_start
from lsg.ui.widgets import Page, RowList, StatusText, action_row, page_scroller, text_label

_SESSIONS = 8
RESTART_KEYS = (
    ("R", "Takes the keyboard back from programs"),
    ("E", "Asks every program to quit"),
    ("I", "Forces the rest to quit"),
    ("S", "Saves what is still in memory to the disks"),
    ("U", "Makes the disks read-only"),
    ("B", "Restarts"),
)


class RecoveryPage(Page):
    def __init__(self, open_session: Callable[[str], None], open_page: Callable[[str], None], query: Query | None = None) -> None:
        self._open_session, self._query = open_session, query or query_history_daemon
        self._boot_id: str | None = None
        self._report: dict[str, Any] | None = None
        self._last: dict[str, Any] | None = None  # the session before this one, as the recorder saw it
        self._unknown = "Checking the last session…"  # what to say while nothing is known about it
        self._asked = 0
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)

        summary = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        self.headline = StatusText("Checking the last session…", css=("title-2",), wrap=True, plain=True)
        self.detail = text_label("", "dim-label")
        self.detail.set_visible(False)
        summary.append(self.headline)
        summary.append(self.detail)
        box.append(summary)

        self.sessions = RowList("Sessions", "Open one to see the programs that ran in it")
        box.append(self.sessions)

        self.keys = RowList("If the Computer Freezes", "Hold Alt + PrtSc (on some laptops Fn + PrtSc) and press these keys in order, slowly. Wait 5 seconds after E.")
        self.keys_off = action_row("", activatable=True)
        self.keys_off.add_prefix(problem_mark("warning"))
        self.keys_off.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
        self.keys_off.connect("activated", lambda *_: open_page("protection"))
        self.keys.show_rows("fixed", lambda: [self.keys_off, *(self._key_row(letter, does) for letter, does in RESTART_KEYS)])
        box.append(self.keys)
        self.root = page_scroller(box, 720)

    @staticmethod
    def _key_row(letter: str, does: str) -> Gtk.Widget:
        row = action_row(does)
        row.add_prefix(Gtk.Label(label=letter, css_classes=["keycap"], valign=Gtk.Align.CENTER, width_chars=2))
        return row

    def shown(self) -> None:
        self.load()

    def update(self, data: dict[str, Any], cfg: dict[str, Any]) -> None:
        boot_id = data.get("boot_id")
        self._boot_id = str(boot_id) if boot_id and boot_id != "unknown" else None
        self._report = data["recovery"] if isinstance(data.get("recovery"), dict) else None
        self._show_last_session()
        problem = words.sysrq_problem((data.get("audit") or {}).get("sysrq") or {})
        self.keys_off.set_visible(bool(problem))
        self.keys_off.set_title(problem or "")

    def _show_last_session(self) -> None:
        """Say how the last session ended, from the service's own report or from the recorder, and nothing neither of them knows."""
        report, facts = self._report or {}, []
        seen = report.get("previous_last_seen") if words.parse_time(report.get("previous_last_seen")) else None
        if words.session_ended_badly(self._report, self._boot_id):
            self.headline.set_state("The last session ended without a clean shutdown", "warning")
            running = sorted(name for name, state in (report.get("previous_services") or {}).items() if state == "active")
            facts = [
                f"LSG last saw it running {words.at_moment(seen)}." if seen else "",
                f"These services were running: {words.listing(running, 9)}." if running else "",
            ]
        elif self._last is not None and not self._last.get("clean_shutdown"):
            self.headline.set_state("The last session ended without a clean shutdown", "warning")
        elif self._last is not None:
            self.headline.set_state("The last session ended cleanly")
            facts = [f"The last unexpected shutdown was {words.at_moment(seen)}." if seen else ""]
        else:
            self.headline.set_state(self._unknown)
        detail = " ".join(fact for fact in facts if fact)
        self.detail.set_text(detail)
        self.detail.set_visible(bool(detail))

    # -- sessions

    def load(self) -> None:
        self._asked += 1
        asked = self._asked
        if not self.sessions.rows:
            self.sessions.show_rows("loading", lambda: [action_row("Reading earlier sessions…", css_classes=["dim-label"])])

        def work() -> None:
            GLib.idle_add(self._answered, asked, self._query("boot_sessions", {"limit": _SESSIONS}))

        threading.Thread(target=work, daemon=True).start()

    def _answered(self, asked: int, reply: dict[str, Any] | None) -> bool:
        if asked == self._asked:
            self.show_sessions(reply)
        return False

    def show_sessions(self, reply: dict[str, Any] | None) -> None:
        found = (reply or {}).get("boot_sessions") or []
        self._last = next((s for s in found if s.get("boot_id") != self._boot_id), None)
        self._unknown = "No earlier session has been recorded" if reply and reply.get("ok") else "The last session could not be checked"
        self._show_last_session()
        if not reply or not reply.get("ok"):
            why = words.sentence(str((reply or {}).get("error") or "")) or NO_ANSWER

            def failed() -> list[Gtk.Widget]:
                row = action_row("Could not read earlier sessions", why)
                again = Gtk.Button(label="Try Again", valign=Gtk.Align.CENTER)
                again.connect("clicked", lambda *_: self.load())
                row.add_suffix(again)
                return [row]

            self.sessions.show_rows(("failed", why), failed)
            return

        def build() -> list[Gtk.Widget]:
            return [self._session_row(s) for s in found] or [action_row("No sessions have been recorded yet", css_classes=["dim-label"])]

        self.sessions.show_rows(tuple((s.get("boot_id"), s.get("ended_at"), s.get("process_count")) for s in found), build)

    def _session_row(self, session: dict[str, Any]) -> Gtk.Widget:
        current = session.get("boot_id") == self._boot_id
        start, end = session.get("started_at"), session.get("ended_at")
        lasted = words.duration(words.seconds_between(start, end))
        when = f"Since {words.moment(this_session_start())}" if current else "" if lasted == words.MISSING else lasted
        recorded = f"{words.count(int(session.get('process_count') or 0), 'program')} recorded"
        row = action_row(
            "This session" if current else words.stretch(start, end), ", ".join(part for part in (when, recorded) if part), activatable=True)
        row.set_tooltip_text(f"Boot ID {session.get('boot_id')}, kernel {session.get('kernel') or 'unknown'}")
        if not current and not session.get("clean_shutdown"):
            ending = StatusText(wrap=True, end=True)
            ending.set_state("No clean shutdown", "warning")
            row.add_suffix(ending)
        row.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
        row.connect("activated", lambda *_: self._open_session(str(session["boot_id"])))
        return row
