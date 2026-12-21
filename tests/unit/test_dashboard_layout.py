"""Tests for how the dashboard fits its window, reports alerts, and offers workload actions."""
from __future__ import annotations

import os
import re
import subprocess
import sys
from importlib import resources

import pytest

from lsg.common.config import load_config
from lsg.workloads.manager import action_refusals

gi = pytest.importorskip("gi")
try:
    gi.require_version("Gtk", "4.0")
except ValueError:
    pytest.skip("GTK 4 is not installed", allow_module_level=True)

from lsg.ui.layouts import column_count, flow_lines  # noqa: E402
from lsg.ui.pages import overview_alert  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return load_config()


def run_gtk(code: str) -> None:
    preamble = (
        "import gi\n"
        "gi.require_version('Gtk', '4.0')\n"
        "from gi.repository import Gtk\n"
        "if not Gtk.init_check():\n"
        "    print('NO DISPLAY'); raise SystemExit(0)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-W", "error", "-c", preamble + code + "\nprint('RAN')\n"],
        capture_output=True, text=True, timeout=30, env=dict(os.environ),
    )
    assert proc.returncode == 0, proc.stderr
    if "NO DISPLAY" in proc.stdout:
        pytest.skip("no display for GTK")
    assert "RAN" in proc.stdout


@pytest.mark.parametrize(
    ("widths", "available", "expected"),
    [
        ([], 100, []),
        ([40, 40], 90, [[0, 1]]),
        ([40, 40], 89, [[0], [1]]),
        ([200, 30, 30], 100, [[0], [1, 2]]),
    ],
)
def test_flow_lines(widths, available, expected):
    assert flow_lines(widths, available, 10) == expected


@pytest.mark.parametrize(("available", "expected"), [(620, 3), (619, 1), (200, 1), (50, 1)])
def test_column_count_uses_only_allowed_steps(available, expected):
    assert column_count((3, 1), 200, available, 10) == expected


def reading(value):
    return {"value": value, "unit": "", "status": "OK"}


def disk(mountpoint, used, mode="rw", mounted=True):
    return reading({"mountpoint": mountpoint, "used_pct": used, "mode": mode, "mounted": mounted})


@pytest.mark.parametrize(
    ("readings", "expected"),
    [
        ({}, None),
        ({"cpu.temp_c": reading(50.0), "gpu.temp_c": reading(None), "fs.root.state": disk("/", 40.0)}, None),
        ({"cpu.temp_c": reading(120.0)}, ("CPU critical", "CRIT")),
        ({"cpu.temp_c": reading(120.0), "memory.used_pct": reading(99.9)}, ("CPU and RAM critical", "CRIT")),
        ({"fs.home.state": disk("/home", 10.0, mode="ro")}, ("Disk /home critical", "CRIT")),
        ({"fs.shared.state": disk("/mnt/shared", 99.9, mounted=False)}, None),
    ],
)
def test_overview_alert(cfg, readings, expected):
    assert overview_alert(readings, cfg) == expected


def test_overview_alert_names_only_the_worst_level(cfg):
    warm = reading(float(cfg["thresholds"]["cpu"]["warn_temp_c"]))
    assert overview_alert({"cpu.temp_c": warm}, cfg) == ("CPU high", "WARN")
    assert overview_alert({"cpu.temp_c": warm, "memory.used_pct": reading(99.9)}, cfg) == ("RAM critical", "CRIT")


def test_action_refusals_follow_the_config(cfg, tmp_path):
    path = tmp_path / "lsg" / "config.toml"
    path.parent.mkdir(exist_ok=True)
    path.unlink(missing_ok=True)
    assert all("Observe-Only" in why for why in action_refusals().values())

    path.write_text("[protection]\nobserve_only = false\n")
    refusals = action_refusals()
    assert refusals["signal"] is None
    assert refusals["unload"] and not refusals["unload"].startswith("Refused")

    path.write_text("[protection]\nobserve_only = false\n[workloads]\nallow_ollama_unload = true\n")
    assert action_refusals() == {"signal": None, "unload": None}


def test_default_css_has_no_fixed_text_sizes():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    sizes = re.findall(r"font-size:\s*([^;]+);", css)
    assert sizes and all(size.endswith("rem") for size in sizes), sizes


def test_default_css_names_only_monospace_font_family():
    ui_pkg = resources.files("lsg.ui")
    css = ui_pkg.joinpath("default.css").read_text()
    families = re.findall(r"font-family:\s*([^;]+);", css)
    assert families and all(f.strip() == "monospace" for f in families), families
    for entry in ui_pkg.iterdir():
        if entry.name == "tray.py" or not (entry.name.endswith(".py") or entry.name.endswith(".css")):
            continue
        text = entry.read_text()
        assert not re.search(r"JetBrains|Nerd|\bInter\b", text), f"Hard-coded font name in {entry.name}"


def test_system_font_headings_tabular_numbers_and_chart_scaling():
    run_gtk("""
import cairo
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk, GLib
from lsg.common.config import load_config
from lsg.ui.charts import ChartSeries, MultiSeriesChart, SparklineChart
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.layouts import text_px
from lsg.ui.pages import EventsPage, ProtectionPage, RecoveryPage
from lsg.ui.widgets import LegendItem, TelemetryRow, make_col_head, make_section_label

app = LsgDashboardApp()
app._load_css()

sec = make_section_label('Kernel & filesystem protection')
assert sec.get_text() == 'Kernel & filesystem protection'
assert sec.has_css_class('lsg-section')

col = make_col_head('Local time')
assert col.get_text() == 'Local time'
assert col.has_css_class('lsg-col-head')

leg = LegendItem('CPU', 'series_cpu')
assert leg.val_lbl.has_css_class('lsg-num') and not leg.val_lbl.has_css_class('lsg-mono')

num_row = TelemetryRow('Active Bitmask')
long_row = TelemetryRow('Cmdline', long=True)
boot_row = TelemetryRow('Current Boot ID', mono=True)
assert num_row.val_lbl.has_css_class('lsg-num') and not num_row.val_lbl.has_css_class('lsg-mono')
assert long_row.val_lbl.has_css_class('lsg-mono')
assert boot_row.val_lbl.has_css_class('lsg-mono')

pr = ProtectionPage()
assert pr.sr_src.val_lbl.has_css_class('lsg-mono')
rc = RecoveryPage()
assert rc.boot_row.val_lbl.has_css_class('lsg-mono')
ev = EventsPage(lambda: None)
ev.update({'events': []})
assert ev.count_lbl.get_text() == '0 events'

win = Gtk.Window()
win.add_css_class('lsg-window')
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
title_lbl = Gtk.Label(label='Title'); title_lbl.add_css_class('lsg-title')
sec_lbl = make_section_label('Section')
card_lbl = Gtk.Label(label='Card'); card_lbl.add_css_class('lsg-card-title')
body_lbl = Gtk.Label(label='Body')
col_lbl = make_col_head('Column')
sp = SparklineChart(show_labels=True)
ms = MultiSeriesChart()
ms.set_series_list([ChartSeries('CPU', [40.0, 60.0], 'accent')])
for w in (title_lbl, sec_lbl, card_lbl, body_lbl, col_lbl, sp, ms):
    box.append(w)
win.set_child(box)
win.present()

def pump():
    ctx = GLib.MainContext.default()
    for _ in range(6):
        while ctx.pending():
            ctx.iteration(False)

pump()
px = lambda w: w.get_layout().get_pixel_size()[1]
assert px(title_lbl) > px(sec_lbl) > px(card_lbl) >= px(body_lbl) > px(col_lbl), (
    px(title_lbl), px(sec_lbl), px(card_lbl), px(body_lbl), px(col_lbl)
)
base_px = text_px(ms)

Gtk.Settings.get_default().set_property('gtk-xft-dpi', 196608)
pump()
assert px(sec_lbl) > px(body_lbl), (px(sec_lbl), px(body_lbl))
assert text_px(ms) > base_px * 1.5, (base_px, text_px(ms))

surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 140)
cr = cairo.Context(surf)
sp._on_draw(sp, cr, 320, 140)
ms._on_draw(ms, cr, 320, 140)
win.destroy()
""")


def test_workload_buttons_follow_refusals_and_kill_asks_first():
    run_gtk("""
from lsg.ui.pages import WorkloadsPage

asked, sent, results = [], [], []
page = WorkloadsPage(
    lambda action, _msg: results.append(action()),
    lambda m: (True, m),
    lambda pid, force: (sent.append((pid, force)), (True, 'sent'))[1],
    confirm_kill=lambda pid, name, proceed: asked.append((pid, name, proceed)),
)

def show(refusals, name='ollama'):
    page.update({
        'readings': {'gpu.processes': {'value': [{'pid': 4121, 'name': name, 'type': 'C', 'mib': 100}]}},
        'workloads': {'ollama_models': [{'name': 'm', 'vram_mib': 100}]},
        'action_refusals': refusals,
    }, lambda *_: {'tag': 'LLM', 'protected': False})

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def buttons():
    return {w.get_label(): w for w in walk(page.root) if isinstance(w, Gtk.Button)}

show({'signal': 'Observe-Only Mode is on', 'unload': 'Observe-Only Mode is on'})
assert page.notice.get_visible() and 'Observe-Only' in page.notice_why.get_text()
for b in buttons().values():
    assert not b.get_sensitive() and 'Observe-Only' in b.get_tooltip_text()
    assert b.get_opacity() < 1 and not b.has_css_class('lsg-btn-danger')

show({'signal': None, 'unload': 'not allowed'})
assert page.notice_title.get_text() == 'Unload is turned off'
assert {k: b.get_sensitive() for k, b in buttons().items()} == {'Stop': True, 'Kill': True, 'Unload': False}

show({'signal': None, 'unload': None})
assert not page.notice.get_visible()
assert all(b.get_sensitive() for b in buttons().values())
tag = next(w for w in walk(page.root) if isinstance(w, Gtk.Label) and w.get_text() == 'LLM')
assert [c for c in tag.get_css_classes() if c.startswith('lsg-')] == ['lsg-muted']

buttons()['Kill'].emit('clicked')
assert asked[0][:2] == (4121, 'ollama') and sent == []
asked[0][2]()
assert sent == [(4121, True)]

# The PID now belongs to something else, so the old confirmation must not kill it
buttons()['Kill'].emit('clicked')
show({'signal': None, 'unload': None}, name='postgres')
asked[1][2]()
assert sent == [(4121, True)] and results[-1][0] is False
""")


def test_long_text_does_not_widen_pages():
    run_gtk("""
from lsg.ui.pages import EventsPage, OverviewPage, WorkloadsPage
from lsg.ui.widgets import TelemetryRow
from lsg.common.config import load_config

LONG = '/opt/models/' + 'x' * 440
def width(w):
    return w.measure(Gtk.Orientation.HORIZONTAL, -1)[0]

events = EventsPage(lambda *_: None)
events.update({'events': [{'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'CRITICAL', 'category': LONG, 'message': LONG, 'data': {}}]})
work = WorkloadsPage(lambda *_: None, lambda *_: (True, ''), lambda *_: (True, ''))
work.update({
    'readings': {'gpu.processes': {'value': [{'pid': 1, 'name': LONG, 'type': 'C', 'mib': 1}]}},
    'workloads': {'ollama_models': [{'name': LONG, 'vram_mib': 1}],
                  'docker': {'available': True, 'containers': [{'id': '1', 'name': LONG, 'image': LONG, 'status': 'Up'}]},
                  'vms': {'available': True, 'vms': [LONG]}},
}, lambda *_: {'tag': 'Compute', 'protected': False})
row = TelemetryRow('Cmdline', long=True)
row.update(LONG, "OK")
found = {'events': width(events.root), 'work': width(work.root), 'overview': width(OverviewPage(load_config()).root), 'row': width(row)}
assert max(found.values()) <= 420, found
""")


def test_overview_ram_legend_matches_its_line():
    run_gtk("""
from lsg.ui.pages import OverviewPage
from lsg.ui.widgets import LegendItem
from lsg.common.config import load_config

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

page = OverviewPage(load_config())
ram = next(w for w in walk(page.root) if isinstance(w, Gtk.Label) and w.get_text() == 'RAM (%)')
leg = ram.get_parent()
assert isinstance(leg, LegendItem)
assert leg.role == 'series_memory' and not leg.dashed and not leg.square
assert not leg.has_css_class('lsg-pill')
assert isinstance(leg.swatch, Gtk.DrawingArea)
""")


def test_palette_api_and_no_gtk_dependency():
    from dataclasses import FrozenInstanceError, fields, replace

    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "error",
            "-c",
            "import sys; import lsg.ui.palette as p; "
            "assert not any(m == 'gi' or m.startswith('gi.') for m in sys.modules)",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr

    from lsg.ui import palette

    assert palette.active() is palette.DARK
    for pal in (palette.DARK, palette.HIGH_CONTRAST):
        for field in fields(pal):
            val = getattr(pal, field.name)
            assert re.fullmatch(r"#[0-9A-Fa-f]{6}", val), (pal, field.name, val)

    with pytest.raises(FrozenInstanceError):
        palette.DARK.accent = "#000000"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        palette.HIGH_CONTRAST.accent = "#000000"  # type: ignore[misc]

    with pytest.raises(KeyError):
        palette.rgb("nonexistent_role")

    for pal in (palette.DARK, palette.HIGH_CONTRAST):
        css_text = palette.css(pal)
        for field in fields(pal):
            assert f"@define-color lsg_{field.name} {getattr(pal, field.name)};" in css_text

    assert palette.is_high_contrast_theme("HighContrast") is True
    assert palette.is_high_contrast_theme("HighContrastInverse") is True
    assert palette.is_high_contrast_theme("Adwaita") is False
    assert palette.is_high_contrast_theme(None) is False

    assert palette.choose_palette() is palette.DARK
    assert palette.choose_palette(high_contrast=False, theme_name="Adwaita") is palette.DARK
    assert palette.choose_palette(high_contrast=False, theme_name="Adwaita:light") is palette.DARK
    assert palette.choose_palette(high_contrast=True, theme_name="Adwaita") is palette.HIGH_CONTRAST
    assert palette.choose_palette(high_contrast=False, theme_name="HighContrast") is palette.HIGH_CONTRAST
    assert palette.choose_palette(high_contrast=False, theme_name="HighContrastInverse") is palette.HIGH_CONTRAST
    assert palette.choose_palette(high_contrast=True, theme_name=None) is palette.HIGH_CONTRAST

    alt = replace(palette.DARK, accent="#102030")
    try:
        palette.set_active(alt)
        assert palette.active() is alt
        assert palette.rgb("accent") == (0x10 / 255.0, 0x20 / 255.0, 0x30 / 255.0)
    finally:
        palette.set_active(palette.DARK)
    assert palette.active() is palette.DARK


def test_ui_files_have_no_raw_colours_and_css_references_defined_roles():
    from lsg.ui import palette

    ui_pkg = resources.files("lsg.ui")
    css = ui_pkg.joinpath("default.css").read_text()
    assert "#" not in css

    used_roles = set(re.findall(r"@(lsg_[A-Za-z0-9_]+)", css))
    defined_roles = set(re.findall(r"@define-color\s+(lsg_[A-Za-z0-9_]+)\s+#[0-9A-Fa-f]{6};", palette.css(palette.DARK)))
    assert used_roles
    assert used_roles <= defined_roles, f"Undefined palette roles in CSS: {used_roles - defined_roles}"

    for entry in ui_pkg.iterdir():
        name = entry.name
        if not name.endswith(".py") or name in ("palette.py", "tray.py"):
            continue
        src = entry.read_text()
        assert not re.search(r"#[0-9A-Fa-f]{3,8}", src), f"Hex colour in {name}"
        assert not re.search(r"0x[0-9A-Fa-f]+\s*/\s*255", src), f"0x/255 colour in {name}"
        assert not re.search(r"\bRGB_[A-Z_]+\b", src), f"RGB_* constant in {name}"


def test_css_loads_with_palette_and_allows_user_overrides(tmp_path):
    user_css = tmp_path / "lsg" / "lsg.css"
    user_css.parent.mkdir()
    user_css.write_text(
        "@define-color lsg_accent #112233;\n"
        "label.test-pal-text { color: @lsg_text; }\n"
        "label.test-pal-accent { color: @lsg_accent; }\n"
    )
    run_gtk(f"""
import os
os.environ['XDG_CONFIG_HOME'] = {repr(str(tmp_path))}
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk, GLib
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.palette import DARK, css

display = Gdk.Display.get_default()
assert display is not None

pal_provider = Gtk.CssProvider()
css_provider = Gtk.CssProvider()
errs = []
pal_provider.connect('parsing-error', lambda _p, _s, e: errs.append(e.message))
css_provider.connect('parsing-error', lambda _p, _s, e: errs.append(e.message))
pal_text = css(DARK)
if hasattr(pal_provider, 'load_from_string'):
    pal_provider.load_from_string(pal_text)
else:
    pal_provider.load_from_data(pal_text.encode('utf-8'))
css_provider.load_from_path('src/lsg/ui/default.css')
Gtk.StyleContext.add_provider_for_display(display, pal_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
Gtk.StyleContext.add_provider_for_display(display, css_provider, Gtk.STYLE_PROVIDER_PRIORITY_USER)
assert not errs, errs
Gtk.StyleContext.remove_provider_for_display(display, css_provider)
Gtk.StyleContext.remove_provider_for_display(display, pal_provider)

app = LsgDashboardApp()
app._load_css()
assert app._palette_provider is not None

win = Gtk.Window()
box = Gtk.Box()
lbl_text = Gtk.Label(label='t'); lbl_text.add_css_class('test-pal-text')
lbl_accent = Gtk.Label(label='a'); lbl_accent.add_css_class('test-pal-accent')
box.append(lbl_text); box.append(lbl_accent)
win.set_child(box)
win.present()
ctx = GLib.MainContext.default()
for _ in range(5):
    while ctx.pending():
        ctx.iteration(False)
c_text = lbl_text.get_color()
c_accent = lbl_accent.get_color()
assert (round(c_text.red * 255), round(c_text.green * 255), round(c_text.blue * 255)) == (0xEC, 0xEE, 0xF2)
assert (round(c_accent.red * 255), round(c_accent.green * 255), round(c_accent.blue * 255)) == (0x11, 0x22, 0x33)
win.destroy()
""")


def test_charts_and_cstate_bar_read_active_palette_at_draw_time():
    run_gtk("""
from dataclasses import replace
import cairo
from lsg.ui.charts import ChartSeries, MultiSeriesChart, SparklineChart
from lsg.ui.pages import _CStateResidencyBar
from lsg.ui.palette import DARK, set_active

def draw_pixel(draw_fn, w, h, x, y):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(surf)
    draw_fn(cr, w, h)
    surf.flush()
    data = bytes(surf.get_data())
    off = (y * surf.get_stride()) + (x * 4)
    b, g, r, _a = data[off:off + 4]
    return (r, g, b)

sp = SparklineChart()
ms = MultiSeriesChart()
ms.set_series_list([ChartSeries('CPU', [50.0, 50.0], 'series_cpu')])
cs = _CStateResidencyBar()
cs.set_buckets({'C0 Active': 100.0, 'C1': 0.0, 'C6': 0.0, 'C8/C10': 0.0})

alt = replace(DARK, surface='#204060', series_cpu='#A03050', idle_0='#105090')
try:
    set_active(DARK)
    sp_dark = draw_pixel(lambda cr, w, h: sp._on_draw(sp, cr, w, h), 80, 40, 12, 4)
    cs_dark = draw_pixel(lambda cr, w, h: cs._on_draw(cs, cr, w, h), 80, 16, 40, 8)
    ms_bg_dark = draw_pixel(lambda cr, w, h: ms._on_draw(ms, cr, w, h), 120, 60, 16, 4)
    ms_line_dark = draw_pixel(lambda cr, w, h: ms._on_draw(ms, cr, w, h), 120, 60, 70, 30)

    set_active(alt)
    sp_alt = draw_pixel(lambda cr, w, h: sp._on_draw(sp, cr, w, h), 80, 40, 12, 4)
    cs_alt = draw_pixel(lambda cr, w, h: cs._on_draw(cs, cr, w, h), 80, 16, 40, 8)
    ms_bg_alt = draw_pixel(lambda cr, w, h: ms._on_draw(ms, cr, w, h), 120, 60, 16, 4)
    ms_line_alt = draw_pixel(lambda cr, w, h: ms._on_draw(ms, cr, w, h), 120, 60, 70, 30)
finally:
    set_active(DARK)

assert sp_dark == (0x12, 0x14, 0x1A) and sp_alt == (0x20, 0x40, 0x60), (sp_dark, sp_alt)
assert cs_dark == (0xCF, 0xE1, 0xFB) and cs_alt == (0x10, 0x50, 0x90), (cs_dark, cs_alt)
assert ms_bg_dark == (0x12, 0x14, 0x1A) and ms_bg_alt == (0x20, 0x40, 0x60), (ms_bg_dark, ms_bg_alt)
assert ms_line_dark == (0x2B, 0x78, 0xDC) and ms_line_alt == (0xA0, 0x30, 0x50), (ms_line_dark, ms_line_alt)
""")


def _wcag_luminance(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    channels = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _wcag_contrast(fg: str, bg: str) -> float:
    l1, l2 = _wcag_luminance(fg), _wcag_luminance(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def test_palette_wcag_contrast():
    from lsg.ui.palette import DARK, HIGH_CONTRAST

    for bg in ("window", "surface", "raised"):
        for fg in ("text", "text_muted", "ok", "warn", "crit", "focus"):
            ratio = _wcag_contrast(getattr(DARK, fg), getattr(DARK, bg))
            assert ratio >= 4.5, f"DARK {fg} on {bg}: {ratio:.2f} < 4.5"

    for fg, bg in (("ok", "ok_bg"), ("warn", "warn_bg"), ("crit", "crit_bg"), ("text", "accent")):
        ratio = _wcag_contrast(getattr(DARK, fg), getattr(DARK, bg))
        assert ratio >= 4.5, f"DARK {fg} on {bg}: {ratio:.2f} < 4.5"

    for fg in ("series_cpu", "series_gpu", "series_memory", "bar", "accent_line", "focus", "idle_0", "idle_1", "idle_2", "idle_3"):
        ratio = _wcag_contrast(getattr(DARK, fg), DARK.surface)
        assert ratio >= 3.0, f"DARK {fg} on surface: {ratio:.2f} < 3.0"

    for role in ("window", "surface", "card", "raised"):
        assert _wcag_luminance(getattr(HIGH_CONTRAST, role)) <= 0.02, role
    assert _wcag_luminance(HIGH_CONTRAST.text) >= 0.90

    for bg in ("window", "surface", "card", "raised"):
        for fg in ("text", "text_muted", "ok", "warn", "crit", "focus", "secondary"):
            ratio = _wcag_contrast(getattr(HIGH_CONTRAST, fg), getattr(HIGH_CONTRAST, bg))
            assert ratio >= 7.0, f"HIGH_CONTRAST {fg} on {bg}: {ratio:.2f} < 7.0"

    for fg, bg in (
        ("ok", "ok_bg"),
        ("warn", "warn_bg"),
        ("warn", "notice_bg"),
        ("crit", "crit_bg"),
        ("text", "accent"),
        ("text_muted", "notice_bg"),
        ("text_muted", "crit_bg"),
    ):
        ratio = _wcag_contrast(getattr(HIGH_CONTRAST, fg), getattr(HIGH_CONTRAST, bg))
        assert ratio >= 7.0, f"HIGH_CONTRAST {fg} on {bg}: {ratio:.2f} < 7.0"

    for fg, bg in (
        ("border", "window"),
        ("border", "surface"),
        ("border", "card"),
        ("border", "raised"),
        ("border", "raised_hover"),
        ("accent_border", "surface"),
        ("accent_border", "raised"),
        ("accent_border", "window"),
        ("accent_line", "surface"),
        ("accent_line", "raised"),
        ("accent_line", "window"),
        ("ok_border", "ok_bg"),
        ("ok_border", "surface"),
        ("warn_border", "warn_bg"),
        ("warn_border", "notice_bg"),
        ("warn_border", "surface"),
        ("crit_border", "crit_bg"),
        ("crit_border", "surface"),
        ("secondary_border", "secondary_bg"),
        ("secondary_border", "surface"),
    ):
        ratio = _wcag_contrast(getattr(HIGH_CONTRAST, fg), getattr(HIGH_CONTRAST, bg))
        assert ratio >= 3.0, f"HIGH_CONTRAST {fg} on {bg}: {ratio:.2f} < 3.0"

    for fg in ("series_cpu", "series_gpu", "series_memory", "bar", "accent_line", "focus", "idle_0", "idle_1", "idle_2", "idle_3"):
        ratio = _wcag_contrast(getattr(HIGH_CONTRAST, fg), HIGH_CONTRAST.surface)
        assert ratio >= 4.5, f"HIGH_CONTRAST {fg} on surface: {ratio:.2f} < 4.5"


def test_charts_and_legends_use_subject_roles_not_status_roles():
    run_gtk("""
import cairo
from lsg.common.config import load_config
from lsg.ui.charts import ChartSeries, MultiSeriesChart, SparklineChart
from lsg.ui.inspector import InspectorPage
from lsg.ui.pages import HardwarePage, OverviewPage, _CStateResidencyBar
from lsg.ui.palette import rgb
from lsg.ui.widgets import LegendItem

STATUS_ROLES = {'ok', 'warn', 'crit', 'ok_bg', 'warn_bg', 'crit_bg', 'unavailable', 'suspended'}

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

cfg = load_config()
pts = [{'ts': f't{i}', 'value': 40.0 + i, 'status': 'OK'} for i in range(5)]
data = {
    'daemon_up': True, 'paused': False, 'procmon_connected': True, 'boot_id': 'b1',
    'readings': {
        'cpu.temp_c': {'value': 60.0, 'status': 'OK', 'unit': '°C'},
        'cpu.util_pct': {'value': 25.0, 'status': 'OK', 'unit': '%'},
        'gpu.temp_c': {'value': 52.0, 'status': 'OK', 'unit': '°C'},
        'gpu.util_pct': {'value': 15.0, 'status': 'OK', 'unit': '%'},
        'gpu.vram_pct': {'value': 50.0, 'status': 'OK', 'unit': '%'},
        'memory.used_pct': {'value': 48.0, 'status': 'OK', 'unit': '%'},
        'swap.used_pct': {'value': 4.0, 'status': 'OK', 'unit': '%'},
    },
    'series': {k: pts for k in ('cpu.temp_c', 'cpu.util_pct', 'gpu.temp_c', 'gpu.util_pct', 'gpu.vram_pct', 'memory.used_pct', 'swap.used_pct')},
    'deep': {
        'cores': [{'core_id': 0, 'kind': 'P', 'label': 'Core 0', 'temp_c': 60.0}],
        'cpus': [{'cpu_id': 0, 'kind': 'P', 'freq_mhz': 3000.0, 'util_pct': 20.0, 'cstate_pct': {'C0': 20.0, 'C6': 80.0}}],
    },
    'events': [], 'gpu_wake_events': [], 'recovery': None,
    'audit': {'sysrq': {'value': 244}, 'writeback': {}, 'ntfs_shared': {}},
}

ov = OverviewPage(cfg); ov.update(data, cfg)
hw = HardwarePage(cfg); hw.update(data, cfg)
ins = InspectorPage(query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []})
ins.render_process_timeline({
    'ok': True, 'boot_id': 'b1', 'pid': 10,
    'instance': {'boot_id': 'b1', 'pid': 10, 'start_ticks': 1, 'comm': 'app', 'started_at': '2026-12-20T09:00:00+00:00', 'exit_code': 0},
    'samples': [
        {'ts': '2026-12-20T09:00:00+00:00', 'cpu_pct': 10.0, 'rss_kib': 10240},
        {'ts': '2026-12-20T09:01:00+00:00', 'cpu_pct': 20.0, 'rss_kib': 20480},
    ],
    'children': [], 'overlapping_events': [],
})

for page in (ov, hw, ins):
    for w in walk(page.root):
        if isinstance(w, MultiSeriesChart):
            for s in w._target_series:
                assert s.color not in STATUS_ROLES, (s.label, s.color)
        elif isinstance(w, SparklineChart):
            assert w.base_color not in STATUS_ROLES, w.base_color
        elif isinstance(w, LegendItem):
            assert w.role not in STATUS_ROLES and not w.role.startswith('lsg-dot-'), w.role
            assert not w.has_css_class('lsg-pill')

assert (ov.cpu_chart.base_color, ov.gpu_chart.base_color, ov.mem_chart.base_color) == ('series_cpu', 'series_gpu', 'series_memory')
assert [(s.color, s.dashed) for s in ov.history_chart._target_series] == [
    ('series_cpu', False), ('series_cpu', True), ('series_gpu', False), ('series_memory', False)
]
assert [(s.color, s.dashed) for s in hw.chart_cpu._target_series] == [('series_cpu', False), ('series_cpu', True)]
assert [(s.color, s.dashed) for s in hw.chart_gpu._target_series] == [('series_gpu', False), ('series_gpu', True), ('series_memory', False)]
assert [(s.color, s.dashed) for s in hw.chart_mem._target_series] == [('series_memory', False), ('series_memory', True)]
assert [(s.color, s.dashed) for s in ins.tl_chart._target_series] == [('series_cpu', False)]
assert [(s.color, s.dashed) for s in ins.tl_mem_chart._target_series] == [('series_memory', False)]
assert [role for _, role in _CStateResidencyBar._SEGMENTS] == ['idle_0', 'idle_1', 'idle_2', 'idle_3']
assert [(l.role, l.square) for l in (hw.leg_c0, hw.leg_c1, hw.leg_c6, hw.leg_c8)] == [
    ('idle_0', True), ('idle_1', True), ('idle_2', True), ('idle_3', True)
]

# Sparkline returns subject colour below limits and turns warn/crit past limits
sp = SparklineChart(warn_threshold=70.0, crit_threshold=90.0, base_color='series_gpu')
sp.set_series([40.0, 50.0]); assert sp._active_color() == rgb('series_gpu')
sp.set_series([40.0, 75.0]); assert sp._active_color() == rgb('warn')
sp.set_series([40.0, 95.0]); assert sp._active_color() == rgb('crit')

# Dashed flag survives MultiSeriesChart copies and draws gaps in line and legend swatch
ms = MultiSeriesChart()
ms.set_series_list([ChartSeries('CPU Util', [50.0, 50.0, 50.0], 'series_cpu', dashed=True)])
ms.cancel_animation(snap=True)
assert ms._series[0].dashed is True

surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 160, 60)
ms._on_draw(ms, cairo.Context(surf), 160, 60)
surf.flush()
data_bytes = bytes(surf.get_data())
stride = surf.get_stride()
target_rgb = tuple(round(c * 255) for c in rgb('series_cpu'))
row_matches = [
    sum(1 for y in range(25, 35) if (data_bytes[y * stride + x * 4 + 2], data_bytes[y * stride + x * 4 + 1], data_bytes[y * stride + x * 4]) == target_rgb) > 0
    for x in range(55, 135)
]
assert any(row_matches) and not all(row_matches), 'Expected dashed gaps in MultiSeriesChart line'

sw_surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 18, 12)
hw.leg_cpu_u._on_draw_swatch(hw.leg_cpu_u.swatch, cairo.Context(sw_surf), 18, 12)
sw_surf.flush()
sw_bytes = bytes(sw_surf.get_data())
sw_stride = sw_surf.get_stride()
sw_cols = [(sw_bytes[6 * sw_stride + x * 4 + 2], sw_bytes[6 * sw_stride + x * 4 + 1], sw_bytes[6 * sw_stride + x * 4]) == target_rgb for x in range(1, 17)]
assert any(sw_cols) and not all(sw_cols), sw_cols
""")


def test_bars_focus_visible_and_css_contrast_rules():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    assert ".lsg-dot-crimson" not in css
    assert ".lsg-dot-steel" not in css
    assert ".lsg-bar-ok" not in css
    assert not re.search(r"@lsg_unavailable\b", css)
    assert not re.search(r"@lsg_unavailable_dot\b", css)
    assert "*:focus-visible" in css
    assert "@lsg_focus" in css

    run_gtk("""
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.widgets import make_progress_bar, update_progress_bar

app = LsgDashboardApp()
app._load_css()

for initial in ('OK', 'crimson', 'UNAVAILABLE'):
    bar = make_progress_bar(initial)
    assert not any(bar.has_css_class(c) for c in ('lsg-bar-ok', 'lsg-bar-warn', 'lsg-bar-crit'))
    update_progress_bar(bar, 0.5, 'OK')
    assert not any(bar.has_css_class(c) for c in ('lsg-bar-ok', 'lsg-bar-warn', 'lsg-bar-crit'))
    update_progress_bar(bar, 0.8, 'WARN')
    assert bar.has_css_class('lsg-bar-warn') and not bar.has_css_class('lsg-bar-ok')
    update_progress_bar(bar, 0.95, 'CRIT')
    assert bar.has_css_class('lsg-bar-crit') and not bar.has_css_class('lsg-bar-warn')

win = Gtk.Window()
win.add_css_class('lsg-window')
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
lb = Gtk.LinkButton(uri='https://example.com', label='Docs')
sw = Gtk.Switch(); sw.add_css_class('lsg-switch'); sw.set_active(True)
btn = Gtk.Button(label='Action'); btn.add_css_class('lsg-btn')
box.append(lb); box.append(sw); box.append(btn)
win.set_child(box)
win.present()
from gi.repository import GLib
ctx = GLib.MainContext.default()
for _ in range(5):
    while ctx.pending():
        ctx.iteration(False)
lc = lb.get_color()
assert (round(lc.red * 255), round(lc.green * 255), round(lc.blue * 255)) == (0xE0, 0x65, 0x7A)
win.destroy()
""")


def test_status_tags_visibility_severity_and_counts():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    for removed in (
        ".lsg-pill-ok",
        ".lsg-pill-suspended",
        ".lsg-pill-unavailable",
        ".lsg-pill-crimson",
        ".lsg-exit-ok",
        ".lsg-exit-warn",
        ".lsg-exit-crit",
    ):
        assert removed not in css
    pill_block = re.search(r"\.lsg-pill\s*\{([^}]*)\}", css)
    assert pill_block and "999px" not in pill_block.group(1)

    run_gtk("""
from lsg.ui.inspector import InspectorPage
from lsg.ui.pages import EventsPage
from lsg.ui.widgets import (
    make_count_label,
    make_severity_tag,
    make_status_pill,
    update_status_pill,
)

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

for st in ('OK', 'info', 'normal', 'SUSPENDED', 'UNAVAILABLE', 'crimson', ''):
    pill = make_status_pill('Ready', st)
    assert pill.get_text() == 'Ready'
    assert pill.get_visible() is False
    assert not any(pill.has_css_class(c) for c in ('lsg-pill-ok', 'lsg-pill-warn', 'lsg-pill-crit', 'lsg-pill-suspended', 'lsg-pill-unavailable', 'lsg-pill-crimson'))

for st, cls in (('WARN', 'lsg-pill-warn'), ('warning', 'lsg-pill-warn'), ('stale', 'lsg-pill-warn'), ('CRIT', 'lsg-pill-crit'), ('critical', 'lsg-pill-crit'), ('error', 'lsg-pill-crit')):
    pill = make_status_pill('High', st)
    assert pill.get_text() == 'High'
    assert pill.get_visible() is True
    assert pill.has_css_class(cls)

p = make_status_pill('OK', 'OK')
assert p.get_visible() is False and p.get_text() == 'OK'
update_status_pill(p, 'High', 'WARN')
assert p.get_visible() is True and p.get_text() == 'High' and p.has_css_class('lsg-pill-warn')
update_status_pill(p, 'Normal', 'OK')
assert p.get_visible() is False and p.get_text() == 'Normal' and not p.has_css_class('lsg-pill-warn')

info_tag = make_severity_tag('INFO')
assert info_tag.get_text() == 'Info'
assert info_tag.has_css_class('lsg-muted') and not info_tag.has_css_class('lsg-pill')
assert info_tag.get_visible() is True

warn_tag = make_severity_tag('WARN')
assert warn_tag.get_text() == 'Warning'
assert warn_tag.has_css_class('lsg-pill') and warn_tag.has_css_class('lsg-pill-warn')
assert warn_tag.get_visible() is True

crit_tag = make_severity_tag('CRITICAL')
assert crit_tag.get_text() == 'Critical'
assert crit_tag.has_css_class('lsg-pill') and crit_tag.has_css_class('lsg-pill-crit')
assert crit_tag.get_visible() is True

cnt = make_count_label('10 cores')
assert cnt.get_text() == '10 cores'
assert cnt.has_css_class('lsg-muted')
assert cnt.get_valign() == Gtk.Align.CENTER
assert not any(c.startswith('lsg-status-') or c.startswith('lsg-pill') for c in cnt.get_css_classes())

ev_page = EventsPage(lambda: None)
ev_page.update({'events': [
    {'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'INFO', 'category': 'daemon', 'message': 'started'},
    {'id': 2, 'ts': '2026-12-20T09:01:00+00:00', 'severity': 'WARN', 'category': 'memory', 'message': 'high'},
    {'id': 3, 'ts': '2026-12-20T09:02:00+00:00', 'severity': 'CRITICAL', 'category': 'thermal', 'message': 'hot'},
]})
ev_labels = [w for w in walk(ev_page.rows_box) if isinstance(w, Gtk.Label)]
info_lbl = next(w for w in ev_labels if w.get_text() == 'Info')
assert info_lbl.has_css_class('lsg-muted') and not info_lbl.has_css_class('lsg-pill')
warn_lbl = next(w for w in ev_labels if w.get_text() == 'Warning')
assert warn_lbl.has_css_class('lsg-pill-warn')
crit_lbl = next(w for w in ev_labels if w.get_text() == 'Critical')
assert crit_lbl.has_css_class('lsg-pill-crit')

ins = InspectorPage(query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []})
ins.render_process_timeline({
    'ok': True, 'boot_id': 'b1', 'pid': 10,
    'instance': {'boot_id': 'b1', 'pid': 10, 'start_ticks': 1, 'comm': 'app', 'started_at': '2026-12-20T09:00:00+00:00', 'exit_code': 0},
    'samples': [], 'children': [],
    'overlapping_events': [
        {'id': 1, 'ts': '2026-12-20T09:00:05+00:00', 'severity': 'INFO', 'category': 'daemon', 'message': 'ok'},
        {'id': 2, 'ts': '2026-12-20T09:00:10+00:00', 'severity': 'CRITICAL', 'category': 'thermal', 'message': 'hot'},
    ],
})
tl_labels = [w for w in walk(ins.tl_events_box) if isinstance(w, Gtk.Label)]
tl_info = next(w for w in tl_labels if w.get_text() == 'Info')
assert tl_info.has_css_class('lsg-muted') and not tl_info.has_css_class('lsg-pill')
tl_crit = next(w for w in tl_labels if w.get_text() == 'Critical')
assert tl_crit.has_css_class('lsg-pill-crit')
""")


def test_readings_telemetry_dots_and_unknown_values():
    run_gtk("""
gi.require_version('Graphene', '1.0')
from gi.repository import GLib, Graphene
from lsg.common.config import load_config
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage
from lsg.ui.pages import HardwarePage, OverviewPage, ProtectionPage, WorkloadsPage
from lsg.ui.widgets import TelemetryRow, format_reading, normalize_telemetry_value, set_reading

app = LsgDashboardApp()
app._load_css()

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

lbl = Gtk.Label()
lbl.add_css_class('lsg-num')
set_reading(lbl, '60.0°C', 'OK')
assert lbl.get_text() == '60.0°C'
assert not any(lbl.has_css_class(c) for c in ('lsg-status-ok', 'lsg-status-warn', 'lsg-status-crit', 'lsg-status-unavailable', 'lsg-status-suspended'))
set_reading(lbl, '85.0°C', 'WARN')
assert lbl.has_css_class('lsg-status-warn') and not lbl.has_css_class('lsg-status-crit')
set_reading(lbl, '96.0°C', 'CRIT')
assert lbl.has_css_class('lsg-status-crit') and not lbl.has_css_class('lsg-status-warn')
set_reading(lbl, 'Sleeping', 'SUSPENDED')
assert lbl.has_css_class('lsg-status-suspended') and not lbl.has_css_class('lsg-status-crit')
set_reading(lbl, '—', 'UNAVAILABLE')
assert lbl.has_css_class('lsg-status-unavailable') and not lbl.has_css_class('lsg-status-suspended')

for raw in (None, '', ' ', '?', '—', '?s', '—%', '— MHz', '? °C', 'None', 'None°C'):
    assert normalize_telemetry_value(raw, 'OK') == ('—', 'UNAVAILABLE'), raw
    assert normalize_telemetry_value(raw, 'WARN') == ('—', 'UNAVAILABLE'), raw
assert normalize_telemetry_value('15s', 'OK') == ('15s', 'OK')
assert normalize_telemetry_value('None recorded', 'OK') == ('None recorded', 'OK')
assert format_reading({'x': {'value': None, 'status': 'UNAVAILABLE', 'unit': '%'}}, 'x') == ('—', 'UNAVAILABLE')
assert format_reading({'x': {'value': '?', 'status': 'OK', 'unit': 's'}}, 'x') == ('—', 'UNAVAILABLE')
assert format_reading({'x': {'value': None, 'status': 'OK', 'unit': '%'}}, 'x') == ('—', 'UNAVAILABLE')

row = TelemetryRow('Dirty Expire')
long_row = TelemetryRow('Config Source', long=True)
assert row.dot.get_visible() is False
assert long_row.dot.get_visible() is False

row.update('?s', 'OK')
assert row.val_lbl.get_text() == '—'
assert row.dot.get_visible() is False
assert row.val_lbl.has_css_class('lsg-status-unavailable')

row.update('—%', 'WARN')
assert row.val_lbl.get_text() == '—'
assert row.dot.get_visible() is False
assert row.val_lbl.has_css_class('lsg-status-unavailable')

row.update('15s', 'OK')
assert row.val_lbl.get_text() == '15s'
assert row.dot.get_visible() is False
assert not any(row.val_lbl.has_css_class(c) for c in ('lsg-status-warn', 'lsg-status-crit', 'lsg-status-unavailable', 'lsg-status-suspended'))

row.update('Sleeping', 'SUSPENDED')
assert row.val_lbl.get_text() == 'Sleeping'
assert row.dot.get_visible() is False
assert row.val_lbl.has_css_class('lsg-status-suspended')

win = Gtk.Window()
win.add_css_class('lsg-window')
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
box.append(row)
box.append(long_row)
win.set_child(box)
win.set_default_size(400, 200)
win.present()

def pump():
    ctx = GLib.MainContext.default()
    for _ in range(6):
        while ctx.pending():
            ctx.iteration(False)

pump()
pt_ok = row.key_lbl.compute_point(row, Graphene.Point().init(0, 0))[1].x
pt_long_ok = long_row.key_lbl.compute_point(long_row, Graphene.Point().init(0, 0))[1].x

row.update('90s', 'WARN')
long_row.update('missing', 'CRIT')
pump()
assert row.dot.get_visible() is True and row.dot.has_css_class('lsg-dot-warn')
assert row.val_lbl.has_css_class('lsg-status-warn')
assert long_row.dot.get_visible() is True and long_row.dot.has_css_class('lsg-dot-crit')
assert long_row.val_lbl.has_css_class('lsg-status-crit')
pt_warn = row.key_lbl.compute_point(row, Graphene.Point().init(0, 0))[1].x
pt_long_crit = long_row.key_lbl.compute_point(long_row, Graphene.Point().init(0, 0))[1].x
assert abs(pt_ok - pt_warn) < 0.5, (pt_ok, pt_warn)
assert abs(pt_long_ok - pt_long_crit) < 0.5, (pt_long_ok, pt_long_crit)
win.destroy()

pr = ProtectionPage()
pr.update({'audit': {}, 'readings': {}})
assert pr.wb_exp.val_lbl.get_text() == '—' and pr.wb_exp.dot.get_visible() is False
assert pr.wb_fl.val_lbl.get_text() == '—' and pr.wb_fl.dot.get_visible() is False
assert pr.sr_val.val_lbl.get_text() == '—' and pr.sr_val.dot.get_visible() is False

cfg = load_config()
ov = OverviewPage(cfg)
ov.update({
    'daemon_up': True, 'paused': False, 'series': {},
    'audit': {'sysrq': {'value': 244, 'target': 244, 'target_met': True, 'reisub_ready': True}, 'writeback': {'dirty_expire_sec': 15}, 'ntfs_shared': {'mounted': True, 'mode': 'rw'}},
    'readings': {'cpu.temp_c': {'value': 55.0, 'status': 'OK', 'unit': '°C'}, 'gpu.temp_c': {'value': None, 'status': 'SUSPENDED', 'unit': '°C'}, 'memory.used_pct': {'value': 40.0, 'status': 'OK', 'unit': '%'}},
    'deep': {'fans': {'cpu_rpm': 2100}},
}, cfg)
assert not ov.cpu_fan_badge.has_css_class('lsg-badge')
assert ov.cpu_fan_badge.get_text() == 'Fan 2100 RPM'
assert ov.gpu_fan_badge.get_text() == 'Fan —' and ov.gpu_fan_badge.has_css_class('lsg-status-unavailable')
assert ov.gpu_val.get_text() == 'Asleep'

hw = HardwarePage(cfg)
hw.update({
    'readings': {}, 'series': {},
    'deep': {
        'cores': [
            {'core_id': 0, 'kind': 'P', 'label': 'Core 0', 'temp_c': 60.0},
            {'core_id': 1, 'kind': 'P', 'label': 'Core 1', 'temp_c': 96.0},
        ],
        'cpus': [{'cpu_id': 0, 'kind': 'P', 'freq_mhz': 3000.0, 'util_pct': 10.0}],
    },
}, cfg)
assert hw.cores_pill.get_visible() is True and hw.cores_pill.get_text() == '2 cores'
assert not any(c.startswith('lsg-pill') or c.startswith('lsg-status-') for c in hw.cores_pill.get_css_classes())
assert hw.cpus_pill.get_visible() is True and hw.cpus_pill.get_text() == '1 logical CPU'
c0_lbl = hw._core_widgets[(0, 'Core 0')][1]
c1_lbl = hw._core_widgets[(1, 'Core 1')][1]
assert c0_lbl.get_visible() is True and c0_lbl.get_text() == '60.0°C' and not c0_lbl.has_css_class('lsg-pill')
assert c1_lbl.has_css_class('lsg-status-crit') and not c1_lbl.has_css_class('lsg-pill')

ins = InspectorPage(query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []})
ins.set_mode('live', notify=False, load_history=False)
ins.update({
    'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [],
    'gpu_wake_events': [{'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'category': 'gpu_wake', 'data': {'started_at': 'a', 'culprits': [{'comm': 'nvidia-smi', 'pid': 10}]}}],
    'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': [
        {'pid': 10, 'state': 'R', 'comm': 'worker', 'threads': 1, 'rss_kib': 1024},
        {'pid': 11, 'state': 'S', 'comm': 'sleepy', 'threads': 1, 'rss_kib': 1024},
        {'pid': 12, 'state': 'Z', 'comm': 'zombie', 'threads': 1, 'rss_kib': 0},
    ]},
})
assert ins.wake_pill.get_visible() is True and not ins.wake_pill.has_css_class('lsg-pill')
assert ins.proc_count_pill.get_visible() is True and not ins.proc_count_pill.has_css_class('lsg-pill')
proc_labels = [w for w in walk(ins.proc_list_box) if isinstance(w, Gtk.Label)]
for st_txt in ('Running', 'Sleeping', 'Stuck (zombie)'):
    st_w = next(w for w in proc_labels if w.get_text() == st_txt)
    assert st_w.get_visible() is True and not st_w.has_css_class('lsg-pill')
assert next(w for w in proc_labels if w.get_text() == 'Stuck (zombie)').has_css_class('lsg-status-crit')

ins.render_history_rows([
    {'boot_id': 'b', 'pid': 1, 'start_ticks': 1, 'comm': 'ok', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': '2026-12-20T09:01:00+00:00', 'exit_code': 0, 'peak_rss_kib': 1024},
    {'boot_id': 'b', 'pid': 2, 'start_ticks': 2, 'comm': 'warn', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': '2026-12-20T09:01:00+00:00', 'exit_code': 1, 'peak_rss_kib': 1024},
    {'boot_id': 'b', 'pid': 3, 'start_ticks': 3, 'comm': 'crit', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': '2026-12-20T09:01:00+00:00', 'exit_code': 139, 'peak_rss_kib': 1024},
])
hist_labels = [w for w in walk(ins.hist_list_box) if isinstance(w, Gtk.Label)]
ex0 = next(w for w in hist_labels if w.get_text() == 'Finished')
ex1 = next(w for w in hist_labels if w.get_text() == 'Failed (exit 1)')
ex139 = next(w for w in hist_labels if w.get_text() == 'Crashed (signal 11)')
assert ex0.get_visible() is True and ex0.has_css_class('lsg-muted') and not ex0.has_css_class('lsg-pill')
assert ex1.has_css_class('lsg-pill-warn') and ex1.get_visible() is True
assert ex139.has_css_class('lsg-pill-crit') and ex139.get_visible() is True

wk = WorkloadsPage(lambda *_: None, lambda *_: (True, ''), lambda *_: (True, ''))
wk.update({
    'readings': {'gpu.processes': {'value': []}},
    'workloads': {'ollama_models': [], 'docker': {'available': True, 'containers': [{'id': '1', 'name': 'pg', 'image': 'postgres', 'status': 'Up 3 hours (healthy)'}]}, 'vms': {'available': True, 'vms': ['vm1']}},
}, lambda *_: {'tag': 'Compute', 'protected': False})
wk_labels = [w for w in walk(wk.infra_grid) if isinstance(w, Gtk.Label)]
c_lbl = next(w for w in wk_labels if w.get_text() == 'Up 3 hours (healthy)')
assert c_lbl.get_visible() is True and not c_lbl.has_css_class('lsg-pill')
assert not next(w for w in wk_labels if w.get_text() == '1 running').has_css_class('lsg-pill')
assert not next(w for w in wk_labels if w.get_text() == '1 defined').has_css_class('lsg-pill')
""")


def test_css_borders_radii_and_non_clickable_surfaces():
    raw_css = resources.files("lsg.ui").joinpath("default.css").read_text()
    css = re.sub(r"/\*.*?\*/", "", raw_css, flags=re.S)

    for prop, val in re.findall(r"(border-(?:left|right|top|bottom)(?:-width)?)\s*:\s*([^;]+);", css):
        for px in re.findall(r"(\d+(?:\.\d+)?)px", val):
            assert float(px) <= 1.0, f"{prop}: {val}"

    for prop, val in re.findall(r"\b(border|border-width)\s*:\s*([^;]+);", css):
        for px in re.findall(r"(\d+(?:\.\d+)?)px", val):
            assert float(px) <= 1.0, f"{prop}: {val}"

    blocks = re.findall(r"([^{}]+)\{([^{}]*)\}", css)
    for selector, body in blocks:
        sel = " ".join(selector.split())
        radii = re.findall(r"border-radius\s*:\s*([^;]+);", body)
        for radius in radii:
            tokens = radius.split()
            for tok in tokens:
                if tok == "999px":
                    assert "switch" in sel, f"999px used outside switch in {sel}"
                else:
                    assert tok in ("6px", "8px", "10px"), f"Unexpected radius {tok} in {sel}"

        if any(card in sel for card in (".lsg-card", ".lsg-card-hero", ".lsg-card-elevated")):
            assert ":hover" not in sel, sel
            assert "transition" not in body, sel

        if sel == ".lsg-brand":
            assert "background-color" not in body and "border" not in body and "border-radius" not in body

        if sel == ".lsg-keycap":
            assert "border-bottom" not in body

        if sel == ".lsg-banner-info":
            assert "border-left" not in body


def test_make_section_and_segmented_toggle_controls():
    run_gtk("""
import time
from unittest.mock import patch
gi.require_version('Graphene', '1.0')
from gi.repository import GLib, Graphene
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage
from lsg.ui.pages import EventsPage
from lsg.ui.widgets import Section, SegmentedControl, make_section

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

sec_plain = make_section('Core temperatures')
assert isinstance(sec_plain, Section)
assert sec_plain.box.get_orientation() == Gtk.Orientation.VERTICAL
assert sec_plain.count is None
assert not any(c.startswith('lsg-card') for c in sec_plain.box.get_css_classes())

box, header, count_lbl = make_section('Events', count='120 events', spacing=12)
assert count_lbl is not None and count_lbl.get_text() == '120 events'
assert count_lbl.has_css_class('lsg-muted') and count_lbl.has_css_class('lsg-num')
assert count_lbl.get_valign() == Gtk.Align.CENTER
assert box.get_spacing() == 12
btn_tail = Gtk.Button(label='Export')
header.append(btn_tail)

win = Gtk.Window()
win.set_default_size(600, 200)
win.set_child(box)
win.present()
ctx = GLib.MainContext.default()
for _ in range(5):
    while ctx.pending():
        ctx.iteration(False)
title_lbl = header.get_first_child()
x_title = title_lbl.compute_point(header, Graphene.Point().init(0, 0))[1].x
x_count = count_lbl.compute_point(header, Graphene.Point().init(0, 0))[1].x
x_tail = btn_tail.compute_point(header, Graphene.Point().init(0, 0))[1].x
assert x_title < x_count < x_tail and (x_tail - x_count) > 100, (x_title, x_count, x_tail)
win.destroy()
assert box.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420

# Events severity filter: grouped ToggleButtons, CSS, mouse/keyboard/code updates
ev = EventsPage(lambda: None)
ev_renders = []
orig_render = ev._render_rows
ev._render_rows = lambda: (ev_renders.append(ev._filter), orig_render())
ev.update({'events': [
    {'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'INFO', 'category': 'daemon', 'message': 'ok'},
    {'id': 2, 'ts': '2026-12-20T09:01:00+00:00', 'severity': 'WARN', 'category': 'memory', 'message': 'high'},
    {'id': 3, 'ts': '2026-12-20T09:02:00+00:00', 'severity': 'CRITICAL', 'category': 'thermal', 'message': 'hot'},
]})
ev_renders.clear()
for b in ev._filter_btns.values():
    assert isinstance(b, Gtk.ToggleButton)
    assert b.get_accessible_role() == Gtk.AccessibleRole.TOGGLE_BUTTON
    assert b.get_focusable() and b.get_can_focus()
    assert b.has_css_class('lsg-segment')
assert ev._filter_seg.has_css_class('lsg-segmented')
assert ev._filter_btns['ALL'].get_active() is True

ev._filter_btns['WARN'].set_active(True)
assert ev._filter == 'WARN' and ev._filter_btns['ALL'].get_active() is False
assert ev_renders == ['WARN']

ev._filter_btns['CRITICAL'].emit('clicked')
assert ev._filter == 'CRITICAL' and ev._filter_btns['WARN'].get_active() is False
assert ev_renders == ['WARN', 'CRITICAL']

ev._set_filter('INFO')
assert ev._filter_btns['INFO'].get_active() is True
assert ev_renders == ['WARN', 'CRITICAL', 'INFO']

# Inspector mode, sort, and time segmented controls
rpc_calls = []
mode_changes = []
def fake_query(cmd, extra=None):
    rpc_calls.append((cmd, extra))
    if cmd == 'boot_sessions':
        return {'ok': True, 'boot_sessions': []}
    return {'ok': True, 'processes': []}

ins = InspectorPage(
    inspect_fn=lambda pid: {'ok': False, 'pid': pid, 'error': 'none'},
    on_mode_changed=mode_changes.append,
    query_fn=fake_query,
)
for grp in (ins._mode_seg, ins._sort_seg, ins._time_seg):
    assert isinstance(grp, SegmentedControl)
    assert grp.has_css_class('lsg-segmented')
    for b in grp.buttons.values():
        assert isinstance(b, Gtk.ToggleButton)
        assert b.get_accessible_role() == Gtk.AccessibleRole.TOGGLE_BUTTON
        assert b.has_css_class('lsg-segment')

assert ins.btn_mode_live.get_active() is True
with patch.object(ins, 'refresh_history') as m_ref:
    ins.btn_mode_history.set_active(True)
    assert ins.mode == 'history'
    assert ins.btn_mode_live.get_active() is False
    assert mode_changes == ['history']
    assert m_ref.call_count == 1

    ins.set_mode('live')
    assert ins.btn_mode_live.get_active() is True
    assert ins.btn_mode_history.get_active() is False
    assert mode_changes == ['history', 'live']
    assert m_ref.call_count == 1

    ins.set_mode('history', notify=False, load_history=False)
    assert ins.btn_mode_history.get_active() is True
    assert mode_changes == ['history', 'live']
    assert m_ref.call_count == 1

ins.set_mode('live', notify=False, load_history=False)
ins.update({
    'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [],
    'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': [
        {'pid': 20, 'state': 'S', 'comm': 'b', 'threads': 2, 'rss_kib': 4096},
        {'pid': 10, 'state': 'R', 'comm': 'a', 'threads': 1, 'rss_kib': 1024},
    ]},
})
sort_renders = []
orig_proc_render = ins._render_process_table
ins._render_process_table = lambda: (sort_renders.append(ins._sort_mode), orig_proc_render())
ins.sort_buttons['pid'].set_active(True)
assert ins._sort_mode == 'pid' and list(ins._proc_buttons) == [10, 20]
assert sort_renders == ['pid']
ins.sort_buttons['threads'].emit('clicked')
assert ins._sort_mode == 'threads' and list(ins._proc_buttons) == [20, 10]
assert sort_renders == ['pid', 'threads']
ins._set_sort_mode('rss')
assert ins.sort_buttons['rss'].get_active() is True and list(ins._proc_buttons) == [20, 10]
assert sort_renders == ['pid', 'threads', 'rss']

hist_loads = []
ins.load_process_history = lambda: hist_loads.append(ins._hist_since)
ins.time_buttons['24h'].set_active(True)
assert ins._hist_since == '24h' and hist_loads == ['24h']
ins._set_time_filter('7d')
assert ins.time_buttons['7d'].get_active() is True and hist_loads == ['24h', '7d']

with patch.object(ins, 'refresh_history') as m_ref:
    ins.open_boot_history('boot-x')
    assert ins.time_buttons['90d'].get_active() is True
    assert ins.btn_mode_history.get_active() is True
    assert hist_loads == ['24h', '7d']
    assert m_ref.call_count == 1

# Verify brand has no box, keyboard activate() works on segmented toggles, and selected rows stay marked
app = LsgDashboardApp()
app._load_css()
sidebar = app._build_sidebar()
brand = next(w for w in walk(sidebar) if w.has_css_class('lsg-brand'))
assert brand is not None
w_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
w_box.append(sidebar)
w_box.append(ins.root)
test_win = Gtk.Window()
test_win.add_css_class('lsg-window')
test_win.set_child(w_box)
test_win.present()
for _ in range(5):
    while ctx.pending():
        ctx.iteration(False)
ins.set_mode('history', notify=False, load_history=False)
ins.btn_mode_live.activate()
deadline = time.monotonic() + 1.0
while not ins.btn_mode_live.get_active() and time.monotonic() < deadline:
    while ctx.pending():
        ctx.iteration(False)
    time.sleep(0.01)
assert ins.btn_mode_live.get_active() is True and ins.mode == 'live'
with patch('lsg.ui.inspector.GLib.idle_add'):
    ins.select_pid(10)
assert ins._proc_buttons[10].has_css_class('active')
test_win.destroy()
""")


def test_overview_page_states_tags_and_readings():
    run_gtk("""
import copy
from lsg.common.config import load_config
from lsg.ui.pages import OverviewPage, overview_alert

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_pills(root):
    return [w for w in walk(root) if w.has_css_class('lsg-pill') and w.get_visible()]

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

cfg = load_config()
ov = OverviewPage(cfg)

# No cards on Overview
assert not any(w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated') for w in walk(ov.root))

pts = [{'ts': f't{i}', 'value': 50.0 + i, 'status': 'OK'} for i in range(5)]
healthy_data = {
    'daemon_up': True, 'paused': False,
    'readings': {
        'cpu.temp_c': {'value': 61.0, 'status': 'OK', 'unit': '°C'},
        'cpu.util_pct': {'value': 23.4, 'status': 'OK', 'unit': '%'},
        'system.load_1m': {'value': 1.84, 'status': 'OK', 'unit': ''},
        'fan.cpu_rpm': {'value': 4921, 'status': 'OK', 'unit': 'RPM'},
        'fan.gpu_rpm': {'value': 5110, 'status': 'OK', 'unit': 'RPM'},
        'gpu.temp_c': {'value': 54, 'status': 'OK', 'unit': '°C'},
        'gpu.vram_used_mib': {'value': 3760, 'status': 'OK', 'unit': 'MiB'},
        'gpu.vram_total_mib': {'value': 6144, 'status': 'OK', 'unit': 'MiB'},
        'gpu.power_w': {'value': 31.2, 'status': 'OK', 'unit': 'W'},
        'memory.used_pct': {'value': 48.1, 'status': 'OK', 'unit': '%'},
        'memory.used_gib': {'value': 15.0, 'status': 'OK', 'unit': 'GiB'},
        'memory.total_gib': {'value': 31.2, 'status': 'OK', 'unit': 'GiB'},
        'nvme.temp_c': {'value': 44, 'status': 'OK', 'unit': '°C'},
        'fs.root.state': {'value': {'mountpoint': '/', 'mounted': True, 'mode': 'rw', 'used_pct': 63.0}, 'status': 'OK'},
    },
    'deep': None,
    'series': {k: pts for k in ('cpu.temp_c', 'cpu.util_pct', 'gpu.temp_c', 'memory.used_pct')},
    'audit': {
        'sysrq': {'value': 244, 'target': 244, 'target_met': True, 'reisub_ready': True},
        'ntfs_shared': {'mounted': True, 'mode': 'rw', 'fstype': 'ntfs3', 'dirty_warning': False},
    },
}

ov.update(healthy_data, cfg)
assert visible_pills(ov.root) == []
assert ov.hero_title.get_text() == 'Everything is within limits'
assert ov.hero_dot.has_css_class('lsg-dot-ok')
assert ov.hero_sub.get_text() == 'Actions are blocked by observe-only mode'
assert not ov.hero_sysrq_warn.get_visible()
assert not ov.hero_disk_warn.get_visible()
assert ov.cpu_val.get_text() == '61.0°C'
assert not any(ov.cpu_val.has_css_class(c) for c in ('lsg-status-warn', 'lsg-status-crit', 'lsg-status-unavailable', 'lsg-status-suspended'))
assert ov.cpu_detail.get_text() == 'Load 23.4%, 1-minute average 1.84'
assert ov.cpu_fan_badge.get_text() == 'Fan 4921 RPM'
assert ov.gpu_detail.get_text() == 'VRAM 3760 / 6144 MiB, power 31.2 W'
assert ov.mem_detail.get_text() == 'Used 15.0 / 31.2 GiB, root disk 63.0%, NVMe 44°C'
assert all('·' not in t for t in visible_texts(ov.root))
assert 'Recent history' in visible_texts(ov.root)
for unit_lbl in ('CPU temp (°C)', 'CPU load (%)', 'GPU temp (°C)', 'RAM (%)'):
    assert unit_lbl in visible_texts(ov.root)

cfg_allow = copy.deepcopy(cfg)
cfg_allow['protection']['observe_only'] = False
ov.update(healthy_data, cfg_allow)
assert ov.hero_sub.get_text() == 'Actions are allowed'

# Sleeping GPU
asleep_data = copy.deepcopy(healthy_data)
for k in ('gpu.temp_c', 'gpu.vram_used_mib', 'gpu.vram_total_mib', 'gpu.power_w'):
    asleep_data['readings'][k] = {'value': None, 'status': 'SUSPENDED', 'unit': ''}
asleep_data['series'].pop('gpu.temp_c', None)
ov.update(asleep_data, cfg)
assert visible_pills(ov.root) == []
assert ov.gpu_val.get_text() == 'Asleep'
assert ov.gpu_val.has_css_class('lsg-status-suspended')
assert ov.gpu_detail.get_text() == 'Powered down to save energy'
assert ov.gpu_chart._empty_text == 'GPU is asleep'
assert ov.leg_gpu_t.val_lbl.get_text() == 'Asleep'
assert not any('D3cold' in t or 'zero-wake' in t.lower() for t in visible_texts(ov.root))

# Paused monitoring
paused_data = copy.deepcopy(healthy_data)
paused_data['paused'] = True
ov.update(paused_data, cfg)
assert ov.hero_title.get_text() == 'Monitoring is paused'
assert ov.hero_dot.has_css_class('lsg-dot-warn')

# Service not running & empty readings
empty_data = {
    'daemon_up': False, 'paused': False,
    'readings': {}, 'deep': None, 'series': {}, 'audit': {},
}
ov.update(empty_data, cfg)
assert visible_pills(ov.root) == []
assert ov.hero_title.get_text() == 'Monitoring is offline'
assert not any('not running' in t or 'last saved' in t for t in visible_texts(ov.root))
assert not ov.hero_sysrq_warn.get_visible()
assert not ov.hero_disk_warn.get_visible()
assert ov.cpu_val.get_text() == '—' and ov.cpu_val.has_css_class('lsg-status-unavailable')
assert ov.gpu_val.get_text() == '—' and ov.gpu_val.has_css_class('lsg-status-unavailable')
assert ov.mem_val.get_text() == '—' and ov.mem_val.has_css_class('lsg-status-unavailable')
for ch in (ov.cpu_chart, ov.gpu_chart, ov.mem_chart, ov.history_chart):
    assert ch._empty_text == 'No readings yet'

# Problem / extreme state + long shared mountpoint does not widen page
extreme_data = copy.deepcopy(healthy_data)
extreme_data['readings']['cpu.temp_c'] = {'value': 85.0, 'status': 'OK', 'unit': '°C'}
extreme_data['readings']['gpu.temp_c'] = {'value': 91, 'status': 'OK', 'unit': '°C'}
extreme_data['readings']['memory.used_pct'] = {'value': 97.4, 'status': 'OK', 'unit': '%'}
extreme_data['audit'] = {
    'sysrq': {'value': 176, 'target': 244, 'target_met': False, 'reisub_ready': False},
    'ntfs_shared': {'mounted': True, 'mode': 'ro', 'mountpoint': '/mnt/shared/' + 'long/' * 30, 'dirty_warning': True},
}
ov.update(extreme_data, cfg)
expected_title, expected_st = overview_alert(extreme_data['readings'], cfg)
assert ov.hero_title.get_text() == expected_title
assert ov.hero_dot.has_css_class('lsg-dot-crit' if expected_st == 'CRIT' else 'lsg-dot-warn')
assert ov.cpu_val.has_css_class('lsg-status-warn')
assert ov.gpu_val.has_css_class('lsg-status-crit')
assert ov.mem_val.has_css_class('lsg-status-crit')
assert [p.get_text() for p in visible_pills(ov.root)] == ['Warning', 'Critical', 'Critical']
assert ov.hero_sysrq_warn.get_visible() and ov.hero_sysrq_warn.has_css_class('lsg-status-warn')
assert '176' in ov.hero_sysrq_warn.get_text() and '244' in ov.hero_sysrq_warn.get_text()
assert ov.hero_disk_warn.get_visible() and ov.hero_disk_warn.has_css_class('lsg-status-crit')
assert 'read-only' in ov.hero_disk_warn.get_text() and 'dirty' in ov.hero_disk_warn.get_text()
assert ov.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420
""")


def test_hardware_charts_sensors_and_disks():
    run_gtk("""
import copy
from lsg.common.config import load_config
from lsg.ui.pages import HardwarePage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_pills(root):
    return [w for w in walk(root) if w.has_css_class('lsg-pill') and w.get_visible()]

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

cfg = load_config()
hw = HardwarePage(cfg)

# Charts, sensors, and disks sit directly on the page background without cards around them
def ancestor_is_card(w):
    cur = w.get_parent()
    while cur is not None:
        if cur.has_css_class('lsg-card') or cur.has_css_class('lsg-card-elevated'):
            return True
        cur = cur.get_parent()
    return False

for w in (hw.chart_cpu, hw.chart_gpu, hw.chart_mem, hw.sensor_rows['cpu.temp_c'], hw.fs_box):
    assert not ancestor_is_card(w), w

texts_init = visible_texts(hw.root)
for heading in (
    'CPU temperature and load',
    'GPU temperature, load and memory',
    'Memory and swap',
    'Live hardware sensors',
    'Filesystem capacity',
):
    assert heading in texts_init

sensor_keys = list(hw.sensor_rows)
for k in sensor_keys[:-1]:
    assert hw.sensor_rows[k].has_css_class('lsg-row-sep')
assert not hw.sensor_rows[sensor_keys[-1]].has_css_class('lsg-row-sep')

# Normal state: spaced units, no sensor dots, rw disk has no Read-only tag
normal_data = {
    'daemon_up': True,
    'readings': {
        'cpu.util_pct': {'value': 23.4, 'status': 'OK', 'unit': '%'},
        'cpu.temp_c': {'value': 61.0, 'status': 'OK', 'unit': '°C'},
        'cpu.package_temp_c': {'value': 64.0, 'status': 'OK', 'unit': '°C'},
        'fan.cpu_rpm': {'value': 4921, 'status': 'OK', 'unit': 'RPM'},
        'fan.gpu_rpm': {'value': 5110, 'status': 'OK', 'unit': 'RPM'},
        'gpu.temp_c': {'value': 54, 'status': 'OK', 'unit': '°C'},
        'gpu.util_pct': {'value': 12, 'status': 'OK', 'unit': '%'},
        'gpu.vram_used_mib': {'value': 3760, 'status': 'OK', 'unit': 'MiB'},
        'gpu.vram_total_mib': {'value': 6144, 'status': 'OK', 'unit': 'MiB'},
        'gpu.vram_pct': {'value': 61.2, 'status': 'OK', 'unit': '%'},
        'gpu.power_w': {'value': 31.2, 'status': 'OK', 'unit': 'W'},
        'gpu.power_limit_w': {'value': 95.0, 'status': 'OK', 'unit': 'W'},
        'memory.used_gib': {'value': 15.0, 'status': 'OK', 'unit': 'GiB'},
        'memory.total_gib': {'value': 31.2, 'status': 'OK', 'unit': 'GiB'},
        'memory.used_pct': {'value': 48.1, 'status': 'OK', 'unit': '%'},
        'swap.used_pct': {'value': 3.2, 'status': 'OK', 'unit': '%'},
        'nvme.temp_c': {'value': 44, 'status': 'OK', 'unit': '°C'},
        'system.load_1m': {'value': 1.84, 'status': 'OK', 'unit': ''},
        'system.uptime_sec': {'value': 93720, 'status': 'OK', 'unit': 's'},
        'fs.root.state': {'value': {'mountpoint': '/', 'fstype': 'ext4', 'mounted': True, 'mode': 'rw', 'used_pct': 63.0, 'free_gib': 12.1}, 'status': 'OK'},
    },
    'deep': None,
    'series': {},
}
hw.update(normal_data, cfg)

assert hw.sensor_rows['cpu.util_pct'].val_lbl.get_text() == '23.4%'
assert hw.sensor_rows['cpu.temp_c'].val_lbl.get_text() == '61.0°C'
assert hw.sensor_rows['fan.cpu_rpm'].val_lbl.get_text() == '4921 RPM'
assert hw.sensor_rows['gpu.vram_used_mib'].val_lbl.get_text() == '3760 MiB'
assert hw.sensor_rows['gpu.power_w'].val_lbl.get_text() == '31.2 W'
assert hw.sensor_rows['memory.used_gib'].val_lbl.get_text() == '15.0 GiB'
for row in hw.sensor_rows.values():
    assert not row.dot.get_visible()
    assert not row.val_lbl.has_css_class('lsg-status-warn')
    assert not row.val_lbl.has_css_class('lsg-status-crit')

assert visible_pills(hw.fs_box) == []
root_mp, root_type, root_pill, root_bar, root_sub = hw._fs_widgets['fs.root.state']
assert root_mp.get_text() == '/'
assert root_type.get_text() == 'ext4' and root_type.get_visible()
assert not root_pill.get_visible()
assert root_bar.get_visible()
assert root_sub.get_text() == '63.0% used, 12.1 GiB free'
assert not root_sub.has_css_class('lsg-status-warn')
assert not root_sub.has_css_class('lsg-status-crit')

# Threshold colouring and dots in sensor list, plus read-only and unmounted disks
warn_data = copy.deepcopy(normal_data)
warn_data['readings']['cpu.temp_c'] = {'value': 84.0, 'status': 'OK', 'unit': '°C'}
warn_data['readings']['cpu.package_temp_c'] = {'value': 94.0, 'status': 'OK', 'unit': '°C'}
warn_data['readings']['gpu.temp_c'] = {'value': 82, 'status': 'OK', 'unit': '°C'}
warn_data['readings']['gpu.vram_used_mib'] = {'value': 5500, 'status': 'OK', 'unit': 'MiB'}
warn_data['readings']['gpu.vram_pct'] = {'value': 89.5, 'status': 'OK', 'unit': '%'}
warn_data['readings']['memory.used_gib'] = {'value': 29.8, 'status': 'OK', 'unit': 'GiB'}
warn_data['readings']['memory.used_pct'] = {'value': 95.5, 'status': 'OK', 'unit': '%'}
warn_data['readings']['fs.home.state'] = {
    'value': {'mountpoint': '/home', 'fstype': 'ext4', 'mounted': True, 'mode': 'ro', 'used_pct': 88.0, 'free_gib': 18.2},
    'status': 'OK',
}
warn_data['readings']['fs.shared.state'] = {
    'value': {'mountpoint': '/mnt/shared/' + 'long/' * 30, 'mounted': False},
    'status': 'UNAVAILABLE',
}
hw.update(warn_data, cfg)

assert hw.sensor_rows['cpu.temp_c'].dot.get_visible() and hw.sensor_rows['cpu.temp_c'].dot.has_css_class('lsg-dot-warn')
assert hw.sensor_rows['cpu.temp_c'].val_lbl.has_css_class('lsg-status-warn')
assert hw.sensor_rows['cpu.package_temp_c'].dot.get_visible() and hw.sensor_rows['cpu.package_temp_c'].dot.has_css_class('lsg-dot-crit')
assert hw.sensor_rows['cpu.package_temp_c'].val_lbl.has_css_class('lsg-status-crit')
assert hw.sensor_rows['gpu.temp_c'].dot.get_visible() and hw.sensor_rows['gpu.temp_c'].dot.has_css_class('lsg-dot-warn')
assert hw.sensor_rows['gpu.temp_c'].val_lbl.has_css_class('lsg-status-warn')
assert hw.sensor_rows['gpu.vram_used_mib'].dot.get_visible() and hw.sensor_rows['gpu.vram_used_mib'].dot.has_css_class('lsg-dot-warn')
assert hw.sensor_rows['gpu.vram_used_mib'].val_lbl.has_css_class('lsg-status-warn')
assert hw.sensor_rows['memory.used_gib'].dot.get_visible() and hw.sensor_rows['memory.used_gib'].dot.has_css_class('lsg-dot-crit')
assert hw.sensor_rows['memory.used_gib'].val_lbl.has_css_class('lsg-status-crit')

# Fallback threshold computation when *_pct keys are omitted
fallback_data = copy.deepcopy(warn_data)
del fallback_data['readings']['gpu.vram_pct']
del fallback_data['readings']['memory.used_pct']
fallback_data['readings']['gpu.vram_used_mib'] = {'value': 6070, 'status': 'OK', 'unit': 'MiB'}
fallback_data['readings']['memory.used_gib'] = {'value': 27.0, 'status': 'OK', 'unit': 'GiB'}
hw.update(fallback_data, cfg)
assert hw.sensor_rows['gpu.vram_used_mib'].dot.has_css_class('lsg-dot-crit')
assert hw.sensor_rows['gpu.vram_used_mib'].val_lbl.has_css_class('lsg-status-crit')
assert hw.sensor_rows['memory.used_gib'].dot.has_css_class('lsg-dot-warn')
assert hw.sensor_rows['memory.used_gib'].val_lbl.has_css_class('lsg-status-warn')

# Read-only disk and unmounted disk
_, _, home_pill, home_bar, home_sub = hw._fs_widgets['fs.home.state']
assert home_pill.get_visible() and home_pill.get_text() == 'Read-only' and home_pill.has_css_class('lsg-pill-crit')
assert home_bar.get_visible() and home_bar.has_css_class('lsg-bar-warn')
assert home_sub.get_text() == '88.0% used, 18.2 GiB free' and home_sub.has_css_class('lsg-status-warn')

shared_mp, shared_type, shared_pill, shared_bar, shared_sub = hw._fs_widgets['fs.shared.state']
assert shared_mp.get_text().startswith('/mnt/shared/')
assert not shared_type.get_visible()
assert not shared_pill.get_visible()
assert not shared_bar.get_visible()
assert shared_sub.get_text() == 'Not mounted' and shared_sub.has_css_class('lsg-muted')

# Mounted disk without numeric used_pct does not fabricate 0.0%
partial_fs = copy.deepcopy(normal_data)
partial_fs['readings']['fs.shared.state'] = {
    'value': {'mountpoint': '/mnt/shared', 'fstype': 'ntfs3', 'mounted': True, 'mode': 'rw'},
    'status': 'OK',
}
hw.update(partial_fs, cfg)
_, _, _, p_bar, p_sub = hw._fs_widgets['fs.shared.state']
assert not p_bar.get_visible()
assert p_sub.get_text() == 'Usage unavailable' and p_sub.has_css_class('lsg-muted')

assert hw.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420

# Sleeping GPU: sensor rows say Asleep in muted text and GPU chart says GPU is asleep
asleep_data = copy.deepcopy(normal_data)
for k in ('gpu.temp_c', 'gpu.util_pct', 'gpu.vram_used_mib', 'gpu.vram_pct', 'gpu.power_w', 'gpu.power_limit_w'):
    asleep_data['readings'][k] = {'value': None, 'status': 'SUSPENDED', 'unit': ''}
hw.update(asleep_data, cfg)
assert hw.chart_gpu._empty_text == 'GPU is asleep'
assert hw.leg_gpu_t.val_lbl.get_text() == 'Asleep'
for k in ('gpu.temp_c', 'gpu.util_pct', 'gpu.vram_used_mib', 'gpu.power_w', 'gpu.power_limit_w'):
    row = hw.sensor_rows[k]
    assert row.val_lbl.get_text() == 'Asleep'
    assert row.val_lbl.has_css_class('lsg-status-suspended')
    assert not row.dot.get_visible()

# No disks reported yet (online vs service not running)
hw.update({'daemon_up': True, 'readings': {}, 'deep': None, 'series': {}}, cfg)
assert not hw._fs_widgets
assert 'No disks reported yet' in visible_texts(hw.fs_box)[0]
assert hw.chart_cpu._empty_text == 'No readings yet'
assert hw.chart_gpu._empty_text == 'No readings yet'
assert hw.chart_mem._empty_text == 'No readings yet'

hw.update({'daemon_up': False, 'readings': {}, 'deep': None, 'series': {}}, cfg)
empty_fs_text = visible_texts(hw.fs_box)[0]
assert empty_fs_text == 'No disks reported yet'
""")


def test_hardware_cores_cpus_and_idle_states():
    run_gtk("""
from lsg.common.config import load_config
from lsg.ui.pages import HardwarePage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def ancestor_is_card(w):
    cur = w.get_parent()
    while cur is not None:
        if cur.has_css_class('lsg-card') or cur.has_css_class('lsg-card-elevated'):
            return True
        cur = cur.get_parent()
    return False

cfg = load_config()
hw = HardwarePage(cfg)

for w in (hw.cores_box, hw.cpus_box, hw.cstate_bar):
    assert not ancestor_is_card(w), w

# Waiting state when service is running without detailed readings yet
hw.update({'daemon_up': True, 'readings': {}, 'deep': None, 'series': {}}, cfg)
init_texts = visible_texts(hw.root)
assert 'Silicon & thermal matrix' not in init_texts
assert 'Core temperatures' in init_texts
assert 'Processor load and speed' in init_texts
assert 'Time spent idle' in init_texts
assert not any('tier' in t.lower() for t in init_texts)
assert not any(t.startswith('/sys') or t.startswith('/proc') for t in init_texts)
assert init_texts.count('Waiting for the first detailed readings') == 3
assert not hw.cores_pill.get_visible()
assert not hw.cpus_pill.get_visible()
assert not hw.cstate_bar.get_visible()

# Service not running
hw.update({'daemon_up': False, 'readings': {}, 'deep': None, 'series': {}}, cfg)
offline_texts = visible_texts(hw.root)
assert not any('tier' in t.lower() for t in offline_texts)
assert visible_texts(hw.cores_box) == ['No core temperatures yet']
assert visible_texts(hw.cpus_box) == ['No CPU readings yet']
assert hw.cstate_empty_lbl.get_text() == 'No idle-state readings yet'

# No per-core sensors reported while service is running
hw.update({'daemon_up': True, 'readings': {}, 'deep': {'cores': [], 'cpus': []}, 'series': {}}, cfg)
assert visible_texts(hw.cores_box) == ['This machine reports no per-core temperatures']
assert hw.cores_pill.get_visible() and hw.cores_pill.get_text() == '0 cores'
assert hw.cpus_pill.get_visible() and hw.cpus_pill.get_text() == '0 logical CPUs'

# Populated cores, logical CPUs, and idle states
cores = [
    {'core_id': i, 'kind': 'P' if i < 6 else 'E', 'label': f'Core {i}', 'temp_c': 60.0 + i * 3.0, 'source': '/sys/class/hwmon/hwmon6/temp2_input'}
    for i in range(10)
]
cores[9]['temp_c'] = 96.0
cpus = [
    {
        'cpu_id': i,
        'kind': 'P' if i < 12 else 'E',
        'freq_mhz': 1400.0 + i * 150.0,
        'util_pct': 98.0 if i == 0 else (75.0 if i == 1 else 20.0),
        'cstate_pct': {'C0': 20.0, 'POLL': 2.0, 'C1E': 8.0, 'C6': 30.0, 'C8': 20.0, 'C10': 20.0},
    }
    for i in range(16)
]
hw.update({'daemon_up': True, 'readings': {}, 'deep': {'cores': cores, 'cpus': cpus}, 'series': {}}, cfg)

pop_texts = visible_texts(hw.root)
assert not any('tier' in t.lower() for t in pop_texts)
assert not any(t.startswith('/sys') or t.startswith('/proc') or t.startswith('Kernel states:') for t in pop_texts)
assert hw.cores_pill.get_text() == '10 cores'
assert hw.cpus_pill.get_text() == '16 logical CPUs'
assert not any(c.startswith('lsg-pill') or c.startswith('lsg-status-') for c in hw.cores_pill.get_css_classes())
assert not any(c.startswith('lsg-pill') or c.startswith('lsg-status-') for c in hw.cpus_pill.get_css_classes())

assert 'Performance cores (6)' in pop_texts
assert 'Efficiency cores (4)' in pop_texts
assert set(hw._core_group_boxes) == {'P-cores', 'E-cores'}
assert pop_texts.count('P = performance core, E = efficiency core') == 1

# Core tiles have no box classes and temperature uses plain text below threshold
for tile, temp_lbl, bar in hw._core_widgets.values():
    assert not any(c.startswith('lsg-core-tile') or c.startswith('lsg-card') for c in tile.get_css_classes())
    for w in walk(tile):
        assert not w.has_css_class('lsg-badge') and not w.has_css_class('lsg-badge-p') and not w.has_css_class('lsg-badge-e')

c0_tile, c0_temp, c0_bar = hw._core_widgets[(0, 'Core 0')]
assert c0_temp.get_text() == '60.0°C'
assert not any(c0_temp.has_css_class(c) for c in ('lsg-status-ok', 'lsg-status-warn', 'lsg-status-crit'))
assert not c0_bar.has_css_class('lsg-bar-warn') and not c0_bar.has_css_class('lsg-bar-crit')
assert '/sys/class/hwmon/hwmon6' in (c0_tile.get_tooltip_text() or '')

c8_tile, c8_temp, c8_bar = hw._core_widgets[(8, 'Core 8')]
assert c8_temp.has_css_class('lsg-status-warn') and c8_bar.has_css_class('lsg-bar-warn')
c9_tile, c9_temp, c9_bar = hw._core_widgets[(9, 'Core 9')]
assert c9_temp.has_css_class('lsg-status-crit') and c9_bar.has_css_class('lsg-bar-crit')

# Logical CPU cells have no boxes and keep neutral bars even at 75% and 98% load
for cpu_id, (cell, freq_lbl, bar, pct_lbl) in hw._cpu_widgets.items():
    assert not any(c.startswith('lsg-cpu-cell') or c.startswith('lsg-card') for c in cell.get_css_classes())
    assert not bar.has_css_class('lsg-bar-warn') and not bar.has_css_class('lsg-bar-crit')
    assert not pct_lbl.has_css_class('lsg-status-warn') and not pct_lbl.has_css_class('lsg-status-crit')
    assert '/proc/stat' in (cell.get_tooltip_text() or '')
    for w in walk(cell):
        assert not w.has_css_class('lsg-badge') and not w.has_css_class('lsg-badge-p') and not w.has_css_class('lsg-badge-e')

# Missing speed and load normalize to plain '—'
hw.update({
    'daemon_up': True,
    'readings': {},
    'deep': {'cores': [], 'cpus': [{'cpu_id': 0, 'kind': 'P', 'freq_mhz': None, 'util_pct': None}]},
    'series': {},
}, cfg)
assert visible_texts(hw.root).count('P = performance core, E = efficiency core') == 1
_, miss_freq, miss_bar, miss_pct = hw._cpu_widgets[0]
assert miss_freq.get_text() == '—' and miss_freq.has_css_class('lsg-status-unavailable')
assert miss_pct.get_text() == '—' and miss_pct.has_css_class('lsg-status-unavailable')
assert not miss_bar.has_css_class('lsg-bar-warn') and not miss_bar.has_css_class('lsg-bar-crit')

# Idle summary, plain-word legend labels, C10 bucket placement, and kernel-state tooltip
hw.update({'daemon_up': True, 'readings': {}, 'deep': {'cores': cores, 'cpus': cpus}, 'series': {}}, cfg)
assert hw.cstate_bar.get_visible() and hw.cstate_leg_row.get_visible()
assert hw.cstate_summary_lbl.get_text() == '20.0% active, 80.0% idle'
assert hw.leg_c0.name_lbl.get_text() == 'Active (C0)' and hw.leg_c0.val_lbl.get_text() == '20.0%'
assert hw.leg_c1.name_lbl.get_text() == 'Light idle (C1)' and hw.leg_c1.val_lbl.get_text() == '10.0%'
assert hw.leg_c6.name_lbl.get_text() == 'Deep idle (C6)' and hw.leg_c6.val_lbl.get_text() == '30.0%'
assert hw.leg_c8.name_lbl.get_text() == 'Deepest idle (C8\u2013C10)' and hw.leg_c8.val_lbl.get_text() == '40.0%'
bar_tip = hw.cstate_bar.get_tooltip_text() or ''
assert 'Kernel states:' in bar_tip and 'C10 20.0%' in bar_tip and '/sys/devices/system/cpu/cpu*/cpuidle/state*/time' in bar_tip
assert 'Kernel states:' in (hw.cstate_summary_lbl.get_tooltip_text() or '')

assert hw.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420
""")


def test_protection_page_sysrq_writeback_disk_and_services():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    assert ".lsg-service-pill" not in css

    run_gtk("""
from lsg.ui.pages import ProtectionPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_pills(root):
    return [w for w in walk(root) if w.has_css_class('lsg-pill') and w.get_visible()]

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

pr = ProtectionPage()

# No cards or service pills anywhere on Protection
assert not any(
    w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated') or w.has_css_class('lsg-service-pill')
    for w in walk(pr.root)
)
init_texts = visible_texts(pr.root)
assert 'Kernel & filesystem protection' not in init_texts
assert 'Emergency keys (SysRq)' in init_texts
assert 'Disk write safety' in init_texts
assert 'Services' in init_texts

# 1. Target met, healthy writeback & shared disk, normal & inactive services
pr.update({
    'daemon_up': True,
    'audit': {
        'sysrq': {
            'value': 244,
            'target': 244,
            'target_met': True,
            'reisub_ready': True,
            'flags': ['keyboard(R)', 'sync(S)', 'remount-ro(U)', 'signal(E/I)', 'reboot(B/O)'],
            'persistent_source': '/etc/sysctl.d/99-lsg-sysrq.conf (kernel.sysrq = 244)',
        },
        'writeback': {'dirty_expire_sec': 15.0, 'dirty_writeback_sec': 5.0},
        'ntfs_shared': {'mountpoint': '/mnt/shared', 'mounted': True, 'fstype': 'ntfs3', 'mode': 'rw', 'dirty_warning': False},
    },
    'readings': {
        'services.summary': {
            'status': 'OK',
            'value': {'ollama': 'inactive', 'docker': 'active', 'apache2': 'active'},
        },
    },
})

assert visible_pills(pr.root) == []
assert pr.sr_result_lbl.get_text() == 'Alt+PrtSc emergency keys are fully enabled'
assert pr.sr_val.val_lbl.get_text() == '244' and not pr.sr_val.dot.get_visible()
assert pr.sr_src.val_lbl.get_text() == '/etc/sysctl.d/99-lsg-sysrq.conf (kernel.sysrq = 244)'
assert pr.sr_src.val_lbl.has_css_class('lsg-mono') and not pr.sr_src.dot.get_visible()
actions_txt = pr.sr_actions.val_lbl.get_text()
assert 'Take the keyboard back (R)' in actions_txt and 'save disks (S)' in actions_txt and 'restart or power off (B, O)' in actions_txt
assert not pr.sr_actions.val_lbl.has_css_class('lsg-mono')
assert not pr.sr_fix_lbl.get_visible()

assert pr.wb_exp.val_lbl.get_text() == '15 s' and not pr.wb_exp.dot.get_visible()
assert pr.wb_fl.val_lbl.get_text() == '5 s' and not pr.wb_fl.dot.get_visible()
assert pr.ntfs_disk.val_lbl.get_text() == '/mnt/shared (ntfs3)' and not pr.ntfs_disk.dot.get_visible()
assert pr.ntfs_state.val_lbl.get_text() == 'Read-write, clean' and not pr.ntfs_state.dot.get_visible()
assert not pr.ntfs_warn_lbl.get_visible()

assert pr.svc_count.get_visible() and pr.svc_count.get_text() == '3 services'
assert list(pr._svc_widgets) == ['apache2', 'docker', 'ollama']
_, ap_name, ap_dot, ap_st = pr._svc_widgets['apache2']
assert ap_st.get_text() == 'active' and not ap_dot.get_visible()
assert not ap_name.has_css_class('lsg-muted') and not ap_st.has_css_class('lsg-muted')
assert not ap_st.has_css_class('lsg-status-ok') and not ap_st.has_css_class('lsg-pill')
_, ol_name, ol_dot, ol_st = pr._svc_widgets['ollama']
assert ol_st.get_text() == 'inactive' and not ol_dot.get_visible()
assert ol_name.has_css_class('lsg-muted') and ol_st.has_css_class('lsg-muted')

# In-place update when order does not change
row_docker_before = pr._svc_widgets['docker'][0]
pr.update({
    'daemon_up': True,
    'audit': {
        'sysrq': {'value': 176, 'target': 176, 'target_met': True, 'reisub_ready': False, 'flags': [], 'persistent_source': 'kernel default'},
        'writeback': {'dirty_expire_sec': 30, 'dirty_writeback_sec': 5},
        'ntfs_shared': {'mountpoint': '/mnt/shared', 'mounted': False},
    },
    'readings': {
        'services.summary': {
            'status': 'OK',
            'value': {'ollama': 'inactive', 'docker': 'inactive', 'apache2': 'active'},
        },
    },
})
assert pr._svc_widgets['docker'][0] is row_docker_before
assert pr._svc_widgets['docker'][3].get_text() == 'inactive'
assert pr.sr_result_lbl.get_text() == 'Alt+PrtSc emergency keys match the configured target (176)'
assert not pr.sr_pill.get_visible() and not pr.sr_fix_lbl.get_visible()
assert pr.sr_src.val_lbl.get_text() == 'Kernel default'
assert 'Save disks (S)' in pr.sr_actions.val_lbl.get_text()
assert pr.ntfs_disk.val_lbl.get_text() == '/mnt/shared'
assert pr.ntfs_state.val_lbl.get_text() == 'Not mounted' and pr.ntfs_state.val_lbl.has_css_class('lsg-status-unavailable')

# 2. Target not met, unknown writeback values, dirty/read-only NTFS, failed service sorted first
long_svc = 'systemd-networkd-wait-online@' + 'a' * 40 + '.service'
pr.update({
    'daemon_up': True,
    'audit': {
        'sysrq': {
            'value': 176,
            'target': 244,
            'target_met': False,
            'reisub_ready': False,
            'flags': ['sync(S)', 'remount-ro(U)', 'reboot(B/O)'],
            'persistent_source': 'kernel default',
        },
        'writeback': {'dirty_expire_sec': None, 'dirty_writeback_sec': '?'},
        'ntfs_shared': {
            'mountpoint': '/mnt/shared/' + 'long/' * 20,
            'mounted': True,
            'fstype': 'ntfs3',
            'mode': 'rw',
            'dirty_warning': True,
        },
    },
    'readings': {
        'services.summary': {
            'status': 'OK',
            'value': {'docker': 'active', 'nginx': 'failed', 'ollama': 'inactive', long_svc: 'active'},
        },
    },
})

assert pr.sr_pill.get_visible() and pr.sr_pill.has_css_class('lsg-pill-warn')
assert pr.sr_result_lbl.get_text() == 'Some emergency keys are turned off: current value 176, wanted 244'
assert pr.sr_val.val_lbl.get_text() == '176' and pr.sr_val.dot.get_visible() and pr.sr_val.dot.has_css_class('lsg-dot-warn')
assert pr.sr_val.val_lbl.has_css_class('lsg-status-warn')
assert pr.sr_fix_lbl.get_visible() and 'kernel.sysrq = 244' in pr.sr_fix_lbl.get_text() and 'sysctl.d' in pr.sr_fix_lbl.get_text()

assert pr.wb_exp.val_lbl.get_text() == '—' and pr.wb_exp.val_lbl.has_css_class('lsg-status-unavailable') and not pr.wb_exp.dot.get_visible()
assert pr.wb_fl.val_lbl.get_text() == '—' and pr.wb_fl.val_lbl.has_css_class('lsg-status-unavailable') and not pr.wb_fl.dot.get_visible()

assert pr.ntfs_pill.get_visible() and pr.ntfs_pill.has_css_class('lsg-pill-warn')
assert pr.ntfs_state.dot.get_visible() and pr.ntfs_state.dot.has_css_class('lsg-dot-warn')
assert pr.ntfs_warn_lbl.get_visible() and pr.ntfs_warn_lbl.has_css_class('lsg-status-warn')
assert 'dirty' in pr.ntfs_warn_lbl.get_text().lower()

assert list(pr._svc_widgets) == ['nginx', 'docker', 'ollama', long_svc]
ng_row, ng_name, ng_dot, ng_st = pr._svc_widgets['nginx']
assert ng_st.get_text() == 'failed' and ng_st.has_css_class('lsg-status-crit')
assert ng_dot.get_visible() and ng_dot.has_css_class('lsg-dot-crit')
assert not ng_name.has_css_class('lsg-muted')
assert pr._svc_widgets[long_svc][1].get_tooltip_text() == long_svc
assert pr.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420

# Transitioning docker -> failed reorders problems first
pr.update({
    'daemon_up': True,
    'audit': {'sysrq': {'value': 244, 'target': 244, 'target_met': True, 'reisub_ready': True}, 'writeback': {}, 'ntfs_shared': {}},
    'readings': {'services.summary': {'status': 'OK', 'value': {'docker': 'failed', 'nginx': 'active', 'ollama': 'inactive'}}},
})
assert list(pr._svc_widgets) == ['docker', 'nginx', 'ollama']
assert pr._svc_widgets['docker'][3].get_text() == 'failed' and pr._svc_widgets['docker'][2].get_visible()

# Read-only NTFS -> CRIT
pr.update({
    'daemon_up': True,
    'audit': {
        'sysrq': {'value': 0, 'target': 244, 'target_met': False, 'flags': ['disabled']},
        'writeback': {},
        'ntfs_shared': {'mountpoint': '/mnt/shared', 'mounted': True, 'fstype': 'ntfs3', 'mode': 'ro', 'dirty_warning': False},
    },
    'readings': {'services.summary': {'status': 'OK', 'value': {'docker': 'active'}}},
})
assert pr.sr_actions.val_lbl.get_text() == 'None (all disabled)'
assert pr.ntfs_pill.get_visible() and pr.ntfs_pill.has_css_class('lsg-pill-crit')
assert pr.ntfs_state.val_lbl.get_text() == 'Read-only' and pr.ntfs_state.dot.has_css_class('lsg-dot-crit')
assert pr.ntfs_warn_lbl.get_visible() and pr.ntfs_warn_lbl.has_css_class('lsg-status-crit')
assert 'read-only' in pr.ntfs_warn_lbl.get_text().lower()

# 3. Empty service list (online, offline, and error)
pr.update({'daemon_up': True, 'audit': {}, 'readings': {'services.summary': {'status': 'OK', 'value': {}}}})
assert not pr.svc_count.get_visible()
assert visible_texts(pr.svc_box) == ['No services reported yet']
assert visible_pills(pr.root) == []

pr.update({'daemon_up': False, 'audit': {}, 'readings': {}})
assert not pr.svc_count.get_visible()
assert visible_texts(pr.svc_box) == ['No services reported yet']
assert visible_pills(pr.root) == []

pr.update({'daemon_up': True, 'audit': {'sysrq': {'value': None, 'error': 'denied'}}, 'readings': {'services.summary': {'status': 'ERROR', 'value': {}, 'reason': 'systemctl failed'}}})
assert 'systemctl failed' in visible_texts(pr.svc_box)[0]
assert pr.sr_pill.get_visible() and pr.sr_pill.has_css_class('lsg-pill-warn')
""")


def test_workloads_page_sections_rows_empty_and_protected():
    css = resources.files("lsg.ui").joinpath("default.css").read_text()
    assert ".lsg-badge" not in css

    run_gtk("""
from lsg.ui.pages import WorkloadsPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def visible_pills(root):
    return [w for w in walk(root) if w.has_css_class('lsg-pill') and w.get_visible()]

def card_widgets(root):
    return [w for w in walk(root) if w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated')]

opened = []
wk = WorkloadsPage(
    lambda *_: None,
    lambda *_: (True, ''),
    lambda *_: (True, ''),
    on_open_settings=lambda: opened.append(True),
)

# Empty / offline / unavailable state
wk.update({
    'daemon_up': False,
    'readings': {},
    'workloads': {'ollama_models': [], 'docker': {'available': False, 'reason': 'inactive'}, 'vms': {'available': False}},
    'action_refusals': {'signal': 'Observe-Only Mode is on', 'unload': 'Observe-Only Mode is on'},
}, lambda *_: {'tag': 'GPU', 'protected': False})

assert card_widgets(wk.root) == [wk.notice]
assert visible_pills(wk.root) == []
texts = visible_texts(wk.root)
for heading in ('Loaded AI models (Ollama)', 'Programs using the GPU', 'Containers', 'Virtual machines'):
    assert heading in texts
assert 'Containers & virtual machines' not in texts
assert 'Open Settings' in [w.get_label() for w in walk(wk.notice) if isinstance(w, Gtk.Button)]
assert 'No models are loaded' in texts
assert 'No GPU process readings yet' in texts
assert not any('background service is not running' in t.lower() for t in texts)
assert 'Docker is not running' in texts
assert 'libvirt is not running' in texts
assert not any('·' in t for t in texts)
assert not any(c.get_visible() for c in (wk.ollama_count, wk.gpu_count, wk.docker_count, wk.vm_count))

# Online with empty lists -> Nothing is using the GPU / No containers are running / No VMs
wk.update({
    'daemon_up': True,
    'readings': {'gpu.processes': {'status': 'OK', 'value': []}},
    'workloads': {'ollama_models': [], 'docker': {'available': True, 'containers': []}, 'vms': {'available': True, 'vms': []}},
    'action_refusals': {'signal': None, 'unload': None},
}, lambda *_: {'tag': 'GPU', 'protected': False})
assert not wk.notice.get_visible()
assert visible_texts(wk.gpu_box) == ['Nothing is using the GPU']
assert visible_texts(wk.docker_box) == ['No containers are running']
assert visible_texts(wk.vm_box) == ['No virtual machines are defined']

# GPU asleep transitions cleanly even when processes stayed []
wk.update({
    'daemon_up': True,
    'readings': {'gpu.temp_c': {'status': 'SUSPENDED', 'value': None}, 'gpu.processes': {'status': 'OK', 'value': []}},
    'workloads': {'ollama_models': [], 'docker': {'available': True, 'containers': []}, 'vms': {'available': True, 'vms': []}},
    'action_refusals': {'signal': None, 'unload': None},
}, lambda *_: {'tag': 'GPU', 'protected': False})
assert visible_texts(wk.gpu_box) == ['The GPU is asleep']
assert not wk.gpu_count.get_visible()

# Populated rows: Ollama, GPU programs (protected vs non-protected), Docker status, VMs
long_name = '/opt/models/' + 'x' * 200 + '/run.py'
wk.update({
    'daemon_up': True,
    'readings': {
        'gpu.vram_total_mib': {'status': 'OK', 'value': 6144},
        'gpu.processes': {'status': 'OK', 'value': [
            {'pid': 4120, 'name': '/usr/lib/xorg/Xorg', 'type': 'G', 'mib': 220},
            {'pid': 4121, 'name': long_name, 'type': 'C', 'mib': 3100},
        ]},
    },
    'workloads': {
        'ollama_models': [
            {'name': 'qwen2.5-coder:7b', 'vram_mib': 3100},
            {'name': 'nomic-embed-text:latest', 'vram_mib': 400},
        ],
        'docker': {'available': True, 'containers': [
            {'id': '1', 'name': 'pg-dev', 'image': 'postgres:17-alpine', 'status': 'Up 3 hours (healthy)'},
            {'id': '2', 'name': 'worker', 'image': 'app:latest', 'status': 'Up 2 minutes (unhealthy)'},
            {'id': '3', 'name': 'cache', 'image': 'redis:7', 'status': 'Restarting (1) 3 seconds ago'},
            {'id': '4', 'name': 'broken', 'image': 'job:1', 'status': 'Dead'},
        ]},
        'vms': {'available': True, 'vms': ['win11-dev', 'ubuntu-test']},
    },
    'action_refusals': {'signal': None, 'unload': None},
}, lambda pid, name, ptype: {'tag': 'Graphics' if pid == 4120 else 'LLM', 'protected': pid == 4120})

assert card_widgets(wk.root) == [wk.notice]
assert visible_pills(wk.root) == []
pop_texts = visible_texts(wk.root)
assert not any('·' in t for t in pop_texts)
assert wk.ollama_count.get_visible() and wk.ollama_count.get_text() == '2 models'
assert wk.gpu_count.get_visible() and wk.gpu_count.get_text() == '2 programs'
assert wk.docker_count.get_visible() and wk.docker_count.get_text() == '4 running'
assert wk.vm_count.get_visible() and wk.vm_count.get_text() == '2 defined'

# Row separators sit between rows, never after the last row
for box in (wk.ollama_box, wk.gpu_box, wk.docker_box, wk.vm_box):
    kids = []
    ch = box.get_first_child()
    while ch is not None:
        kids.append(ch)
        ch = ch.get_next_sibling()
    assert len(kids) >= 2
    assert all(k.has_css_class('lsg-row-sep') for k in kids[:-1])
    assert not kids[-1].has_css_class('lsg-row-sep')

# Protected row has plain muted Protected text with explanatory tooltip and no Stop/Kill buttons
gpu_rows = [wk.gpu_box.get_first_child(), wk.gpu_box.get_first_child().get_next_sibling()]
xorg_texts = visible_texts(gpu_rows[0])
assert xorg_texts == ['/usr/lib/xorg/Xorg', 'PID 4120', '220 MiB', 'Graphics', 'Protected']
assert not [w for w in walk(gpu_rows[0]) if isinstance(w, Gtk.Button)]
prot_lbl = next(w for w in walk(gpu_rows[0]) if isinstance(w, Gtk.Label) and w.get_text() == 'Protected')
assert prot_lbl.has_css_class('lsg-muted') and not prot_lbl.has_css_class('lsg-pill')
assert 'session' in (prot_lbl.get_tooltip_text() or '').lower()

# Non-protected GPU row keeps tooltip on full name, plain muted tag, and Stop/Kill buttons
long_lbl = next(w for w in walk(gpu_rows[1]) if isinstance(w, Gtk.Label) and w.get_text() == long_name)
assert long_lbl.get_tooltip_text() == long_name
assert [w.get_label() for w in walk(gpu_rows[1]) if isinstance(w, Gtk.Button)] == ['Stop', 'Kill']
llm_lbl = next(w for w in walk(gpu_rows[1]) if isinstance(w, Gtk.Label) and w.get_text() == 'LLM')
assert llm_lbl.has_css_class('lsg-muted') and not llm_lbl.has_css_class('lsg-badge')

# Container status colouring: plain for healthy, warn for unhealthy/restarting, crit for dead
dk_labels = {w.get_text(): w for w in walk(wk.docker_box) if isinstance(w, Gtk.Label)}
st_ok = dk_labels['Up 3 hours (healthy)']
assert not any(st_ok.has_css_class(c) for c in ('lsg-status-ok', 'lsg-status-warn', 'lsg-status-crit', 'lsg-pill'))
assert dk_labels['Up 2 minutes (unhealthy)'].has_css_class('lsg-status-warn')
assert dk_labels['Restarting (1) 3 seconds ago'].has_css_class('lsg-status-warn')
assert dk_labels['Dead'].has_css_class('lsg-status-crit')

assert wk.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420
""")


def test_recovery_page_shutdown_states_keys_and_sysrq():
    run_gtk("""
from unittest.mock import patch
from lsg.ui.pages import RecoveryPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def visible_pills(root):
    return [w for w in walk(root) if w.has_css_class('lsg-pill') and w.get_visible()]

inspected = []
rc = RecoveryPage(on_inspect_boot=inspected.append)

# No cards on Recovery
assert not any(w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated') for w in walk(rc.root))

# 1. Normal shutdown and SysRq allowed
rc.update({
    'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871',
    'recovery': None,
    'audit': {'sysrq': {'value': 244, 'target': 244, 'reisub_ready': True}},
})

assert visible_pills(rc.root) == []
texts = visible_texts(rc.root)
assert 'Last shutdown' in texts
assert 'Emergency restart keys' in texts
assert 'The last session ended normally' in texts
assert not any(rc.shutdown_lbl.has_css_class(c) for c in ('lsg-status-warn', 'lsg-status-crit'))
assert rc.boot_row.val_lbl.get_text() == '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871'
assert rc.boot_row.val_lbl.has_css_class('lsg-mono')
assert rc.boot_row.val_lbl.get_selectable() is True
assert not rc.boot_row.has_css_class('lsg-row-sep')
assert not rc.prev_boot_row.get_visible()
assert not rc.prev_svcs_row.get_visible()
assert rc.btn_inspect_boot.get_label() == 'Show processes from this boot'
assert rc.btn_inspect_boot.get_sensitive() is True
assert rc.btn_inspect_prev_boot.get_label() == 'Show processes from the previous boot'
assert not rc.btn_inspect_prev_boot.get_visible()
assert not any('→' in b.get_label() for b in walk(rc.root) if isinstance(b, Gtk.Button) and b.get_label())
assert not rc.reisub_warn_lbl.get_visible()

keycaps = [(w.get_text(), w.get_next_sibling().get_text()) for w in walk(rc.root) if isinstance(w, Gtk.Label) and w.has_css_class('lsg-keycap')]
assert keycaps == [
    ('R', 'Take the keyboard back'),
    ('E', 'Ask programs to quit'),
    ('I', 'Force programs to quit'),
    ('S', 'Save disks'),
    ('U', 'Make disks read-only'),
    ('B', 'Restart'),
]
assert any('5 seconds between E and I' in t for t in texts)

rc.btn_inspect_boot.emit('clicked')
assert inspected == ['3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871']

# Empty / no SysRq audit yet keeps warn line hidden
rc.update({'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'recovery': None, 'audit': {}})
assert not rc.reisub_warn_lbl.get_visible()

# 2. Unclean shutdown and SysRq restricted
rc.update({
    'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871',
    'recovery': {
        'detected_at': '2026-12-20T09:14:03+00:00',
        'previous_boot_id': 'b81c9d77-1111-4f0e-8d0a-61d7c2a9b871',
        'previous_services': {'ollama': 'active', 'docker': 'active', 'nginx': 'failed'},
    },
    'audit': {'sysrq': {'value': 176, 'target': 244, 'reisub_ready': False}},
})

assert rc.rec_pill.get_visible() and rc.rec_pill.has_css_class('lsg-pill-warn')
assert rc.shutdown_lbl.get_text().startswith('The last session ended without a clean shutdown, detected ')
assert rc.shutdown_lbl.has_css_class('lsg-status-warn')
assert rc.prev_boot_row.get_visible()
assert rc.prev_boot_row.val_lbl.get_text() == 'b81c9d77-1111-4f0e-8d0a-61d7c2a9b871'
assert rc.prev_boot_row.val_lbl.has_css_class('lsg-mono')
assert rc.prev_boot_row.val_lbl.get_selectable() is True
assert rc.prev_svcs_row.get_visible()
svcs_text = rc.prev_svcs_row.val_lbl.get_text()
assert svcs_text == 'nginx (failed), docker (active), ollama (active)' and '=' not in svcs_text
assert rc.boot_row.has_css_class('lsg-row-sep')
assert rc.prev_boot_row.has_css_class('lsg-row-sep')
assert not rc.prev_svcs_row.has_css_class('lsg-row-sep')
assert rc.btn_inspect_prev_boot.get_visible()
rc.btn_inspect_prev_boot.emit('clicked')
assert inspected[-1] == 'b81c9d77-1111-4f0e-8d0a-61d7c2a9b871'

assert rc.reisub_warn_lbl.get_visible()
assert rc.reisub_warn_lbl.has_css_class('lsg-status-warn')
assert '176' in rc.reisub_warn_lbl.get_text() and '244' in rc.reisub_warn_lbl.get_text()

# Unclean shutdown without previous services hides services row and removes sep from prev_boot_row
rc.update({
    'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871',
    'recovery': {'detected_at': '2026-12-20T09:14:03+00:00', 'previous_boot_id': 'prev-1'},
    'audit': {'sysrq': {'value': 0, 'reisub_ready': False}},
})
assert rc.prev_boot_row.get_visible() and not rc.prev_boot_row.has_css_class('lsg-row-sep')
assert not rc.prev_svcs_row.get_visible()
assert rc.reisub_warn_lbl.get_visible() and '0' in rc.reisub_warn_lbl.get_text()

# Unknown boot_id disables inspecting this boot
with patch('lsg.ui.pages.read_boot_id', return_value='unknown'):
    rc.update({'recovery': None, 'audit': {}})
assert rc.boot_row.val_lbl.get_text() == '—'
assert not rc.btn_inspect_boot.get_sensitive()

assert rc.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420
""")


def test_events_page_categories_counts_truncation_empty_and_uniform_rows():
    run_gtk("""
gi.require_version('Graphene', '1.0')
from gi.repository import GLib, Graphene
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.pages import EventsPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def children_of(box):
    out = []
    c = box.get_first_child()
    while c is not None:
        out.append(c)
        c = c.get_next_sibling()
    return out

app = LsgDashboardApp()
app._load_css()

exported = []
ev = EventsPage(lambda: exported.append(True))

# No cards on Events
assert not any(w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated') for w in walk(ev.root))

# Header controls: section title, count label, sentence-case filter buttons, Export report tooltip
assert 'Events' in visible_texts(ev.root)
assert ev.count_lbl.get_text() == '0 events'
assert [b.get_label() for b in ev._filter_btns.values()] == ['All', 'Info', 'Warning', 'Critical']
btn_exp = next(w for w in walk(ev.root) if isinstance(w, Gtk.Button) and w.get_label() == 'Export report')
assert 'lsg-diagnostic-report.json' in (btn_exp.get_tooltip_text() or '')
btn_exp.emit('clicked')
assert exported == [True]

# Empty states by filter
assert not ev.col_hdr.get_visible()
assert visible_texts(ev.rows_box) == ['No events yet']
for key, expected in (('INFO', 'No info events'), ('WARN', 'No warning events'), ('CRITICAL', 'No critical events')):
    ev._set_filter(key)
    assert visible_texts(ev.rows_box) == [expected]
ev._set_filter('ALL')

# Category formatting and normal font on category and message
sample = [
    {'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'WARN', 'category': 'gpu_wake', 'message': 'OK'},
    {'id': 2, 'ts': '2026-12-20T09:01:00+00:00', 'severity': 'INFO', 'category': 'gpu_sleep', 'message': 'Asleep'},
    {'id': 3, 'ts': '2026-12-20T09:02:00+00:00', 'severity': 'INFO', 'category': 'daemon', 'message': 'Service started'},
    {'id': 4, 'ts': '2026-12-20T09:03:00+00:00', 'severity': 'WARN', 'category': 'threshold', 'message': 'High temp'},
    {'id': 5, 'ts': '2026-12-20T09:04:00+00:00', 'severity': 'INFO', 'category': 'recovery', 'message': 'Session checked'},
    {'id': 6, 'ts': '2026-12-20T09:05:00+00:00', 'severity': 'CRITICAL', 'category': 'filesystem_capacity_monitor', 'message': 'CPU temperature critical: 101.5°C exceeded 100.0°C sustained limit'},
]
ev.update({'events': sample})
assert ev.count_lbl.get_text() == '6 events'
assert ev.col_hdr.get_visible()
assert not ev.trunc_lbl.get_visible()

rows = children_of(ev.rows_box)
assert len(rows) == 6
assert all(r.has_css_class('lsg-row-sep') for r in rows[:-1])
assert not rows[-1].has_css_class('lsg-row-sep')

cats_found = []
for r in rows:
    ts_lbl, _sev_box, cat_lbl, msg_lbl = children_of(r)
    assert ts_lbl.has_css_class('lsg-num') and ts_lbl.has_css_class('lsg-muted') and not ts_lbl.has_css_class('lsg-mono-muted')
    assert not cat_lbl.has_css_class('lsg-mono') and not msg_lbl.has_css_class('lsg-mono')
    cats_found.append(cat_lbl.get_text())
assert cats_found == ['GPU wake', 'GPU sleep', 'Service', 'Limit', 'Recovery', 'Filesystem capacity monitor']

# Filter empty message when other events exist, and 1-event singular count
ev._set_filter('CRITICAL')
assert ev.count_lbl.get_text() == '1 event'
ev.update({'events': sample[:5]})
assert ev.count_lbl.get_text() == '0 events'
assert not ev.col_hdr.get_visible()
assert visible_texts(ev.rows_box) == ['No critical events']
ev._set_filter('ALL')

# Truncation line beyond 60 events (both All and filtered)
many = [
    {'id': i, 'ts': '2026-12-20T09:00:00+00:00', 'severity': 'CRITICAL' if i < 65 else 'INFO', 'category': 'daemon', 'message': f'Event {i}'}
    for i in range(120)
]
ev.update({'events': many})
assert ev.count_lbl.get_text() == '120 events'
assert len(children_of(ev.rows_box)) == 60
assert ev.trunc_lbl.get_visible() and ev.trunc_lbl.get_text() == 'Showing the latest 60 of 120'

ev._set_filter('CRITICAL')
assert ev.count_lbl.get_text() == '65 events'
assert len(children_of(ev.rows_box)) == 60
assert ev.trunc_lbl.get_visible() and ev.trunc_lbl.get_text() == 'Showing the latest 60 of 65'

# Uniform row arrangement at medium (768px window -> ~500px content) and wide (1440px -> ~1150px)
ev._set_filter('ALL')
ev.update({'events': [sample[0], sample[5]]})

def pump():
    ctx = GLib.MainContext.default()
    for _ in range(8):
        while ctx.pending():
            ctx.iteration(False)

def coords(row):
    ts, _sev, cat, msg = children_of(row)
    p_ts = ts.compute_point(row, Graphene.Point().init(0, 0))[1]
    p_cat = cat.compute_point(row, Graphene.Point().init(0, 0))[1]
    p_msg = msg.compute_point(row, Graphene.Point().init(0, 0))[1]
    return p_ts, p_cat, p_msg

win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_child(ev.root)
win.set_default_size(1100, 400)
win.present()
pump()
row_short, row_long = children_of(ev.rows_box)
hdr_ts, hdr_cat, hdr_msg = coords(ev.col_hdr)
s_ts, s_cat, s_msg = coords(row_short)
l_ts, l_cat, l_msg = coords(row_long)
assert hdr_msg.x > hdr_cat.x and hdr_msg.y == hdr_ts.y
assert s_msg.x > s_cat.x and abs(s_msg.x - l_msg.x) < 1.0 and abs(s_msg.y - s_ts.y) < 10 and abs(l_msg.y - l_ts.y) < 10
win.set_child(None)
win.destroy()

win2 = Gtk.Window()
win2.add_css_class('lsg-window')
win2.set_child(ev.root)
win2.set_default_size(500, 400)
win2.present()
pump()
hdr_ts, hdr_cat, hdr_msg = coords(ev.col_hdr)
s_ts, s_cat, s_msg = coords(row_short)
l_ts, l_cat, l_msg = coords(row_long)
assert hdr_msg.x == 0 and hdr_msg.y > hdr_ts.y
assert s_msg.x == 0 and s_msg.y > s_ts.y
assert l_msg.x == 0 and l_msg.y > l_ts.y
win2.set_child(None)
win2.destroy()

assert ev.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 420
""")


def test_inspector_live_sections_columns_words_and_persistence():
    run_gtk("""
from unittest.mock import patch
gi.require_version('Graphene', '1.0')
from gi.repository import Gio, GLib, Graphene
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def card_widgets(root):
    return [w for w in walk(root) if w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated')]

ins = InspectorPage(inspect_fn=lambda pid: {'ok': False, 'pid': pid, 'error': 'none'}, query_fn=lambda *_: {'ok': True})

# Header and initial detail state
assert ins.btn_mode_live.get_label() == 'Live'
assert ins.btn_mode_history.get_label() == 'History (90 days)'
assert ins.search_entry.get_placeholder_text() == 'Search by name, PID or command'
assert ins.drawer_title.get_text() == 'Process details'
assert ins.drawer_status.get_text() == 'Select a process to see its details'

# Only detail_card is a box in live view; no inner drawer-section boxes
assert card_widgets(ins._live_box) == [ins.detail_card]
assert not any(w.has_css_class('lsg-drawer-section') for w in walk(ins._live_box))

# Calm online state
ins.update({'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [], 'gpu_wake_events': [], 'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'scheduler': {'procs_running': 1, 'ctxt_per_sec': 40.0}, 'cpus': [{'cpu_id': 0, 'runnable_threads': 0}], 'runnable_top': [], 'processes': []}})
texts_calm = visible_texts(ins._live_box)
assert 'The GPU has stayed asleep' in texts_calm
assert not ins.wake_pill.get_visible()
assert not ins.proc_col_hdr.get_visible()

# Populated live state
procs = [
    {'pid': 1000 + i, 'state': 'Z' if i == 3 else ('R' if i % 5 == 0 else 'S'), 'comm': f'worker-{i}', 'threads': 1 + i, 'rss_kib': 900000 if i == 0 else 10240 * (i + 1), 'cpu_id': i % 16, 'cmdline': f'/usr/bin/worker-{i} --run'}
    for i in range(40)
]
cpus = [{'cpu_id': i, 'runnable_threads': (3 if i == 3 else (1 if i == 0 else 0))} for i in range(16)]
ev_wake = {'id': 1, 'ts': '2026-12-20T09:00:00+00:00', 'category': 'gpu_wake', 'severity': 'WARN', 'data': {'started_at': '2026-12-20T09:00:00+00:00', 'culprits': [{'pid': 4411, 'comm': 'nvidia-smi', 'cmdline': 'nvidia-smi -q'}]}}
ev_sleep = {'id': 2, 'ts': '2026-12-20T09:00:12+00:00', 'category': 'gpu_sleep', 'data': {'started_at': '2026-12-20T09:00:00+00:00', 'active_duration_sec': 12.0}}
data = {
    'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'],
    'events': [ev_sleep, ev_wake], 'gpu_wake_events': [ev_wake],
    'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'scheduler': {'procs_running': 3, 'ctxt_per_sec': 18234.4}, 'cpus': cpus, 'runnable_top': [{'comm': 'firefox', 'tid': 4411, 'cpu_id': 3}], 'processes': procs},
}
ins.update(data)

texts = visible_texts(ins.root)
for expected in ('Processes', 'Running now', 'Recent GPU wake-ups', 'Running processes 3', 'Context switches 18234 per second', 'Threads waiting for a CPU 4', '40 processes', '1 wake-up', '879 MiB', 'Stuck (zombie)'):
    assert expected in texts, expected

# No procfs captions visible in Running now, GPU wake-ups, Processes, or Process details headers
assert not any(t.startswith('/proc/') or t.startswith('/sys/') for t in texts)
# No warning/crit pills or colours in GPU wake-ups
assert not any(w.has_css_class('lsg-pill') and w.get_visible() for w in walk(ins._live_box))
assert not any(w.has_css_class('lsg-status-warn') or w.has_css_class('lsg-status-crit') for w in walk(ins.wake_box))

# Detail pane labels in words
ins.render_inspect_payload({
    'ok': True, 'pid': 1000, 'source': '/proc/1000',
    'identity': {'pid': 1000, 'ppid': 1, 'uid': 1000, 'comm': 'firefox', 'exe': '/usr/bin/firefox', 'cmdline': '/usr/bin/firefox', 'cgroup': '0::/user.slice'},
    'scheduler': {'state': 'R', 'wchan': '0', 'last_cpu': 3, 'num_threads': 4, 'nice': 0, 'voluntary_ctxt_switches': 12, 'nonvoluntary_ctxt_switches': 3},
    'memory': {'rss_kib': 900000, 'pss_kib': 500000, 'swap_kib': 0, 'vsize_kib': 2048000},
    'io': {'rchar': 1024, 'wchar': 2048, 'read_bytes': 4096, 'write_bytes': 8192},
    'fds': {'count': 1, 'sample': [{'fd': '0', 'target': '/dev/null'}]},
    'threads': [{'tid': 1000, 'comm': 'firefox', 'state': 'R', 'cpu_id': 3}],
})
assert ins.drawer_status.get_text() == 'firefox, PID 1000'
detail_texts = visible_texts(ins.detail_card)
for lbl in (
    'PID, parent, user', 'Name', 'Program file', 'Command line', 'Control group',
    'State, waiting on', 'Last CPU, threads, priority', 'Context switches (voluntary, forced)',
    'Memory in use (RSS), fair share (PSS)', 'Swap, address space',
    'Data read, written (all)', 'Data read, written (disk)',
):
    assert lbl in detail_texts, lbl

# Aligned columns at 1440px and uniform two-line wrap at 437px; selection, search, scroll survive updates
app = LsgDashboardApp()
app._load_css()
def pump():
    ctx = GLib.MainContext.default()
    for _ in range(10):
        while ctx.pending():
            ctx.iteration(False)

win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_default_size(1440, 900)
win.set_child(ins.root)
win.present()
pump()

hdr_kids = []
c = ins.proc_col_hdr.get_first_child()
while c:
    hdr_kids.append(c)
    c = c.get_next_sibling()
first_btn = ins.proc_list_box.get_first_child()
row_top = first_btn.get_child().get_first_child()
row_kids = []
c = row_top.get_first_child()
while c:
    row_kids.append(c)
    c = c.get_next_sibling()
for hk, rk in zip(hdr_kids, row_kids):
    hp = hk.compute_point(ins.proc_col_hdr, Graphene.Point().init(0, 0))[1]
    rp = rk.compute_point(row_top, Graphene.Point().init(0, 0))[1]
    assert abs(hp.x - rp.x) < 1.5, (hk.get_text(), hp.x, rp.x)
    assert hp.y == 0 and rp.y == 0

ins.search_entry.set_text('worker-1')
ins._on_search_changed()
pump()
matched = list(ins._proc_buttons)
assert len(matched) == 11  # worker-1 and worker-10..19
with patch('lsg.ui.inspector.GLib.idle_add'):
    ins.select_pid(matched[5])
vadj = ins.proc_scroll.get_vadjustment()
vadj.set_value(120.0)
pump()
saved_v = vadj.get_value()
assert saved_v > 0.0

# Update with changed metrics (same PIDs) -> keeps selection, search, scroll, and button instance
btn_before = ins._proc_buttons[matched[5]]
data2 = {**data, 'deep': {**data['deep'], 'processes': [
    {**p, 'rss_kib': p['rss_kib'] + 2048} for p in procs
]}}
ins.update(data2)
pump()
assert ins.search_entry.get_text() == 'worker-1'
assert ins._selected_pid == matched[5]
assert ins._proc_buttons[matched[5]] is btn_before
assert btn_before.has_css_class('active')
assert abs(vadj.get_value() - saved_v) < 1.0

# Update with a new matching process added -> keeps selection, search, and scroll
procs3 = procs + [{'pid': 2099, 'state': 'S', 'comm': 'worker-1z', 'threads': 2, 'rss_kib': 50000, 'cpu_id': 1, 'cmdline': '/usr/bin/worker-1z'}]
data3 = {**data, 'deep': {**data['deep'], 'processes': procs3}}
ins.update(data3)
pump()
assert ins.search_entry.get_text() == 'worker-1'
assert ins._selected_pid == matched[5]
assert ins._proc_buttons[matched[5]].has_css_class('active')
assert abs(vadj.get_value() - saved_v) < 1.0

# Narrow 340px content area (corresponding to 437px window) switches header and rows uniformly to two lines
win.set_child(None)
win.destroy()

win2 = Gtk.Window()
win2.add_css_class('lsg-window')
win2.set_default_size(340, 900)
win2.set_child(ins.root)
win2.present()
pump()
hdr_y0 = hdr_kids[0].compute_point(ins.proc_col_hdr, Graphene.Point().init(0, 0))[1].y
hdr_y3 = hdr_kids[3].compute_point(ins.proc_col_hdr, Graphene.Point().init(0, 0))[1].y
assert hdr_y3 > hdr_y0
narrow_top = ins.proc_list_box.get_first_child().get_child().get_first_child()
narrow_kids = []
c = narrow_top.get_first_child()
while c:
    narrow_kids.append(c)
    c = c.get_next_sibling()
assert narrow_kids[3].compute_point(narrow_top, Graphene.Point().init(0, 0))[1].y > narrow_kids[0].compute_point(narrow_top, Graphene.Point().init(0, 0))[1].y
win2.set_child(None)
win2.destroy()

# Full dashboard window minimum width stays <= 437 with populated live processes
with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
    patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
):
    live_app = LsgDashboardApp()
    live_app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    def _check_win():
        live_app.page_inspector.update(data3)
        live_app._select_page('inspector')
        assert live_app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437
        live_app.win.close()
        live_app.quit()
        return False
    GLib.timeout_add(50, _check_win)
    assert live_app.run([]) == 0
""")


def test_inspector_history_layout_words_errors_and_dropdown_theme():
    run_gtk("""
from unittest.mock import patch
gi.require_version('Gsk', '4.0')
gi.require_version('Graphene', '1.0')
from gi.repository import Gio, GLib, Graphene, Gsk
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage, exit_status_badge
from lsg.ui.layouts import EventRow
from lsg.ui.palette import DARK

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def card_widgets(root):
    return [w for w in walk(root) if w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated')]

# Result wording helper covers running, 0, 1, 137, 139, unknown
assert exit_status_badge(None, None) == ('Still running', 'OK')
assert exit_status_badge(0, '2026-12-20T09:00:00+00:00') == ('Finished', 'OK')
assert exit_status_badge(1, '2026-12-20T09:00:00+00:00') == ('Failed (exit 1)', 'WARN')
assert exit_status_badge(137, '2026-12-20T09:00:00+00:00') == ('Killed (signal 9)', 'CRIT')
assert exit_status_badge(139, '2026-12-20T09:00:00+00:00') == ('Crashed (signal 11)', 'CRIT')
assert exit_status_badge(None, '2026-12-20T09:00:00+00:00') == ('—', 'UNAVAILABLE')
assert exit_status_badge('?', '2026-12-20T09:00:00+00:00') == ('—', 'UNAVAILABLE')

calls = []
ins = InspectorPage(query_fn=lambda cmd, extra=None: (calls.append((cmd, extra)), {'ok': True, 'boot_sessions': [], 'processes': []})[1])
ins.set_mode('history', notify=False, load_history=False)

# Only tl_card is a card box in history view; no inner drawer-section or wake-row boxes
assert card_widgets(ins._history_box) == [ins.tl_card]
assert not any(w.has_css_class('lsg-drawer-section') or w.has_css_class('lsg-wake-row') or w.has_css_class('lsg-lineage-pill') for w in walk(ins._history_box))

# Filter buttons say what they do in words
assert [ins.time_buttons[k].get_label() for k in ('1h', '24h', '7d', '30d', '90d')] == [
    'Last hour', 'Last 24 hours', 'Last 7 days', 'Last 30 days', 'Last 90 days'
]

# Process recorder offline notice in words + documented commands
ins.update({'daemon_up': True, 'procmon_connected': False, 'boot_id': 'boot-cur', 'deep': None, 'events': []})
assert ins.procmon_banner.get_visible() is True
banner_txt = ' '.join(visible_texts(ins.procmon_banner))
assert 'Process recorder is not running' in banner_txt
assert 'not being recorded' in banner_txt
assert 'make install-procmon' in banner_txt
assert 'sudo systemctl enable --now lsg-procmon.service' in banner_txt

# History rows across all result variants, comma-formatted second line, and no bullet chains
rows = [
    {'boot_id': 'b1', 'pid': 10, 'start_ticks': 1, 'comm': 'worker', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': None, 'exit_code': None, 'peak_rss_kib': 10240, 'cpu_user_ms': 1200, 'cpu_sys_ms': 0, 'io_read_bytes': 1024 * 1024, 'io_write_bytes': 2 * 1024 * 1024, 'cgroup_unit': 'app-gnome.scope', 'cmdline': '/usr/bin/worker'},
    {'boot_id': 'b1', 'pid': 11, 'start_ticks': 2, 'comm': 'ok_proc', 'started_at': '2026-12-20T09:01:00+00:00', 'ended_at': '2026-12-20T09:02:00+00:00', 'exit_code': 0, 'peak_rss_kib': 20480},
    {'boot_id': 'b1', 'pid': 12, 'start_ticks': 3, 'comm': 'fail_proc', 'started_at': '2026-12-20T09:02:00+00:00', 'ended_at': '2026-12-20T09:03:00+00:00', 'exit_code': 1, 'peak_rss_kib': 4096},
    {'boot_id': 'b1', 'pid': 13, 'start_ticks': 4, 'comm': 'kill_proc', 'started_at': '2026-12-20T09:03:00+00:00', 'ended_at': '2026-12-20T09:04:00+00:00', 'exit_code': 137, 'peak_rss_kib': 4096},
    {'boot_id': 'b1', 'pid': 14, 'start_ticks': 5, 'comm': 'crash_proc', 'started_at': '2026-12-20T09:04:00+00:00', 'ended_at': '2026-12-20T09:05:00+00:00', 'exit_code': 139, 'peak_rss_kib': 4096},
    {'boot_id': 'b1', 'pid': 15, 'start_ticks': 6, 'comm': 'unk_proc', 'started_at': '2026-12-20T09:05:00+00:00', 'ended_at': '2026-12-20T09:06:00+00:00', 'exit_code': None, 'peak_rss_kib': 4096},
]
ins.render_history_rows(rows)
texts = visible_texts(ins._history_box)
assert 'Past processes' in texts and '6 processes' in texts
assert not any('SQLite' in t or 'Netlink' in t or ' · ' in t for t in texts), texts
for w_txt in ('Still running', 'Finished', 'Failed (exit 1)', 'Killed (signal 9)', 'Crashed (signal 11)'):
    assert w_txt in texts, w_txt
assert 'CPU 1.2 s, read 1.00 MiB, wrote 2.00 MiB, app-gnome.scope' in texts
assert ins.hist_col_hdr.get_visible()

# Detail pane: title, lifetime sentence, live labels, ordinary buttons, EventRow events, and sample reason distinction
long_inst = {
    'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'pid': 14, 'start_ticks': 5, 'ppid': 1, 'uid': 1000,
    'comm': 'crash_proc', 'exe': '/usr/bin/crash_proc', 'cmdline': '/usr/bin/crash_proc --run',
    'cgroup_unit': 'app.scope', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': '2026-12-20T09:10:00+00:00',
    'exit_code': 139, 'peak_rss_kib': 16384, 'thread_peak': 3, 'cpu_user_ms': 1200, 'cpu_sys_ms': 200,
    'io_read_bytes': 1024, 'io_write_bytes': 2048,
}
ins.render_process_timeline({
    'ok': True, 'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'pid': 14, 'instance': long_inst,
    'parent': {'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'pid': 1, 'start_ticks': 1, 'comm': 'systemd'},
    'children': [{'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'pid': 99, 'start_ticks': 8, 'comm': 'helper', 'ended_at': '2026-12-20T09:01:00+00:00', 'exit_code': 137}],
    'samples': [],
    'overlapping_events': [{'id': 1, 'ts': '2026-12-20T09:02:00+00:00', 'severity': 'WARN', 'category': 'gpu_wake', 'message': 'Woke GPU'}],
})
tl_texts = visible_texts(ins.tl_card)
assert ins.tl_title.get_text() == 'crash_proc, PID 14'
assert ins.tl_exit_pill.get_text() == 'Crashed (signal 11)' and ins.tl_exit_pill.has_css_class('lsg-pill-crit')
assert 'Started ' in ins.tl_status.get_text() and 'ran for 10m 0s' in ins.tl_status.get_text()
for lbl in ('PID, parent, user', 'Name', 'Program file', 'Command line', 'Control group', 'Boot ID', 'Started, ended', 'Peak memory (RSS), threads', 'CPU time', 'Data read, written (disk)', 'Parent', 'Started by it', 'Events during its life'):
    assert lbl in tl_texts, lbl
p_btn = ins.tl_parent_box.get_first_child()
c_btn = ins.tl_children_flow.get_first_child().get_child()
for b in (p_btn, c_btn):
    assert isinstance(b, Gtk.Button) and b.has_css_class('lsg-btn')
    assert not b.has_css_class('lsg-lineage-pill')
    assert not any(ch in b.get_label() for ch in ('↑', '↓', '→', '·'))
# Long-lived steady process with 0 samples does not falsely claim it ended too quickly
assert 'ended before' not in ins.tl_chart_note.get_text().lower()
assert 'stayed steady' in ins.tl_chart._empty_text.lower()
# Events during its life use EventRow with formatted category
ev_row = ins.tl_events_box.get_first_child()
assert isinstance(ev_row, EventRow)
assert 'GPU wake' in visible_texts(ev_row)

# Short-lived process (< 120s) with 0 samples gets the short-lived explanation
short_inst = {**long_inst, 'pid': 20, 'ended_at': '2026-12-20T09:00:00.250000+00:00', 'exit_code': 0}
ins.render_process_timeline({'ok': True, 'boot_id': 'b1', 'pid': 20, 'instance': short_inst, 'children': [], 'samples': [], 'overlapping_events': []})
assert ins.tl_exit_pill.get_text() == 'Finished' and ins.tl_exit_pill.has_css_class('lsg-muted')
assert 'It ended before its use could be recorded' in ins.tl_chart_note.get_text()

# Still-running process with 0 samples does not claim it ended
run_inst = {**long_inst, 'pid': 21, 'ended_at': None, 'exit_code': None}
ins.render_process_timeline({'ok': True, 'boot_id': 'b1', 'pid': 21, 'instance': run_inst, 'children': [], 'samples': [], 'overlapping_events': []})
assert ins.tl_exit_pill.get_text() == 'Still running' and not ins.tl_exit_pill.has_css_class('lsg-muted')
assert 'ended before' not in ins.tl_chart_note.get_text().lower()

# Service errors show Retry where appropriate, and omit Retry for missing records
ins._last_hist_target = ('b1', 14, 5)
ins.render_process_timeline({'ok': False, 'pid': 14, 'error': 'process instance not found'})
assert not ins.tl_retry_btn.get_visible()
assert 'No saved details were found' in ins.tl_status.get_text()

ins._apply_timeline_result(ins._tl_seq, 14, None)
assert ins.tl_retry_btn.get_visible()
assert 'not running' in ins.tl_status.get_text()
with patch.object(ins, 'select_history_process') as m_sel:
    ins.tl_retry_btn.emit('clicked')
    m_sel.assert_called_once_with('b1', 14, 5)

ins._apply_process_history(ins._hist_seq, None)
retry_btns = [w for w in walk(ins.hist_list_box) if isinstance(w, Gtk.Button) and w.get_label() == 'Retry']
assert len(retry_btns) == 1
with patch.object(ins, 'refresh_history') as m_hist:
    retry_btns[0].emit('clicked')
    m_hist.assert_called_once_with(reload_boots=True)

# Boot dropdown popover renders dark background & readable text, and window min width stays <= 437 with rows & selected boot
app = LsgDashboardApp()
app._load_css()
def pump():
    ctx = GLib.MainContext.default()
    for _ in range(12):
        while ctx.pending():
            ctx.iteration(False)

ins.render_boot_sessions([
    {'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'started_at': '2026-12-20T09:00:00+00:00', 'kernel': '7.0.0-44-generic', 'process_count': 8123},
], preferred_boot_id='3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871')
ins.render_history_rows(rows)

win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_default_size(1440, 900)
win.set_child(ins.root)
win.present()
pump()

hdr_kids = []
c = ins.hist_col_hdr.get_first_child()
while c:
    hdr_kids.append(c)
    c = c.get_next_sibling()
first_row = ins.hist_list_box.get_first_child().get_child().get_first_child()
row_kids = []
c = first_row.get_first_child()
while c:
    row_kids.append(c)
    c = c.get_next_sibling()
for hk, rk in zip(hdr_kids, row_kids):
    hp = hk.compute_point(ins.hist_col_hdr, Graphene.Point().init(0, 0))[1]
    rp = rk.compute_point(first_row, Graphene.Point().init(0, 0))[1]
    assert abs(hp.x - rp.x) < 1.5, (hk.get_text(), hp.x, rp.x)
    assert hp.y == 0 and rp.y == 0

# Open boot dropdown popover and verify listview rows render dark surface and accent selection (not light-theme white)
import io
import time
import cairo
gi.require_version('Gdk', '4.0')
from gi.repository import Gdk
loop = GLib.MainLoop()
GLib.timeout_add(60, loop.quit)
loop.run()
pump()
ins.boot_dropdown.emit('activate')
popover = next(w for w in walk(ins.boot_dropdown) if isinstance(w, Gtk.Popover))
lv = next(w for w in walk(popover) if isinstance(w, Gtk.ListView))
deadline = time.monotonic() + 2.0
while time.monotonic() < deadline:
    GLib.timeout_add(40, loop.quit)
    loop.run()
    pump()
    r0 = lv.get_first_child()
    if popover.get_width() > 0 and r0 is not None and r0.get_width() > 0 and r0.get_height() > 0:
        break
r0 = lv.get_first_child()
r1 = r0.get_next_sibling() if r0 is not None else None
pw, ph = popover.get_width(), popover.get_height()
assert pw > 0 and ph > 0 and r0 is not None and r1 is not None
white = Gdk.RGBA()
white.parse('#FFFFFF')
snap = Gtk.Snapshot()
snap.append_color(white, Graphene.Rect().init(0, 0, pw, ph))
popover.snapshot_child(popover.get_first_child(), snap)
node = snap.to_node()
assert node is not None
ren = Gsk.CairoRenderer()
ren.realize(None)
tex = ren.render_texture(node, Graphene.Rect().init(0, 0, pw, ph))
png_bytes = tex.save_to_png_bytes().get_data()
ren.unrealize()
surf = cairo.ImageSurface.create_from_png(io.BytesIO(png_bytes))
surf.flush()
raw = bytes(surf.get_data())
st = surf.get_stride()
p0 = r0.compute_point(popover, Graphene.Point().init(r0.get_width() / 2.0, 2.0))[1]
p1 = r1.compute_point(popover, Graphene.Point().init(r1.get_width() / 2.0, 2.0))[1]
off0 = int(p0.y) * st + int(p0.x) * 4
off1 = int(p1.y) * st + int(p1.x) * 4
rgb0 = (raw[off0 + 2], raw[off0 + 1], raw[off0])
rgb1 = (raw[off1 + 2], raw[off1 + 1], raw[off1])
assert rgb0 == (0x12, 0x14, 0x1A), f'Expected dark unselected dropdown row, got {rgb0}'
assert rgb1 == (0x8C, 0x24, 0x34), f'Expected accent selected dropdown row, got {rgb1}'
popover.popdown()
pump()

win.set_child(None)
win.destroy()

with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
    patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
):
    live_app = LsgDashboardApp()
    live_app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    def _check_hist_win():
        live_app.page_inspector.set_mode('history', notify=False, load_history=False)
        live_app.page_inspector.render_boot_sessions([
            {'boot_id': '3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871', 'started_at': '2026-12-20T09:00:00+00:00', 'kernel': '7.0.0-44-generic-very-long-name', 'process_count': 8123},
        ], preferred_boot_id='3f0c1b52-9a7e-4f0e-8d0a-61d7c2a9b871')
        live_app.page_inspector.render_history_rows(rows)
        live_app._select_page('inspector')
        assert live_app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437
        live_app.win.close()
        live_app.quit()
        return False
    GLib.timeout_add(50, _check_hist_win)
    assert live_app.run([]) == 0
""")


def test_settings_groups_accessibility_buttons_and_validation(cfg, tmp_path):
    run_gtk(f"""
import copy
from pathlib import Path
gi.require_version('GLib', '2.0')
gi.require_version('Graphene', '1.0')
from gi.repository import GLib, Graphene
from lsg.common.config import load_config
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.pages import SettingsPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def pump():
    ctx = GLib.MainContext.default()
    for _ in range(12):
        while ctx.pending():
            ctx.iteration(False)

app = LsgDashboardApp()
app._load_css()
saved_calls = []
st = SettingsPage(load_config(), lambda new_cfg, msg: saved_calls.append((new_cfg, msg)))

sections = [w.get_text() for w in walk(st.root) if isinstance(w, Gtk.Label) and w.has_css_class('lsg-section')]
assert sections == [
    'Safety',
    'Notifications',
    'How often to check',
    'Temperature limits',
    'Memory limits',
]

cards = [w for w in walk(st.root) if w.has_css_class('lsg-card') or w.has_css_class('lsg-card-elevated')]
assert len(cards) == 5
for card in cards:
    rows = []
    c = card.get_first_child()
    while c:
        rows.append(c)
        c = c.get_next_sibling()
    assert len(rows) >= 2
    assert all(r.has_css_class('lsg-row-sep') for r in rows[:-1])
    assert not rows[-1].has_css_class('lsg-row-sep')

switches = [w for w in walk(st.root) if isinstance(w, Gtk.Switch)]
spins = [w for w in walk(st.root) if isinstance(w, Gtk.SpinButton)]
assert len(switches) == 4 and len(spins) == 12

mnemonic_targets = {{w.get_mnemonic_widget(): w for w in walk(st.root) if isinstance(w, Gtk.Label) and w.get_mnemonic_widget() is not None}}
for ctrl in switches + spins:
    assert Gtk.test_accessible_has_relation(ctrl, Gtk.AccessibleRelation.LABELLED_BY), ctrl
    assert ctrl in mnemonic_targets, ctrl

for ctrl in (
    st.sw_observe,
    st.sw_ollama_unload,
    st.sw_notify,
    st.sw_dry_run,
    st.sp_dwell,
    st.sp_cooldown,
    st.sp_sys_int,
    st.sp_gpu_int,
):
    assert Gtk.test_accessible_has_relation(ctrl, Gtk.AccessibleRelation.DESCRIBED_BY), ctrl

primary_btns = [w for w in walk(st.root) if isinstance(w, Gtk.Button) and w.has_css_class('lsg-btn-primary')]
assert primary_btns == [st.btn_save]
assert st.btn_save.get_label() == 'Save settings'
assert st.btn_undo.get_label() == 'Undo changes'
assert not st.btn_save.get_sensitive() and not st.btn_undo.get_sensitive()

# Buttons track unsaved edits and revert cleanly
orig_observe = st.sw_observe.get_active()
st.sw_observe.set_active(not orig_observe)
assert st.btn_save.get_sensitive() and st.btn_undo.get_sensitive()
st.sw_observe.set_active(orig_observe)
assert not st.btn_save.get_sensitive() and not st.btn_undo.get_sensitive()

st.sp_sys_int.set_value(12)
assert st.btn_save.get_sensitive() and st.btn_undo.get_sensitive()
st.btn_undo.emit('clicked')
assert st.sp_sys_int.get_value_as_int() == load_config()['polling']['system_interval_sec']
assert not st.btn_save.get_sensitive() and not st.btn_undo.get_sensitive()

# Limit conflict message appears before saving when warn >= crit for all four pairs
for warn_sp, crit_sp, msg_part in (
    (st.sp_cpu_warn, st.sp_cpu_crit, 'CPU critical'),
    (st.sp_gpu_warn, st.sp_gpu_crit, 'GPU critical'),
    (st.sp_vram_warn, st.sp_vram_crit, 'GPU VRAM critical'),
    (st.sp_mem_warn, st.sp_mem_crit, 'Memory critical'),
):
    old_w = warn_sp.get_value_as_int()
    c_val = crit_sp.get_value_as_int()
    warn_sp.set_value(c_val)
    assert Gtk.test_accessible_has_relation(warn_sp, Gtk.AccessibleRelation.ERROR_MESSAGE)
    row = warn_sp.get_parent().get_parent()
    row_texts = [w.get_text() for w in walk(row) if isinstance(w, Gtk.Label) and w.get_visible()]
    assert any(msg_part in t for t in row_texts), row_texts
    warn_sp.set_value(old_w)
    assert not Gtk.test_accessible_has_relation(warn_sp, Gtk.AccessibleRelation.ERROR_MESSAGE)

# Window sizing, left-alignment, click-on-label, validation focus, and save feedback
win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_default_size(1440, 900)
win.set_child(st.root)
win.present()
pump()

assert st.root.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437
from lsg.ui.layouts import text_px
assert st.content.get_width() <= round(54 * text_px(st.content)) + 5, st.content.get_width()
pt = st.content.compute_point(st.root, Graphene.Point().init(0, 0))[1]
assert abs(pt.x) < 1.0, pt.x

# Label click toggles switch and focuses spin button
obs_lbl = mnemonic_targets[st.sw_observe]
st._on_label_clicked(None, 1, 1.0, 1.0, st.sw_observe)
assert st.sw_observe.get_active() == (not orig_observe)
st.btn_undo.emit('clicked')

sys_lbl = mnemonic_targets[st.sp_sys_int]
st._on_label_clicked(None, 1, 1.0, 1.0, st.sp_sys_int)
assert win.get_focus() is not None and win.get_focus().is_ancestor(st.sp_sys_int)

# Validation error stays in words, names the setting, and focuses the offending control
st.sp_cpu_warn.set_value(st.sp_cpu_crit.get_value_as_int() + 3)
st.btn_save.emit('clicked')
pump()
assert st.feedback_lbl.get_visible()
err_txt = st.feedback_lbl.get_text()
assert 'CPU warning' in err_txt and 'CPU critical' in err_txt
assert 'ConfigError' not in err_txt and 'validate_config' not in err_txt
assert win.get_focus() is not None and win.get_focus().is_ancestor(st.sp_cpu_warn)

# Valid save writes to temp XDG_CONFIG_HOME and disables buttons with restart command feedback
st.sp_cpu_warn.set_value(80)
st.btn_save.emit('clicked')
pump()
assert len(saved_calls) == 1
assert (Path({repr(str(tmp_path))}) / 'lsg' / 'config.toml').is_file()
assert not st.btn_save.get_sensitive() and not st.btn_undo.get_sensitive()
assert st.feedback_lbl.get_visible() and st.feedback_lbl.get_selectable()
assert st.feedback_lbl.get_text() == (
    'Settings saved. Restart the background service to apply new limits: '
    'systemctl --user restart lsg.service'
)

assert st.paths_lbl.has_css_class('lsg-mono-muted') and st.paths_lbl.get_selectable()
ptxt = st.paths_lbl.get_text()
assert ptxt.startswith('Settings file: ') and ', Custom theme: ' in ptxt and ' · ' not in ptxt

win.set_child(None)
win.destroy()
""")


def test_navigation_icons_distinct_and_in_adwaita_symbolic():
    from pathlib import Path
    from lsg.ui.dashboard import NAV_ITEMS

    assert len(NAV_ITEMS) == 8
    icons = [icon for _, _, icon in NAV_ITEMS]
    assert len(set(icons)) == 8, icons

    by_key = {key: icon for key, _, icon in NAV_ITEMS}
    assert by_key["overview"] != by_key["hardware"]

    adwaita_dir = Path("/usr/share/icons/Adwaita/symbolic")
    if adwaita_dir.is_dir():
        svgs = {}
        for key, _title, icon in NAV_ITEMS:
            matches = list(adwaita_dir.rglob(f"{icon}.svg"))
            assert matches, f"Missing Adwaita symbolic icon for {key}: {icon}"
            svgs[key] = matches[0].read_bytes()
        assert svgs["overview"] != svgs["hardware"], "Overview and Hardware icons must not look the same"
        assert len(set(svgs.values())) == 8


def test_dashboard_brand_status_offline_notices_and_action_errors():
    run_gtk("""
import re
import threading
import time
from unittest.mock import patch
gi.require_version('GLib', '2.0')
from gi.repository import Gio, GLib
from lsg import __version__
from lsg.common.runner import CommandResult
from lsg.ui.dashboard import NAV_ITEMS, LsgDashboardApp

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def visible_texts(root):
    return [w.get_text() for w in walk(root) if isinstance(w, Gtk.Label) and w.get_visible() and w.get_text()]

def pump(rounds=10):
    ctx = GLib.MainContext.default()
    for _ in range(rounds):
        while ctx.pending():
            ctx.iteration(False)

with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
    patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
):
    app = LsgDashboardApp()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    results = {}

    def _run():
        assert app.win.get_title() == 'Linux System Guard'

        # Brand subtitle is version only; sidebar hint follows observe-only state without monospace
        brand = next(w for w in walk(app.win) if w.has_css_class('lsg-brand'))
        brand_sub = next(w for w in walk(brand) if isinstance(w, Gtk.Label) and w.has_css_class('lsg-brand-sub'))
        assert brand_sub.get_text() == f'v{__version__}'
        assert 'NOCTURNE' not in brand_sub.get_text()
        assert app.guard_hint.get_text() == 'Actions blocked (observe-only)'
        assert not app.guard_hint.has_css_class('lsg-mono-muted')

        # Rail buttons have tooltips and accessible names
        assert set(app._rail_buttons) == {k for k, _, _ in NAV_ITEMS}
        for key, title, _ in NAV_ITEMS:
            rb = app._rail_buttons[key]
            assert rb.get_tooltip_text() == title
            assert Gtk.test_accessible_has_property(rb, Gtk.AccessibleProperty.LABEL)

        # Notices container sits directly above the stack in the main column
        right = app.stack.get_parent()
        assert app.notices_box.get_parent() is right
        assert app.notices_box.get_next_sibling() is app.stack
        assert not app.notices_box.get_visible()
        assert 'daemon' not in app.status_bar.get_text().lower()
        assert '·' not in app.status_bar.get_text()

        base_data = {
            'daemon_up': True, 'paused': False, 'tier': 1, 'scopes': [],
            'boot_id': 'b1', 'procmon_connected': True,
            'readings': {}, 'deep': None, 'series': {}, 'events': [],
            'gpu_wake_events': [], 'recovery': None, 'audit': {},
            'workloads': {'ollama_models': [], 'docker': {'available': False}, 'vms': {'available': False}},
            'action_refusals': {'signal': None, 'unload': None},
        }

        # Live status bar + Pause tooltip
        app._render_all(base_data)
        assert re.fullmatch(r'Live, updated \\d{2}:\\d{2}:\\d{2}', app.status_bar.get_text()), app.status_bar.get_text()
        assert '·' not in app.status_bar.get_text() and __version__ not in app.status_bar.get_text()
        assert app.guard_hint.get_text() == 'Actions allowed'
        assert app.btn_pause.get_label() == 'Pause' and app.btn_pause.get_sensitive()
        assert 'pause' in (app.btn_pause.get_tooltip_text() or '').lower()
        assert not app.offline_notice.get_visible() and not app.notices_box.get_visible()

        # Paused status bar + Resume tooltip
        app._render_all({**base_data, 'paused': True})
        assert app.status_bar.get_text() == 'Paused'
        assert app.btn_pause.get_label() == 'Resume' and app.btn_pause.get_sensitive()
        assert 'resume' in (app.btn_pause.get_tooltip_text() or '').lower()
        assert not app.offline_notice.get_visible()

        # Offline notice appears, announces once, has selectable command + Copy command, and disappears online
        announcements = []
        with patch.object(Gtk.Accessible, 'announce', side_effect=lambda w, m, p: announcements.append((w, m, p))):
            app._render_all({**base_data, 'daemon_up': False, 'action_refusals': {'signal': 'Observe-Only', 'unload': 'Observe-Only'}})
        assert app.status_bar.get_text() == 'Background service not running, showing saved readings'
        assert app.guard_hint.get_text() == 'Actions blocked (observe-only)'
        assert app.notices_box.get_visible() and app.offline_notice.get_visible()
        assert len(announcements) == 1 and announcements[0][0] is app.offline_notice
        off_texts = visible_texts(app.offline_notice)
        assert 'The background service is not running' in off_texts
        assert 'You are seeing the last saved readings.' in off_texts
        assert 'systemctl --user start lsg.service' in off_texts
        assert app.offline_cmd.get_selectable() is True
        assert app.btn_copy_start_cmd.get_label() == 'Copy command'
        assert app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437

        # Offline Inspector history does not double the offline banner
        app.page_inspector.set_mode('history', notify=False, load_history=False)
        app.page_inspector.update({'daemon_up': False, 'procmon_connected': False, 'boot_id': 'b1', 'deep': None, 'events': []})
        assert not app.page_inspector.procmon_banner.get_visible()

        # Copy command writes to clipboard without starting the service
        copied = []
        cb = app.btn_copy_start_cmd.get_clipboard()
        with patch.object(cb, 'set', side_effect=lambda val: copied.append(val)):
            app.btn_copy_start_cmd.emit('clicked')
        assert copied == ['systemctl --user start lsg.service']
        assert 'Copied' in app.status_bar.get_text()

        # Re-rendering offline does not repeat screen reader announcement
        with patch.object(Gtk.Accessible, 'announce', side_effect=lambda w, m, p: announcements.append((w, m, p))):
            app._render_all({**base_data, 'daemon_up': False})
        assert len(announcements) == 1

        # Coming back online hides offline notice
        app._toast_until = 0.0
        app._render_all(base_data)
        assert not app.offline_notice.get_visible() and not app.notices_box.get_visible()
        assert app.status_bar.get_text().startswith('Live, updated ')

        # Failed action notice stays across refreshes, announces, and is dismissed or cleared by success
        with patch.object(Gtk.Accessible, 'announce', side_effect=lambda w, m, p: announcements.append((w, m, p))):
            app._after_action(False, 'Observe-Only Mode is on (turn it off in Settings to allow actions)', 'Stopping PID 4242...')
        assert app.error_notice.get_visible() and app.notices_box.get_visible()
        assert app.error_title.get_text() == 'Could not stop PID 4242'
        assert 'Settings' in app.error_body.get_text()
        assert app.btn_dismiss_error.get_label() == 'Dismiss'
        assert len(announcements) == 2 and announcements[1][0] is app.error_notice
        assert app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437

        # Refresh does NOT clear a failed action notice
        app._render_all(base_data)
        assert app.error_notice.get_visible() and app.notices_box.get_visible()

        # Clicking Dismiss hides the notice
        app.btn_dismiss_error.emit('clicked')
        assert not app.error_notice.get_visible() and not app.notices_box.get_visible()

        # Another action failure is cleared by a subsequent successful action
        app._after_action(False, 'Export failed: permission denied', 'Exporting diagnostic report...')
        assert app.error_notice.get_visible()
        app._after_action(True, 'Monitoring paused', 'Pausing monitoring...')
        assert not app.error_notice.get_visible() and not app.notices_box.get_visible()
        assert app.status_bar.get_text() == 'Monitoring paused'

        # Refresh failure shows once in plain words, stays dismissed for same failure, clears on success
        app._toast_until = 0.0
        with patch.object(Gtk.Accessible, 'announce', side_effect=lambda w, m, p: announcements.append((w, m, p))):
            app._render_error('database is locked')
            app._render_error('database is locked')
        assert app.error_notice.get_visible()
        assert app.error_title.get_text() == 'Could not refresh readings'
        assert 'database' in app.error_body.get_text().lower() and 'Refresh' in app.error_body.get_text()
        assert app.status_bar.get_text() == 'Could not refresh readings'
        assert len(announcements) == 3

        app.btn_dismiss_error.emit('clicked')
        assert not app.error_notice.get_visible()
        app._render_error('database is locked')
        assert not app.error_notice.get_visible()

        app._render_all(base_data)
        app._render_error('database is locked')
        assert app.error_notice.get_visible()
        app._render_all(base_data)
        assert not app.error_notice.get_visible()

        # Guard for GTK 4.10 without Gtk.Accessible.announce
        with patch.object(Gtk.Accessible, 'announce', None):
            delattr(Gtk.Accessible, 'announce')
            try:
                app._render_all({**base_data, 'daemon_up': False})
                app._after_action(False, 'boom', 'Exporting diagnostic report...')
            finally:
                pass
        assert app.offline_notice.get_visible() and app.error_notice.get_visible()
        app.btn_dismiss_error.emit('clicked')
        app._render_all(base_data)

        # Action button cannot be clicked twice while its action thread is running
        gate = threading.Event()
        entered = threading.Event()
        pause_calls = []
        def slow_query(cmd, extra=None, timeout=2.0):
            pause_calls.append(cmd)
            if cmd == 'status':
                return {'ok': True, 'paused': False}
            entered.set()
            gate.wait(timeout=2.0)
            return {'ok': True}

        with patch('lsg.ui.dashboard.query_daemon', side_effect=slow_query):
            app.on_toggle_pause()
            assert entered.wait(timeout=2.0)
            assert not app.btn_pause.get_sensitive()
            app.on_toggle_pause()  # second click while busy is ignored
            gate.set()
            deadline = time.monotonic() + 2.0
            while app._pause_busy and time.monotonic() < deadline:
                pump(4)
                time.sleep(0.01)
        assert pause_calls == ['status', 'pause']
        assert app.btn_pause.get_sensitive()
        assert app.status_bar.get_text() == 'Monitoring paused'

        # Export button cannot be clicked twice while exporting
        ex_gate = threading.Event()
        ex_entered = threading.Event()
        ex_calls = []
        def slow_export(cmd, timeout=10.0):
            ex_calls.append(cmd)
            ex_entered.set()
            ex_gate.wait(timeout=2.0)
            return CommandResult(tuple(cmd), 0, '', '', False, 10)

        with patch('lsg.ui.dashboard.run_command', side_effect=slow_export):
            app.page_events.btn_export.emit('clicked')
            assert ex_entered.wait(timeout=2.0)
            assert not app.page_events.btn_export.get_sensitive()
            app.page_events.btn_export.emit('clicked')
            ex_gate.set()
            deadline = time.monotonic() + 2.0
            while app._export_busy and time.monotonic() < deadline:
                pump(4)
                time.sleep(0.01)
        assert len(ex_calls) == 1
        assert app.page_events.btn_export.get_sensitive()

        # Workloads Stop/Unload buttons cannot be clicked twice while their action thread runs
        wk_gate = threading.Event()
        wk_entered = threading.Event()
        wk_calls = []
        app.page_workloads._on_signal = lambda pid, force: (
            wk_calls.append(('signal', pid, force)),
            wk_entered.set(),
            wk_gate.wait(timeout=2.0),
            (True, f'Sent SIGTERM to PID {pid}'),
        )[-1]
        app.page_workloads.update({
            **base_data,
            'readings': {'gpu.processes': {'status': 'OK', 'value': [{'pid': 4121, 'name': 'ollama', 'type': 'C', 'mib': 1024}]}},
            'workloads': {'ollama_models': [], 'docker': {'available': False}, 'vms': {'available': False}},
        }, lambda *_: {'tag': 'LLM', 'protected': False})
        stop_btn = next(w for w in walk(app.page_workloads.gpu_box) if isinstance(w, Gtk.Button) and w.get_label() == 'Stop')
        kill_btn = next(w for w in walk(app.page_workloads.gpu_box) if isinstance(w, Gtk.Button) and w.get_label() == 'Kill')
        stop_btn.emit('clicked')
        assert wk_entered.wait(timeout=2.0)
        assert not stop_btn.get_sensitive() and not kill_btn.get_sensitive()
        stop_btn.emit('clicked')
        wk_gate.set()
        deadline = time.monotonic() + 2.0
        while app.page_workloads._active_actions and time.monotonic() < deadline:
            pump(4)
            time.sleep(0.01)
        assert wk_calls == [('signal', 4121, False)]
        assert stop_btn.get_sensitive() and kill_btn.get_sensitive()

        results['ok'] = True
        app.win.close()
        app.quit()
        return False

    GLib.timeout_add(40, _run)
    assert app.run([]) == 0
    assert results.get('ok') is True
""")


def test_dashboard_shortcuts_menu_actions_and_cleanup():
    run_gtk("""
from unittest.mock import patch
gi.require_version('GLib', '2.0')
from gi.repository import Gio, GLib
from lsg.common.runner import CommandResult
from lsg.ui.dashboard import NAV_ITEMS, LsgDashboardApp

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def menu_entries(model):
    out = []
    for i in range(model.get_n_items()):
        lbl_v = model.get_item_attribute_value(i, 'label', GLib.VariantType.new('s'))
        act_v = model.get_item_attribute_value(i, 'action', GLib.VariantType.new('s'))
        if lbl_v is not None:
            out.append((lbl_v.get_string(), act_v.get_string() if act_v is not None else None))
        sec = model.get_item_link(i, 'section')
        if sec is not None:
            out.extend(menu_entries(sec))
    return out

def pump(rounds=10):
    ctx = GLib.MainContext.default()
    for _ in range(rounds):
        while ctx.pending():
            ctx.iteration(False)

with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
):
    app = LsgDashboardApp()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    results = {}

    def _run():
        # Header bar main menu button has expected icon, accessible name, and items
        assert app.btn_menu is not None
        assert app.btn_menu.get_icon_name() == 'open-menu-symbolic'
        assert Gtk.test_accessible_has_property(app.btn_menu, Gtk.AccessibleProperty.LABEL)
        entries = menu_entries(app.btn_menu.get_menu_model())
        assert entries == [
            ('Settings', 'app.settings'),
            ('Export report', 'app.export'),
            ('Keyboard shortcuts', 'app.shortcuts'),
        ], entries
        assert app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437

        # Accelerators wired for every action
        assert '<Control>q' in app.get_accels_for_action('app.quit')
        assert '<Control>w' in app.get_accels_for_action('app.close')
        assert set(app.get_accels_for_action('app.refresh')) >= {'<Control>r', 'F5'}
        assert '<Control>comma' in app.get_accels_for_action('app.settings')
        assert '<Control>f' in app.get_accels_for_action('app.search')
        sc_accels = set(app.get_accels_for_action('app.shortcuts'))
        assert '<Control>question' in sc_accels and 'F1' in sc_accels
        for idx, (key, _title, _icon) in enumerate(NAV_ITEMS, start=1):
            assert f'<Alt>{idx}' in app.get_accels_for_action(f'app.page::{key}')

        # Alt+1..8 page switching and Ctrl+comma Settings
        for idx, (key, _title, _icon) in enumerate(NAV_ITEMS, start=1):
            app.activate_action('page', GLib.Variant.new_string(key))
            assert app._active_page == key
            assert app.stack.get_visible_child_name() == key
        app.activate_action('page', GLib.Variant.new_string('overview'))
        app.activate_action('settings', None)
        assert app._active_page == 'settings'

        # Ctrl+F from another page switches to Inspector and focuses active search entry
        app.activate_action('search', None)
        pump()
        assert app._active_page == 'inspector'
        foc = app.win.get_focus()
        assert foc is not None and foc.is_ancestor(app.page_inspector.search_entry)

        app.page_inspector.set_mode('history', notify=False, load_history=False)
        app.activate_action('page', GLib.Variant.new_string('overview'))
        app.activate_action('search', None)
        pump()
        assert app._active_page == 'inspector'
        foc_hist = app.win.get_focus()
        assert foc_hist is not None and foc_hist.is_ancestor(app.page_inspector.hist_search_entry)

        # Ctrl+R / F5 refresh action triggers trigger_refresh
        with patch.object(app, 'trigger_refresh') as m_ref:
            app.activate_action('refresh', None)
            m_ref.assert_called_once()

        # Export menu action invokes export command
        with patch('lsg.ui.dashboard.run_command', return_value=CommandResult(('x',), 0, '', '', False, 1)) as m_exp:
            with patch.object(app, 'trigger_refresh'):
                app.activate_action('export', None)
                deadline = GLib.get_monotonic_time() + 2_000_000
                while app._export_busy and GLib.get_monotonic_time() < deadline:
                    pump(4)
                assert m_exp.call_count == 1

        # Shortcuts window opens with two-column list, dark styling, min width <= 437, and closes cleanly
        app.activate_action('shortcuts', None)
        pump()
        sc_win = app._shortcuts_win
        assert sc_win is not None and sc_win.get_visible()
        assert sc_win.has_css_class('lsg-window')
        assert sc_win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437
        sc_texts = [w.get_text() for w in walk(sc_win) if isinstance(w, Gtk.Label) and w.get_text()]
        assert any('Refresh readings' in t for t in sc_texts)
        assert any('Open Settings' in t for t in sc_texts)
        assert any('Focus process search' in t for t in sc_texts)
        assert any(w.has_css_class('lsg-keycap') for w in walk(sc_win))

        # Close when shortcuts window is active closes only shortcuts window
        with patch.object(app, 'get_active_window', return_value=sc_win):
            app.activate_action('close', None)
        pump()
        assert app._shortcuts_win is None and app.win is not None

        # Reopen shortcuts and verify Escape closes it, then test Quit (Ctrl+Q) runs close cleanup and exits cleanly
        app.activate_action('shortcuts', None)
        pump()
        assert app._shortcuts_win is not None
        sc_obs = app._shortcuts_win.observe_controllers()
        esc_sc = next(
            (
                c.get_item(j)
                for i in range(sc_obs.get_n_items())
                for c in [sc_obs.get_item(i)]
                if isinstance(c, Gtk.ShortcutController)
                for j in range(c.get_n_items())
                if c.get_item(j).get_trigger().to_string() == 'Escape'
            ),
            None,
        )
        assert esc_sc is not None
        esc_sc.get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, app._shortcuts_win, None)
        pump()
        assert app._shortcuts_win is None and app.win is not None

        app.activate_action('shortcuts', None)
        pump()
        assert app._shortcuts_win is not None
        with (
            patch.object(app, '_stop_timers', wraps=app._stop_timers) as m_stop,
            patch.object(app, '_pause_animations', wraps=app._pause_animations) as m_pause,
            patch.object(app, '_send_subscribe_async', wraps=app._send_subscribe_async) as m_sub,
        ):
            app.activate_action('quit', None)
            assert m_stop.called
            assert m_pause.called
            assert any(c.args[:2] == (0, ()) and c.kwargs.get('wait_briefly') is True for c in m_sub.call_args_list)
        assert app.win is None and app._shortcuts_win is None
        assert app._timer_id is None and app._heartbeat_id is None
        results['quit_ok'] = True
        return False

    GLib.timeout_add(40, _run)
    assert app.run([]) == 0
    assert results.get('quit_ok') is True

    # Also test Close (Ctrl+W) on main window runs _on_close_request cleanup
    app2 = LsgDashboardApp()
    app2.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    results2 = {}

    def _run2():
        with (
            patch.object(app2, '_stop_timers', wraps=app2._stop_timers) as m_stop,
            patch.object(app2, '_pause_animations', wraps=app2._pause_animations) as m_pause,
            patch.object(app2, '_send_subscribe_async', wraps=app2._send_subscribe_async) as m_sub,
        ):
            app2.activate_action('close', None)
            assert m_stop.called
            assert m_pause.called
            assert any(c.args[:2] == (0, ()) and c.kwargs.get('wait_briefly') is True for c in m_sub.call_args_list)
        assert app2.win is None and app2._timer_id is None and app2._heartbeat_id is None
        results2['close_ok'] = True
        app2.quit()
        return False

    GLib.timeout_add(40, _run2)
    assert app2.run([]) == 0
    assert results2.get('close_ok') is True
""")


def test_process_context_menus_clipboard_inspect_and_refresh_stability():
    run_gtk("""
from unittest.mock import patch
gi.require_version('GLib', '2.0')
from gi.repository import Gio, GLib
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage
from lsg.ui.pages import WorkloadsPage

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

def menu_labels(model):
    out = []
    for i in range(model.get_n_items()):
        lbl_v = model.get_item_attribute_value(i, 'label', GLib.VariantType.new('s'))
        if lbl_v is not None:
            out.append(lbl_v.get_string())
        sec = model.get_item_link(i, 'section')
        if sec is not None:
            out.extend(menu_labels(sec))
    return out

def pump(rounds=10):
    ctx = GLib.MainContext.default()
    for _ in range(rounds):
        while ctx.pending():
            ctx.iteration(False)

def read_clipboard(widget):
    cb = widget.get_clipboard()
    out = []
    loop = GLib.MainLoop()
    def _done(src, res):
        out.append(src.read_text_finish(res))
        loop.quit()
    cb.read_text_async(None, _done)
    GLib.timeout_add(1500, loop.quit)
    loop.run()
    return out[0] if out else None

def find_controllers(widget):
    click = None
    sc_ctrl = None
    obs = widget.observe_controllers()
    for i in range(obs.get_n_items()):
        c = obs.get_item(i)
        if isinstance(c, Gtk.GestureClick) and c.get_button() == 3:
            click = c
        elif isinstance(c, Gtk.ShortcutController) and any(
            c.get_item(j).get_trigger().to_string() == 'Menu|<Shift>F10'
            for j in range(c.get_n_items())
        ):
            sc_ctrl = c
    return click, sc_ctrl

app = LsgDashboardApp()
app._load_css()

# 1. Inspector live process rows: right-click, Menu/Shift+F10, Copy PID / Copy command line / Copy name, no Stop/Kill, refresh stability
ins_toasts = []
ins = InspectorPage(
    inspect_fn=lambda pid: {'ok': True, 'pid': pid, 'identity': {'pid': pid, 'comm': 'worker'}, 'scheduler': {}, 'memory': {}, 'io': {}, 'fds': {'count': 0, 'sample': []}, 'threads': []},
    query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []},
    on_toast=ins_toasts.append,
)
win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_default_size(1100, 720)
win.set_child(ins.root)
win.present()
pump()

live_procs = [
    {'pid': 1001, 'state': 'R', 'comm': 'python3', 'threads': 2, 'rss_kib': 80000, 'cpu_id': 0, 'cmdline': '/usr/bin/python3 -m app'},
    {'pid': 1002, 'state': 'S', 'comm': 'kworker/0:1', 'threads': 1, 'rss_kib': 0, 'cpu_id': 0, 'cmdline': ''},
]
ins.update({'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [], 'gpu_wake_events': [], 'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': live_procs}})
pump()

btn_1001 = ins._proc_buttons[1001]
btn_1002 = ins._proc_buttons[1002]
click1, sc1 = find_controllers(btn_1001)
assert click1 is not None and sc1 is not None
assert sc1.get_item(0).get_trigger().to_string() == 'Menu|<Shift>F10'

# Right-click opens menu for PID 1001 with Copy PID & Copy command line, no Stop/Kill
click1.emit('pressed', 1, 12.0, 8.0)
pump()
assert ins._proc_menu.popover.get_visible()
lbls = menu_labels(ins._proc_menu.popover.get_menu_model())
assert lbls == ['Copy PID', 'Copy command line'], lbls
assert not any('stop' in s.lower() or 'kill' in s.lower() for s in lbls)

# Refresh completely replaces process list while menu stays open -> must not crash or switch target to PID 9999
ins.update({'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [], 'gpu_wake_events': [], 'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': [
    {'pid': 9999, 'state': 'R', 'comm': 'other', 'threads': 1, 'rss_kib': 50000, 'cpu_id': 1, 'cmdline': '/usr/bin/other'},
]}})
pump()
assert ins._proc_menu.popover.get_visible()
ins._proc_menu.popover.activate_action('proc.copy-pid', None)
assert read_clipboard(ins._proc_menu.popover) == '1001'
ins._proc_menu.popover.activate_action('proc.copy-command', None)
assert read_clipboard(ins._proc_menu.popover) == '/usr/bin/python3 -m app'
ins._proc_menu.popover.popdown()
pump()

# Process without cmdline shows Copy name and copies comm via keyboard shortcut trigger
ins.update({'daemon_up': True, 'tier': 2, 'scopes': ['hardware', 'tasks'], 'events': [], 'gpu_wake_events': [], 'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': live_procs}})
pump()
btn_1002 = ins._proc_buttons[1002]
_, sc2 = find_controllers(btn_1002)
sc2.get_item(0).get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, btn_1002, None)
pump()
assert ins._proc_menu.popover.get_visible()
assert menu_labels(ins._proc_menu.popover.get_menu_model()) == ['Copy PID', 'Copy name']
ins._proc_menu.popover.activate_action('proc.copy-command', None)
assert read_clipboard(ins._proc_menu.popover) == 'kworker/0:1'
ins._proc_menu.popover.popdown()
pump()

# 2. Inspector history process rows: menu items, clipboard, and refresh stability
ins.set_mode('history', notify=False, load_history=False)
hist_rows = [
    {'boot_id': 'b1', 'pid': 2001, 'start_ticks': 1, 'comm': 'worker', 'started_at': '2026-12-20T09:00:00+00:00', 'ended_at': None, 'exit_code': None, 'peak_rss_kib': 10240, 'cmdline': '/usr/bin/worker --fast'},
    {'boot_id': 'b1', 'pid': 2002, 'start_ticks': 2, 'comm': 'short', 'started_at': '2026-12-20T09:01:00+00:00', 'ended_at': '2026-12-20T09:02:00+00:00', 'exit_code': 0, 'peak_rss_kib': 4096, 'cmdline': ''},
]
ins.render_history_rows(hist_rows)
pump()
hbtn = ins._hist_row_buttons[('b1', 2001, 1)]
hclick, hsc = find_controllers(hbtn)
assert hclick is not None and hsc is not None
hclick.emit('pressed', 1, 10.0, 10.0)
pump()
assert ins._hist_menu.popover.get_visible()
hlbls = menu_labels(ins._hist_menu.popover.get_menu_model())
assert hlbls == ['Copy PID', 'Copy command line']
assert not any('stop' in s.lower() or 'kill' in s.lower() for s in hlbls)

ins.render_history_rows([
    {'boot_id': 'b1', 'pid': 7777, 'start_ticks': 9, 'comm': 'new', 'started_at': '2026-12-20T09:03:00+00:00', 'ended_at': None, 'exit_code': None, 'peak_rss_kib': 1024, 'cmdline': '/usr/bin/new'},
])
pump()
assert ins._hist_menu.popover.get_visible()
ins._hist_menu.popover.activate_action('proc.copy-pid', None)
assert read_clipboard(ins._hist_menu.popover) == '2001'
ins._hist_menu.popover.activate_action('proc.copy-command', None)
assert read_clipboard(ins._hist_menu.popover) == '/usr/bin/worker --fast'
ins._hist_menu.popover.popdown()

ins.render_history_rows(hist_rows)
pump()
hbtn2 = ins._hist_row_buttons[('b1', 2002, 2)]
_, hsc2 = find_controllers(hbtn2)
hsc2.get_item(0).get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, hbtn2, None)
pump()
assert menu_labels(ins._hist_menu.popover.get_menu_model()) == ['Copy PID', 'Copy name']
ins._hist_menu.popover.popdown()
win.set_child(None)
win.destroy()

# 3. Workloads GPU programs + full app Show in Inspector + refresh stability
with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
    patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
):
    app2 = LsgDashboardApp()
    app2.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    out = {}

    def _run_wk():
        base_wk = {
            'daemon_up': True, 'paused': False, 'tier': 1, 'scopes': [],
            'boot_id': 'b1', 'procmon_connected': True,
            'deep': {'tier': 2, 'scopes': ['hardware', 'tasks'], 'cpus': [], 'processes': [
                {'pid': 4120, 'state': 'S', 'comm': 'Xorg', 'threads': 1, 'rss_kib': 20000, 'cpu_id': 0, 'cmdline': '/usr/lib/xorg/Xorg'},
                {'pid': 4121, 'state': 'R', 'comm': 'ollama', 'threads': 4, 'rss_kib': 400000, 'cpu_id': 1, 'cmdline': '/usr/local/bin/ollama serve'},
            ]},
            'series': {}, 'events': [], 'gpu_wake_events': [], 'recovery': None, 'audit': {},
            'workloads': {'ollama_models': [], 'docker': {'available': False}, 'vms': {'available': False}},
            'action_refusals': {'signal': None, 'unload': None},
        }
        wk_data1 = {
            **base_wk,
            'readings': {'gpu.vram_total_mib': {'status': 'OK', 'value': 6144}, 'gpu.processes': {'status': 'OK', 'value': [
                {'pid': 4120, 'name': '/usr/lib/xorg/Xorg', 'type': 'G', 'mib': 220},
                {'pid': 4121, 'name': 'ollama', 'type': 'C', 'mib': 3100},
            ]}},
        }
        app2._render_all(wk_data1)
        app2._select_page('workloads')
        pump()

        row0 = app2.page_workloads.gpu_box.get_first_child()
        row1 = row0.get_next_sibling()
        assert row0.get_focusable() and row1.get_focusable()
        _, wsc0 = find_controllers(row0)
        wclick1, wsc1 = find_controllers(row1)
        assert wsc0 is not None and wclick1 is not None and wsc1 is not None

        # Protected row opens via Menu/Shift+F10 and has Copy PID, Copy name, Show in Inspector (no Stop/Kill)
        wsc0.get_item(0).get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, row0, None)
        pump()
        plbls = menu_labels(app2.page_workloads._gpu_menu.popover.get_menu_model())
        assert plbls == ['Copy PID', 'Copy name', 'Show in Inspector'], plbls
        assert not any('stop' in s.lower() or 'kill' in s.lower() for s in plbls)
        app2.page_workloads._gpu_menu.popover.popdown()

        # Non-protected row opens via right-click for PID 4121, survives GPU list rebuild, and Show in Inspector jumps to PID 4121
        wclick1.emit('pressed', 1, 16.0, 10.0)
        pump()
        assert app2.page_workloads._gpu_menu.popover.get_visible()

        wk_data2 = {
            **base_wk,
            'readings': {'gpu.vram_total_mib': {'status': 'OK', 'value': 6144}, 'gpu.processes': {'status': 'OK', 'value': [
                {'pid': 8888, 'name': 'other-gpu', 'type': 'C', 'mib': 900},
            ]}},
        }
        app2._render_all(wk_data2)
        pump()
        assert app2.page_workloads._gpu_menu.popover.get_visible()
        app2.page_workloads._gpu_menu.popover.activate_action('proc.copy-pid', None)
        assert read_clipboard(app2.page_workloads._gpu_menu.popover) == '4121'
        app2.page_workloads._gpu_menu.popover.activate_action('proc.copy-command', None)
        assert read_clipboard(app2.page_workloads._gpu_menu.popover) == 'ollama'

        app2.page_inspector.set_mode('history', notify=False, load_history=False)
        with patch.object(app2.page_inspector, 'select_pid', wraps=app2.page_inspector.select_pid) as m_sel:
            app2.page_workloads._gpu_menu.popover.activate_action('proc.show-in-inspector', None)
            m_sel.assert_called_once_with(4121)
        pump()
        assert app2._active_page == 'inspector'
        assert app2.page_inspector.mode == 'live'
        assert app2.page_inspector._selected_pid == 4121

        out['ok'] = True
        app2.win.close()
        app2.quit()
        return False

    GLib.timeout_add(40, _run_wk)
    assert app2.run([]) == 0
    assert out.get('ok') is True
""")


def test_window_state_validation_and_error_handling(tmp_path, monkeypatch):
    from pathlib import Path
    from lsg.common.paths import window_state_file
    from lsg.ui.dashboard import (
        DEFAULT_WINDOW_HEIGHT,
        DEFAULT_WINDOW_WIDTH,
        MAX_WINDOW_HEIGHT,
        MAX_WINDOW_WIDTH,
        MIN_WINDOW_HEIGHT,
        MIN_WINDOW_WIDTH,
        load_window_state,
        save_window_state,
    )

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    state_path = window_state_file()
    assert state_path == Path(tmp_path) / "lsg" / "window.json"

    # Missing file -> defaults
    assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)

    # Round trip at valid sizes and boundaries
    for dims in (
        (900, 620, False),
        (880, 600, True),
        (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT, False),
        (MAX_WINDOW_WIDTH, MAX_WINDOW_HEIGHT, True),
    ):
        assert save_window_state(*dims) is True
        assert load_window_state() == dims

    # Broken JSON, wrong root type, invalid UTF-8, and directory at file path -> defaults
    for raw in ("", "{bad json", "[1100, 720]", "null", '"hello"'):
        state_path.write_text(raw, encoding="utf-8")
        assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)

    state_path.write_bytes(b"\xff\xfe\xfd")
    assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)

    # Absurd dimensions and wrong types -> defaults
    bad_payloads = [
        {"width": MIN_WINDOW_WIDTH - 1, "height": 720, "maximized": False},
        {"width": 900, "height": MIN_WINDOW_HEIGHT - 1, "maximized": False},
        {"width": 0, "height": 0, "maximized": False},
        {"width": -800, "height": 720, "maximized": False},
        {"width": MAX_WINDOW_WIDTH + 1, "height": 720, "maximized": False},
        {"width": 1100, "height": MAX_WINDOW_HEIGHT + 1, "maximized": False},
        {"width": 900.5, "height": 720, "maximized": False},
        {"width": "900", "height": 720, "maximized": False},
        {"width": True, "height": 720, "maximized": False},
        {"width": 900, "height": False, "maximized": False},
        {"width": 900, "height": 720, "maximized": "yes"},
        {"width": 900, "height": 720, "maximized": 1},
        {"height": 720, "maximized": False},
        {"width": 900, "maximized": False},
    ]
    import json

    for payload in bad_payloads:
        state_path.write_text(json.dumps(payload), encoding="utf-8")
        assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)

    # Unreadable file -> defaults without error
    state_path.write_text(json.dumps({"width": 900, "height": 620, "maximized": False}), encoding="utf-8")
    if os.geteuid() != 0:
        state_path.chmod(0o000)
        try:
            assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)
        finally:
            state_path.chmod(0o600)

    state_path.unlink()
    state_path.mkdir()
    assert load_window_state() == (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT, False)
    state_path.rmdir()

    # Unwritable folder / blocked parent path -> returns False without raising or leaving temp files
    if os.geteuid() != 0:
        state_path.parent.chmod(0o500)
        try:
            assert save_window_state(900, 620, False) is False
            assert list(state_path.parent.iterdir()) == []
        finally:
            state_path.parent.chmod(0o700)

    blocking_file = tmp_path / "blocked_state_home"
    blocking_file.write_text("not a dir", encoding="utf-8")
    monkeypatch.setenv("XDG_STATE_HOME", str(blocking_file))
    assert save_window_state(900, 620, False) is False


def test_dashboard_window_size_persistence():
    run_gtk("""
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
gi.require_version('GLib', '2.0')
from gi.repository import Gio, GLib
import lsg.ui.dashboard as dash_mod
from lsg.common.paths import window_state_file
from lsg.ui.dashboard import LsgDashboardApp, load_window_state

def pump(rounds=10):
    ctx = GLib.MainContext.default()
    for _ in range(rounds):
        while ctx.pending():
            ctx.iteration(False)

def wait_for(cond, secs=5.0):
    import time
    end = time.monotonic() + secs
    ctx = GLib.MainContext.default()
    while not cond() and time.monotonic() < end:
        ctx.iteration(False) or time.sleep(0.01)
    return cond()

def resize_win(win, w, h):
    win.set_visible(False)
    pump()
    win.set_default_size(w, h)
    win.present()
    pump()

def run_app(cb):
    with (
        patch('lsg.ui.dashboard.query_daemon', return_value=None),
        patch('lsg.ui.inspector.query_daemon', return_value=None),
        patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
    ):
        app = LsgDashboardApp()
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
        res = {}
        def _step():
            cb(app, res)
            return False
        GLib.timeout_add(50, _step)
        assert app.run([]) == 0
        return res

with tempfile.TemporaryDirectory() as tmp_dir:
    old_state = os.environ.get('XDG_STATE_HOME')
    os.environ['XDG_STATE_HOME'] = tmp_dir
    state_path = window_state_file()
    try:
        # 1. Missing file -> defaults 1100x720, not maximized; closing saves state and ignores active page
        loaded_calls = []
        orig_load = load_window_state
        def spy_load(path=None):
            val = orig_load(path)
            loaded_calls.append(val)
            return val

        with patch('lsg.ui.dashboard.load_window_state', side_effect=spy_load):
            def step1(app, res):
                assert loaded_calls == [(1100, 720, False)]
                assert app.win.is_maximized() is False
                assert not app.error_notice.get_visible()
                app._select_page('hardware')
                resize_win(app.win, 880, 620)
                app.win.close()
                app.quit()
                res['ok'] = True
            assert run_app(step1).get('ok') is True

        saved1 = json.loads(state_path.read_text(encoding='utf-8'))
        assert saved1 == {'width': 880, 'height': 620, 'maximized': False}, saved1

        # 2. Reopen -> restores 880x620, does not restore Hardware page, and keeps un-maximized size when maximized
        def step2(app, res):
            assert app._active_page == 'overview'
            assert app.win.get_default_size() == (880, 620)
            assert app.win.get_property('default-width') == 880
            assert app.win.get_property('default-height') == 620
            assert app.win.is_maximized() is False
            app.win.maximize()
            assert wait_for(app.win.is_maximized)
            app.win.close()
            app.quit()
            res['ok'] = True
        assert run_app(step2).get('ok') is True

        saved2 = json.loads(state_path.read_text(encoding='utf-8'))
        assert saved2 == {'width': 880, 'height': 620, 'maximized': True}, saved2

        # 3. Reopen while maximized -> starts maximized with un-maximized default size preserved
        def step3(app, res):
            assert wait_for(app.win.is_maximized)
            assert app.win.get_default_size() == (880, 620)
            app.win.unmaximize()
            assert wait_for(lambda: not app.win.is_maximized())
            # Hiding a window right after un-maximizing is a Wayland protocol error; set the size in place
            app.win.set_default_size(740, 560)
            pump()
            app.win.close()
            app.quit()
            res['ok'] = True
        assert run_app(step3).get('ok') is True

        saved3 = json.loads(state_path.read_text(encoding='utf-8'))
        assert saved3 == {'width': 740, 'height': 560, 'maximized': False}, saved3

        # 4. Broken JSON -> opens at 1100x720 with no error shown
        state_path.write_text('{not valid json', encoding='utf-8')
        loaded_calls.clear()
        with patch('lsg.ui.dashboard.load_window_state', side_effect=spy_load):
            def step4(app, res):
                assert loaded_calls == [(1100, 720, False)]
                assert app.win.is_maximized() is False
                assert not app.error_notice.get_visible()
                app.win.close()
                app.quit()
                res['ok'] = True
            assert run_app(step4).get('ok') is True

        # 5. Absurd values -> opens at 1100x720 with no error shown
        state_path.write_text(json.dumps({'width': 50000, 'height': 10, 'maximized': False}), encoding='utf-8')
        loaded_calls.clear()
        with patch('lsg.ui.dashboard.load_window_state', side_effect=spy_load):
            def step5(app, res):
                assert loaded_calls == [(1100, 720, False)]
                assert app.win.is_maximized() is False
                assert not app.error_notice.get_visible()
                app.win.close()
                app.quit()
                res['ok'] = True
            assert run_app(step5).get('ok') is True

        # 6. Unwritable state folder -> closing still succeeds cleanly without raising
        if os.geteuid() != 0:
            state_path.parent.chmod(0o500)
            try:
                def step6(app, res):
                    app.win.close()
                    assert app.win is None
                    app.quit()
                    res['ok'] = True
                assert run_app(step6).get('ok') is True
            finally:
                state_path.parent.chmod(0o700)
    finally:
        if old_state is None:
            os.environ.pop('XDG_STATE_HOME', None)
        else:
            os.environ['XDG_STATE_HOME'] = old_state
""")


def test_high_contrast_live_switch_redraws_charts_and_preserves_user_css(tmp_path):
    user_css = tmp_path / "lsg" / "lsg.css"
    user_css.parent.mkdir()
    user_css.write_text(
        "@define-color lsg_accent #112233;\n"
        "label.test-hc-text { color: @lsg_text; }\n"
        "label.test-hc-muted { color: @lsg_text_muted; }\n"
        "label.test-hc-accent { color: @lsg_accent; }\n"
    )
    run_gtk(f"""
import os
from unittest.mock import patch
import cairo
from gi.repository import Gio, GLib
from lsg.ui.charts import ChartSeries
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.palette import DARK, HIGH_CONTRAST, active, set_active

def pump(rounds=10):
    ctx = GLib.MainContext.default()
    for _ in range(rounds):
        while ctx.pending():
            ctx.iteration(False)

def label_rgb(lbl):
    c = lbl.get_color()
    return (round(c.red * 255), round(c.green * 255), round(c.blue * 255))

def draw_pixel(draw_fn, w, h, x, y):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    cr = cairo.Context(surf)
    draw_fn(cr, w, h)
    surf.flush()
    data = bytes(surf.get_data())
    off = (y * surf.get_stride()) + (x * 4)
    b, g, r, _a = data[off:off + 4]
    return (r, g, b)

def hex_rgb(hex_str):
    h = hex_str.lstrip('#')
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

# 1. Missing Gio schema source must not abort or raise
with patch('lsg.ui.dashboard.Gio.SettingsSchemaSource.get_default', return_value=None):
    safe_app = LsgDashboardApp()
    safe_app._load_css()
    assert active() is DARK
    safe_app.do_shutdown()

# 2. Live switching via Gtk.Settings (plus light-mode stays dark) and chart redraws
st = Gtk.Settings.get_default()
orig_theme = st.get_property('gtk-theme-name')
orig_dark = st.get_property('gtk-application-prefer-dark-theme')
old_cfg = os.environ.get('XDG_CONFIG_HOME')

try:
    st.set_property('gtk-theme-name', 'Adwaita')
    st.set_property('gtk-application-prefer-dark-theme', False)

    with (
        patch('lsg.ui.dashboard.query_daemon', return_value=None),
        patch('lsg.ui.inspector.query_daemon', return_value=None),
        patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
    ):
        app = LsgDashboardApp()
        app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)

        def verify_live():
            assert active() is DARK
            ov = app.page_overview
            hw = app.page_hardware
            ov.history_chart.set_series_list([ChartSeries('CPU', [50.0, 50.0], 'series_cpu')])
            ov.history_chart.cancel_animation(snap=True)
            hw.cstate_bar.set_buckets({{'C0 Active': 100.0, 'C1': 0.0, 'C6': 0.0, 'C8/C10': 0.0}})

            redraws = []
            orig_hist_qd = ov.history_chart.queue_draw
            orig_bar_qd = hw.cstate_bar.queue_draw
            ov.history_chart.queue_draw = lambda: (redraws.append('hist'), orig_hist_qd())[-1]
            hw.cstate_bar.queue_draw = lambda: (redraws.append('bar'), orig_bar_qd())[-1]

            dark_line = draw_pixel(lambda cr, w, h: ov.history_chart._on_draw(ov.history_chart, cr, w, h), 120, 60, 70, 30)
            dark_bar = draw_pixel(lambda cr, w, h: hw.cstate_bar._on_draw(hw.cstate_bar, cr, w, h), 80, 16, 40, 8)
            dark_muted = label_rgb(app.status_bar)
            assert dark_line == hex_rgb(DARK.series_cpu), dark_line
            assert dark_bar == hex_rgb(DARK.idle_0), dark_bar
            assert dark_muted == hex_rgb(DARK.text_muted), dark_muted

            st.set_property('gtk-theme-name', 'HighContrast')
            pump(10)
            assert active() is HIGH_CONTRAST
            assert 'hist' in redraws and 'bar' in redraws, redraws

            hc_line = draw_pixel(lambda cr, w, h: ov.history_chart._on_draw(ov.history_chart, cr, w, h), 120, 60, 70, 30)
            hc_bar = draw_pixel(lambda cr, w, h: hw.cstate_bar._on_draw(hw.cstate_bar, cr, w, h), 80, 16, 40, 8)
            hc_muted = label_rgb(app.status_bar)
            assert hc_line == hex_rgb(HIGH_CONTRAST.series_cpu) and hc_line != dark_line, hc_line
            assert hc_bar == hex_rgb(HIGH_CONTRAST.idle_0) and hc_bar != dark_bar, hc_bar
            assert hc_muted == hex_rgb(HIGH_CONTRAST.text_muted) and hc_muted != dark_muted, hc_muted

            st.set_property('gtk-theme-name', 'Adwaita')
            pump(10)
            assert active() is DARK
            assert label_rgb(app.status_bar) == dark_muted

            # 3. GNOME a11y high-contrast key switches live when schema exists
            src = Gio.SettingsSchemaSource.get_default()
            schema = src.lookup('org.gnome.desktop.a11y.interface', True) if src else None
            if schema is not None and schema.has_key('high-contrast'):
                a11y = Gio.Settings.new_full(schema, None, None)
                a11y.set_boolean('high-contrast', True)
                pump(10)
                assert active() is HIGH_CONTRAST
                assert label_rgb(app.status_bar) == hc_muted
                a11y.set_boolean('high-contrast', False)
                pump(10)
                assert active() is DARK

            app.win.close()
            app.quit()
            return False

        GLib.timeout_add(50, verify_live)
        assert app.run([]) == 0

    # 4. User lsg.css still wins before and after switching to HighContrast
    os.environ['XDG_CONFIG_HOME'] = {repr(str(tmp_path))}
    st.set_property('gtk-theme-name', 'Adwaita')
    user_app = LsgDashboardApp()
    user_app._load_css()
    win = Gtk.Window()
    box = Gtk.Box()
    lbl_text = Gtk.Label(label='t'); lbl_text.add_css_class('test-hc-text')
    lbl_muted = Gtk.Label(label='m'); lbl_muted.add_css_class('test-hc-muted')
    lbl_accent = Gtk.Label(label='a'); lbl_accent.add_css_class('test-hc-accent')
    box.append(lbl_text); box.append(lbl_muted); box.append(lbl_accent)
    win.set_child(box)
    win.present()
    pump(10)

    assert label_rgb(lbl_text) == hex_rgb(DARK.text)
    assert label_rgb(lbl_muted) == hex_rgb(DARK.text_muted)
    assert label_rgb(lbl_accent) == (0x11, 0x22, 0x33)

    st.set_property('gtk-theme-name', 'HighContrast')
    pump(10)
    assert active() is HIGH_CONTRAST
    assert label_rgb(lbl_text) == hex_rgb(HIGH_CONTRAST.text)
    assert label_rgb(lbl_muted) == hex_rgb(HIGH_CONTRAST.text_muted)
    assert label_rgb(lbl_accent) == (0x11, 0x22, 0x33)
    win.destroy()
    user_app.do_shutdown()
finally:
    if old_cfg is None:
        os.environ.pop('XDG_CONFIG_HOME', None)
    else:
        os.environ['XDG_CONFIG_HOME'] = old_cfg
    st.set_property('gtk-theme-name', orig_theme)
    st.set_property('gtk-application-prefer-dark-theme', orig_dark)
    set_active(DARK)
""")


def test_every_css_class_in_default_css_is_used_in_python():
    from pathlib import Path

    css = resources.files("lsg.ui").joinpath("default.css").read_text(encoding="utf-8")
    css_classes = sorted(set(re.findall(r"\.(lsg-[A-Za-z0-9_-]+)", css)))
    assert css_classes

    ui_pkg = resources.files("lsg.ui")
    py_text = "\n".join(
        entry.read_text(encoding="utf-8")
        for entry in ui_pkg.iterdir()
        if entry.name.endswith(".py") and entry.name != "tray.py"
    )
    dynamic_classes = {
        "lsg-bar-warn",
        "lsg-bar-crit",
        "lsg-dot-ok",
        "lsg-dot-warn",
        "lsg-dot-crit",
        "lsg-dot-suspended",
        "lsg-dot-unavailable",
        "lsg-pill-warn",
        "lsg-pill-crit",
        "lsg-status-warn",
        "lsg-status-crit",
        "lsg-status-suspended",
        "lsg-status-unavailable",
    }
    unused = [
        cls
        for cls in css_classes
        if cls not in py_text and cls not in dynamic_classes
    ]
    assert not unused, f"Unused CSS classes in default.css: {unused}"

    design_lines = Path("DESIGN.md").read_text(encoding="utf-8").splitlines()
    assert len(design_lines) <= 25, len(design_lines)


def test_inspector_history_started_date_and_split_resource_charts():
    run_gtk("""
from datetime import datetime, timedelta
from unittest.mock import patch
import cairo
from gi.repository import Gio, GLib
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.inspector import InspectorPage, format_history_started
from lsg.ui.palette import DARK

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

now_local = datetime.now().astimezone()
today_dt = now_local.replace(hour=9, minute=15, second=30, microsecond=0)
old_dt = today_dt - timedelta(days=3)
assert format_history_started(today_dt.isoformat(), today=today_dt.date()) == '09:15:30'
assert format_history_started(old_dt.isoformat(), today=today_dt.date()) == f"{old_dt.strftime('%b')} {old_dt.day}, {old_dt.strftime('%H:%M')}"

ins = InspectorPage(query_fn=lambda *_: {'ok': True, 'boot_sessions': [], 'processes': []})
ins.set_mode('history', notify=False, load_history=False)
rows = [
    {'boot_id': 'b1', 'pid': 10, 'start_ticks': 1, 'comm': 'today_proc', 'started_at': today_dt.isoformat(), 'ended_at': None, 'exit_code': None, 'peak_rss_kib': 10240},
    {'boot_id': 'b1', 'pid': 11, 'start_ticks': 2, 'comm': 'old_proc', 'started_at': old_dt.isoformat(), 'ended_at': (old_dt + timedelta(minutes=5)).isoformat(), 'exit_code': 0, 'peak_rss_kib': 3174400},
]
ins.render_history_rows(rows)
labels = [w.get_text() for w in walk(ins.hist_list_box) if isinstance(w, Gtk.Label)]
assert today_dt.strftime('%H:%M:%S') in labels, labels
assert f"{old_dt.strftime('%b')} {old_dt.day}, {old_dt.strftime('%H:%M')}" in labels, labels

# Split CPU (%) and Memory (MiB) charts on the same time range with independent axes
inst = {
    'boot_id': 'b1', 'pid': 11, 'start_ticks': 2, 'ppid': 1, 'uid': 1000,
    'comm': 'old_proc', 'started_at': old_dt.isoformat(), 'ended_at': (old_dt + timedelta(minutes=5)).isoformat(),
    'exit_code': 0, 'peak_rss_kib': 3174400,
}
ins.render_process_timeline({
    'ok': True, 'boot_id': 'b1', 'pid': 11, 'instance': inst, 'children': [], 'overlapping_events': [],
    'samples': [
        {'ts': old_dt.isoformat(), 'cpu_pct': 12.0, 'rss_kib': 524288},
        {'ts': (old_dt + timedelta(minutes=2)).isoformat(), 'cpu_pct': 48.0, 'rss_kib': 2097152},
        {'ts': (old_dt + timedelta(minutes=4)).isoformat(), 'cpu_pct': 76.5, 'rss_kib': 3174400},
    ],
})
assert ins.tl_chart.get_visible() and ins.tl_mem_chart.get_visible()
assert ins.tl_chart.unit == '%' and ins.tl_mem_chart.unit == ' MiB'
assert ins.tl_chart.axis_range() == (0.0, 100.0)
mem_lo, mem_hi = ins.tl_mem_chart.axis_range()
assert mem_lo == 0.0 and mem_hi >= 3100.0 * 1.1 and mem_hi % 4 == 0, (mem_lo, mem_hi)
assert [s.color for s in ins.tl_chart._target_series] == ['series_cpu']
assert [s.color for s in ins.tl_mem_chart._target_series] == ['series_memory']

surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, 320, 105)
ins.tl_chart._on_draw(ins.tl_chart, cairo.Context(surf), 320, 105)
ins.tl_mem_chart._on_draw(ins.tl_mem_chart, cairo.Context(surf), 320, 105)

# Multi-core CPU > 100% expands CPU axis above 100%
ins.render_process_timeline({
    'ok': True, 'boot_id': 'b1', 'pid': 11, 'instance': inst, 'children': [], 'overlapping_events': [],
    'samples': [
        {'ts': old_dt.isoformat(), 'cpu_pct': 140.0, 'rss_kib': 16384},
        {'ts': (old_dt + timedelta(minutes=2)).isoformat(), 'cpu_pct': 240.0, 'rss_kib': 32768},
    ],
})
cpu_lo, cpu_hi = ins.tl_chart.axis_range()
assert cpu_lo == 0.0 and cpu_hi >= 240.0 and cpu_hi % 4 == 0, (cpu_lo, cpu_hi)

# < 2 samples hides second chart cleanly
ins.render_process_timeline({
    'ok': True, 'boot_id': 'b1', 'pid': 11, 'instance': inst, 'children': [], 'overlapping_events': [],
    'samples': [],
})
assert not ins.tl_mem_chart.get_visible()

# Full window stays <= 437 px wide with past-day Started dates
with (
    patch('lsg.ui.dashboard.query_daemon', return_value=None),
    patch('lsg.ui.inspector.query_daemon', return_value=None),
    patch('lsg.ui.dashboard.LsgDashboardApp.trigger_refresh'),
):
    app = LsgDashboardApp()
    app.set_flags(Gio.ApplicationFlags.NON_UNIQUE)
    def _check():
        app.page_inspector.set_mode('history', notify=False, load_history=False)
        app.page_inspector.render_history_rows(rows)
        app._select_page('inspector')
        assert app.win.measure(Gtk.Orientation.HORIZONTAL, -1)[0] <= 437
        app.win.close()
        app.quit()
        return False
    GLib.timeout_add(50, _check)
    assert app.run([]) == 0
""")


def test_empty_charts_draw_no_grid_or_limit_lines():
    run_gtk("""
import cairo
from lsg.ui.charts import MultiSeriesChart, SparklineChart
from lsg.ui.palette import DARK

def hex_rgb(hex_str):
    h = hex_str.lstrip('#')
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))

surf_rgb = hex_rgb(DARK.surface)

def render_bytes(widget, w, h):
    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, w, h)
    widget._on_draw(widget, cairo.Context(surf), w, h)
    surf.flush()
    return bytes(surf.get_data()), surf.get_stride()

def pixel_rgb(raw, stride, x, y):
    off = y * stride + x * 4
    return (raw[off + 2], raw[off + 1], raw[off])

sp = SparklineChart(min_val=0.0, max_val=100.0, warn_threshold=50.0, crit_threshold=80.0, height=80)
sp.set_series([], empty_text='No readings yet')
raw_sp, st_sp = render_bytes(sp, 240, 80)
# Along x=10 and x=230 (inside plot surface, outside centred text), every interior y must be pure surface (no grid or limit lines)
for x in (10, 230):
    for y in range(6, 74):
        assert pixel_rgb(raw_sp, st_sp, x, y) == surf_rgb, (x, y, pixel_rgb(raw_sp, st_sp, x, y))

ms = MultiSeriesChart(height=160, unit='%')
ms.set_series_list([], empty_text='Select a process to see its usage over time')
raw_ms, st_ms = render_bytes(ms, 320, 160)
for x in (12, 308):
    for y in range(8, 152):
        assert pixel_rgb(raw_ms, st_ms, x, y) == surf_rgb, (x, y, pixel_rgb(raw_ms, st_ms, x, y))
""")


def test_unfocused_number_field_does_not_keep_crimson_selection():
    run_gtk("""
import io
import cairo
gi.require_version('Gdk', '4.0')
gi.require_version('Gsk', '4.0')
gi.require_version('Graphene', '1.0')
from gi.repository import Gdk, GLib, Graphene, Gsk
from lsg.common.config import load_config
from lsg.ui.dashboard import LsgDashboardApp
from lsg.ui.pages import SettingsPage
from lsg.ui.palette import DARK

def pump():
    ctx = GLib.MainContext.default()
    for _ in range(12):
        while ctx.pending():
            ctx.iteration(False)

def count_accent_pixels(widget):
    w, h = widget.get_width(), widget.get_height()
    assert w > 0 and h > 0
    bg = Gdk.RGBA()
    bg.parse(DARK.window)
    snap = Gtk.Snapshot()
    snap.append_color(bg, Graphene.Rect().init(0, 0, w, h))
    ch = widget.get_first_child()
    while ch:
        widget.snapshot_child(ch, snap)
        ch = ch.get_next_sibling()
    ren = Gsk.CairoRenderer()
    ren.realize(None)
    tex = ren.render_texture(snap.to_node(), Graphene.Rect().init(0, 0, w, h))
    png = tex.save_to_png_bytes().get_data()
    ren.unrealize()
    surf = cairo.ImageSurface.create_from_png(io.BytesIO(png))
    surf.flush()
    raw = bytes(surf.get_data())
    accent = (0x8C, 0x24, 0x34)
    return sum(1 for i in range(0, len(raw), 4) if (raw[i + 2], raw[i + 1], raw[i]) == accent)

app = LsgDashboardApp()
app._load_css()
st = SettingsPage(load_config(), lambda *_: None)
win = Gtk.Window()
win.add_css_class('lsg-window')
win.set_default_size(600, 600)
win.set_child(st.root)
win.present()
pump()

st.sp_dwell.grab_focus()
pump()
assert count_accent_pixels(st.sp_dwell) > 0

st.sw_observe.grab_focus()
pump()
assert count_accent_pixels(st.sp_dwell) == 0

st.sp_dwell.grab_focus()
pump()
assert count_accent_pixels(st.sp_dwell) > 0
st.sp_cooldown.grab_focus()
pump()
assert count_accent_pixels(st.sp_dwell) == 0

win.destroy()
app.do_shutdown()
""")


