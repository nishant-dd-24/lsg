"""Central colour palette for the LSG GTK dashboard."""
from __future__ import annotations

from dataclasses import dataclass, fields


@dataclass(frozen=True)
class Palette:
    """Semantic colour roles encoded as #RRGGBB hex strings."""

    window: str
    surface: str
    card: str
    raised: str
    raised_hover: str
    border: str
    text: str
    text_muted: str
    unavailable: str
    unavailable_bg: str
    unavailable_dot: str
    accent: str
    accent_hover: str
    accent_border: str
    accent_dim: str
    accent_bg: str
    accent_line: str
    focus: str
    selection_bg: str
    bar: str
    series_cpu: str
    series_gpu: str
    series_memory: str
    idle_0: str
    idle_1: str
    idle_2: str
    idle_3: str
    ok: str
    ok_bg: str
    ok_border: str
    warn: str
    warn_bg: str
    warn_border: str
    notice_bg: str
    warn_tile_bg: str
    crit: str
    crit_bg: str
    crit_border: str
    crit_tile_bg: str
    secondary: str
    secondary_bg: str
    secondary_border: str


DARK = Palette(
    window="#0E1015",
    surface="#12141A",
    card="#161820",
    raised="#181A23",
    raised_hover="#202330",
    border="#252834",
    text="#ECEEF2",
    text_muted="#9AA1B2",
    unavailable="#6E7687",
    unavailable_bg="#14161D",
    unavailable_dot="#5E6577",
    accent="#8C2434",
    accent_hover="#9E2B3D",
    accent_border="#A83043",
    accent_dim="#5A1A26",
    accent_bg="#2A131A",
    accent_line="#C8475B",
    focus="#E0657A",
    selection_bg="#1E151B",
    bar="#7C879E",
    series_cpu="#2B78DC",
    series_gpu="#BC85F7",
    series_memory="#0AA88A",
    idle_0="#CFE1FB",
    idle_1="#8DB7F2",
    idle_2="#4F8DE0",
    idle_3="#3C72BE",
    ok="#6EC89B",
    ok_bg="#13251E",
    ok_border="#244738",
    warn="#E0A458",
    warn_bg="#271E12",
    warn_border="#4D3A1F",
    notice_bg="#1A1714",
    warn_tile_bg="#1C1712",
    crit="#F0707E",
    crit_bg="#2A1419",
    crit_border="#57232C",
    crit_tile_bg="#221318",
    secondary="#6EA8E0",
    secondary_bg="#13212E",
    secondary_border="#23425E",
)

HIGH_CONTRAST = Palette(
    window="#040507",
    surface="#090B0F",
    card="#0E1117",
    raised="#131720",
    raised_hover="#1D2330",
    border="#737E94",
    text="#FFFFFF",
    text_muted="#B8C1D1",
    unavailable="#8D96A8",
    unavailable_bg="#0B0D12",
    unavailable_dot="#8D96A8",
    accent="#A31B33",
    accent_hover="#BC223D",
    accent_border="#EB6B81",
    accent_dim="#701424",
    accent_bg="#21090F",
    accent_line="#F2748A",
    focus="#FF94A6",
    selection_bg="#261018",
    bar="#95A2BA",
    series_cpu="#58A6FF",
    series_gpu="#D2A3FF",
    series_memory="#2AD4B3",
    idle_0="#E3EEFF",
    idle_1="#A8CCFF",
    idle_2="#74ACFF",
    idle_3="#4485EB",
    ok="#62EB9F",
    ok_bg="#0A1E15",
    ok_border="#3CB87A",
    warn="#FFC15E",
    warn_bg="#221809",
    warn_border="#C98D32",
    notice_bg="#18130B",
    warn_tile_bg="#1A140B",
    crit="#FF8C99",
    crit_bg="#260B11",
    crit_border="#DB5364",
    crit_tile_bg="#1F0A0F",
    secondary="#85C5FF",
    secondary_bg="#0A1A29",
    secondary_border="#4D8FCC",
)

_ROLE_NAMES = frozenset(f.name for f in fields(Palette))
_active: Palette = DARK


def is_high_contrast_theme(theme_name: str | None) -> bool:
    """Return True if a GTK theme name requests high contrast."""
    return bool(theme_name and theme_name.strip().startswith("HighContrast"))


def choose_palette(
    high_contrast: bool = False,
    theme_name: str | None = None,
) -> Palette:
    """Select the dashboard palette from desktop high-contrast settings."""
    if high_contrast or is_high_contrast_theme(theme_name):
        return HIGH_CONTRAST
    return DARK


def active() -> Palette:
    """Return the active palette."""
    return _active


def set_active(palette: Palette) -> None:
    """Set the active palette used by rgb() and CSS loading."""
    global _active
    _active = palette


def _hex_to_rgb(value: str) -> tuple[float, float, float]:
    hex_str = value.lstrip("#")
    if len(hex_str) != 6:
        raise ValueError(f"Expected #RRGGBB colour, got {value!r}")
    return (
        int(hex_str[0:2], 16) / 255.0,
        int(hex_str[2:4], 16) / 255.0,
        int(hex_str[4:6], 16) / 255.0,
    )


def rgb(role: str) -> tuple[float, float, float]:
    """Return normalized (r, g, b) floats for a role from the active palette."""
    if role not in _ROLE_NAMES:
        raise KeyError(f"Unknown palette role: {role!r}")
    return _hex_to_rgb(getattr(_active, role))


def css(palette: Palette) -> str:
    """Format a palette as GTK @define-color declarations."""
    return "\n".join(
        f"@define-color lsg_{f.name} {getattr(palette, f.name)};"
        for f in fields(palette)
    ) + "\n"
