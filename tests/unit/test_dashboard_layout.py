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

leg = LegendItem('CPU', 'lsg-dot-crimson')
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
assert ev.hdr_lbl.get_text() == 'Event history (0)'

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
assert [c for c in tag.get_css_classes() if c.startswith('lsg-')] == ['lsg-badge']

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
from lsg.common.config import load_config

def walk(w):
    yield w
    c = w.get_first_child()
    while c:
        yield from walk(c)
        c = c.get_next_sibling()

page = OverviewPage(load_config())
ram = next(w for w in walk(page.root) if isinstance(w, Gtk.Label) and w.get_text().startswith('RAM%'))
classes = [c for s in walk(ram.get_parent()) for c in s.get_css_classes()]
assert 'lsg-dot-steel' in classes, classes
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
    for field in fields(palette.DARK):
        val = getattr(palette.DARK, field.name)
        assert re.fullmatch(r"#[0-9A-Fa-f]{6}", val), (field.name, val)

    with pytest.raises(FrozenInstanceError):
        palette.DARK.accent = "#000000"  # type: ignore[misc]

    with pytest.raises(KeyError):
        palette.rgb("nonexistent_role")

    css_text = palette.css(palette.DARK)
    for field in fields(palette.DARK):
        assert f"@define-color lsg_{field.name} {getattr(palette.DARK, field.name)};" in css_text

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
ms.set_series_list([ChartSeries('CPU', [50.0, 50.0], 'accent')])
cs = _CStateResidencyBar()
cs.set_buckets({'C0 Active': 100.0, 'C1': 0.0, 'C6': 0.0, 'C8/C10': 0.0})

alt = replace(DARK, surface='#204060', accent='#A03050')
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
assert cs_dark == (0x8C, 0x24, 0x34) and cs_alt == (0xA0, 0x30, 0x50), (cs_dark, cs_alt)
assert ms_bg_dark == (0x12, 0x14, 0x1A) and ms_bg_alt == (0x20, 0x40, 0x60), (ms_bg_dark, ms_bg_alt)
assert ms_line_dark == (0x8C, 0x24, 0x34) and ms_line_alt == (0xA0, 0x30, 0x50), (ms_line_dark, ms_line_alt)
""")
