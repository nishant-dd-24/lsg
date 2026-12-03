"""Crimson Nocturne terminal color palette and attribute helpers."""
from __future__ import annotations

import curses
from dataclasses import dataclass


@dataclass(frozen=True)
class TuiPalette:
    normal: int
    muted: int
    accent: int
    crimson: int
    ok: int
    warn: int
    crit: int
    steel: int
    header: int
    selected: int
    badge_p: int
    badge_e: int
    contended: int
    footer: int


def init_theme() -> TuiPalette:
    """Initialize Crimson Nocturne curses color pairs with graceful fallback."""
    mono = TuiPalette(
        normal=curses.A_NORMAL,
        muted=curses.A_DIM,
        accent=curses.A_BOLD,
        crimson=curses.A_BOLD,
        ok=curses.A_NORMAL,
        warn=curses.A_BOLD,
        crit=curses.A_BOLD | curses.A_REVERSE,
        steel=curses.A_NORMAL,
        header=curses.A_REVERSE | curses.A_BOLD,
        selected=curses.A_REVERSE | curses.A_BOLD,
        badge_p=curses.A_BOLD,
        badge_e=curses.A_NORMAL,
        contended=curses.A_REVERSE | curses.A_BOLD,
        footer=curses.A_REVERSE,
    )

    try:
        if not curses.has_colors():
            return mono
        curses.start_color()
        bg = -1
        try:
            curses.use_default_colors()
        except curses.error:
            bg = curses.COLOR_BLACK

        if getattr(curses, "COLORS", 0) >= 256:
            # 256-color Crimson Nocturne mapping
            curses.init_pair(1, 255, bg)     # crisp white
            curses.init_pair(2, 245, bg)     # muted slate gray (#8B92A3)
            curses.init_pair(3, 167, bg)     # crimson accent
            curses.init_pair(4, 114, bg)     # OK emerald (#6EC89B)
            curses.init_pair(5, 215, bg)     # WARN amber (#E0A458)
            curses.init_pair(6, 203, bg)     # CRIT coral red (#E04F5F)
            curses.init_pair(7, 74, bg)      # Steel / E-core blue (#6EA8E0)
            curses.init_pair(8, 255, 52)     # header / crimson bar
            curses.init_pair(9, 255, 237)    # selected row slate
            curses.init_pair(10, 255, 88)    # contended / badge highlight
            curses.init_pair(11, 252, 235)   # footer bar
        else:
            # 8/16-color terminal fallback
            curses.init_pair(1, curses.COLOR_WHITE, bg)
            curses.init_pair(2, curses.COLOR_WHITE, bg)
            curses.init_pair(3, curses.COLOR_RED, bg)
            curses.init_pair(4, curses.COLOR_GREEN, bg)
            curses.init_pair(5, curses.COLOR_YELLOW, bg)
            curses.init_pair(6, curses.COLOR_RED, bg)
            curses.init_pair(7, curses.COLOR_CYAN, bg)
            curses.init_pair(8, curses.COLOR_WHITE, curses.COLOR_RED)
            curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_WHITE)
            curses.init_pair(10, curses.COLOR_WHITE, curses.COLOR_RED)
            curses.init_pair(11, curses.COLOR_BLACK, curses.COLOR_WHITE)

        return TuiPalette(
            normal=curses.color_pair(1),
            muted=curses.color_pair(2) | curses.A_DIM,
            accent=curses.color_pair(3) | curses.A_BOLD,
            crimson=curses.color_pair(3) | curses.A_BOLD,
            ok=curses.color_pair(4) | curses.A_BOLD,
            warn=curses.color_pair(5) | curses.A_BOLD,
            crit=curses.color_pair(6) | curses.A_BOLD,
            steel=curses.color_pair(7) | curses.A_BOLD,
            header=curses.color_pair(8) | curses.A_BOLD,
            selected=curses.color_pair(9) | curses.A_BOLD,
            badge_p=curses.color_pair(3) | curses.A_BOLD,
            badge_e=curses.color_pair(7) | curses.A_BOLD,
            contended=curses.color_pair(10) | curses.A_BOLD,
            footer=curses.color_pair(11),
        )
    except curses.error:
        return mono


def severity_attr(palette: TuiPalette, status: str) -> int:
    """Map LSG semantic status string to a TuiPalette attribute."""
    up = (status or "UNAVAILABLE").strip().upper()
    if up in ("OK", "INFO", "NORMAL"):
        return palette.ok
    if up in ("WARN", "WARNING", "STALE"):
        return palette.warn
    if up in ("CRIT", "CRITICAL", "ERROR"):
        return palette.crit
    if up == "SUSPENDED":
        return palette.steel
    return palette.muted
