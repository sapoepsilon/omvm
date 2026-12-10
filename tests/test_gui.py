#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Unit tests for bin/omvm-gui (theme contrast, SEP readiness probe, no legacy streaming)."""
import atexit
from contextlib import ExitStack
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
GUI_PATH = ROOT / "bin" / "omvm-gui"


def _load_gui(omvm_vm="macos", run=None):
    """Import bin/omvm-gui hermetically: its import runs load_env() and pick_vm(), so give it
    a throwaway HOME/XDG_CONFIG_HOME (no real gui.env, theme or launcher) and OMVM_VM (no
    virsh call). omvm_vm=None leaves OMVM_VM unset so pick_vm() asks `virsh list` through the
    `run` stand-in for subprocess.run. Whatever the module captured stays; os.environ is restored."""
    home = tempfile.mkdtemp(prefix="omvm-gui-test-")
    atexit.register(shutil.rmtree, home, True)
    fake = {"HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
            "XDG_DATA_HOME": os.path.join(home, ".local/share"),
            "XDG_RUNTIME_DIR": os.path.join(home, "run")}
    if omvm_vm is not None:
        fake["OMVM_VM"] = omvm_vm
    keep = {k: v for k, v in os.environ.items() if k.startswith("OMVM_")}
    with mock.patch.dict(os.environ, fake):
        for k in keep:
            if k not in fake:
                os.environ.pop(k)
        with mock.patch.object(Path, "home", return_value=Path(home)):
            loader = SourceFileLoader("omvm_gui", str(GUI_PATH))
            mod = module_from_spec(spec_from_loader("omvm_gui", loader))
            with mock.patch("subprocess.run", side_effect=run or
                            AssertionError("import must not run commands")):
                loader.exec_module(mod)
    return mod, Path(home)


gui, GUI_HOME = _load_gui()


REPRESENTATIVE_THEMES = {
    "white": {
        "mode": "light",
        "accent": "#6e6e6e",
        "background": "#ffffff",
        "lighter_background": "#c0c0c0",
        "foreground": "#000000",
        "red": "#2a2a2a",
        "green": "#3a3a3a",
        "yellow": "#4a4a4a",
    },
    "catppuccin-latte": {
        "mode": "light",
        "accent": "#1e66f5",
        "background": "#eff1f5",
        "lighter_background": "#dce0e8",
        "foreground": "#4c4f69",
        "red": "#d20f39",
        "green": "#40a02b",
        "yellow": "#df8e1d",
    },
    "solitude": {
        "mode": "dark",
        "accent": "#798186",
        "background": "#101315",
        "lighter_background": "#101315",
        "foreground": "#cacccc",
        "red": "#565d60",
        "green": "#9fa5a9",
        "yellow": "#d9dbdc",
    },
    "tokyo-night": {
        "mode": "dark",
        "accent": "#7aa2f7",
        "background": "#1a1b26",
        "lighter_background": "#24283b",
        "foreground": "#a9b1d6",
        "red": "#f7768e",
        "green": "#9ece6a",
        "yellow": "#e0af68",
    },
}


def write_fixture_themes(base: Path):
    """Omarchy-style theme dirs (NAME/colors.toml) from REPRESENTATIVE_THEMES, so theme tests
    never depend on an omarchy checkout beside this repo."""
    for name, colors in REPRESENTATIVE_THEMES.items():
        d = base / name
        d.mkdir(parents=True)
        (d / "colors.toml").write_text("".join(f'{k} = "{v}"\n' for k, v in colors.items()))
        if colors.get("mode") == "light":
            (d / "light.mode").touch()
    return base


_THEMES_TMP = tempfile.TemporaryDirectory()
FIXTURE_THEMES = write_fixture_themes(Path(_THEMES_TMP.name))


def load_theme_dict(name):
    path = FIXTURE_THEMES / name / "colors.toml"
    return gui.parse_colors_toml(path.read_text()), path.parent


def parse_css_rules(css):
    """Return list of ([selector, ...], body) parsed from generated GTK CSS."""
    rules = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css):
        selectors = [s.strip() for s in match.group(1).split(",") if s.strip()]
        rules.append((selectors, match.group(2).strip()))
    return rules


def make_fake_gi():
    """Build a minimal stub gi/Gtk/Adw/GLib/Pango module graph for testing Window."""
    idle_queue = []
    created = {"app": None, "window": None}

    class _AttrObj:
        def __init__(self, **kwargs):
            self._props = dict(kwargs)
            self._signals = {}
            self._children = []

        def connect(self, sig, cb, *args):
            self._signals.setdefault(sig, []).append((cb, args))

        def emit(self, sig, *args):
            for cb, extra in self._signals.get(sig, []):
                cb(self, *args, *extra)

        def set_property(self, name, val):
            self._props[name] = val

        def get_property(self, name):
            return self._props.get(name)

    class Widget(_AttrObj):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._sensitive = kwargs.get("sensitive", True)
            self._visible = kwargs.get("visible", True)
            self._tooltip = kwargs.get("tooltip_text")
            self._css_classes = list(kwargs.get("css_classes", []))

        def set_sensitive(self, val):
            self._sensitive = bool(val)

        def get_sensitive(self):
            return self._sensitive

        def set_visible(self, val):
            self._visible = bool(val)

        def get_visible(self):
            return self._visible

        def set_tooltip_text(self, val):
            self._tooltip = val

        def get_tooltip_text(self):
            return self._tooltip

        def set_css_classes(self, classes):
            self._css_classes = list(classes)

        def get_css_classes(self):
            return list(self._css_classes)

        def add_controller(self, ctrl):
            self._props.setdefault("controllers", []).append(ctrl)

    class Box(Widget):
        def append(self, child):
            self._children.append(child)

        def remove(self, child):
            if child in self._children:
                self._children.remove(child)

    class Label(Widget):
        def __init__(self, label="", **kwargs):
            super().__init__(label=label, **kwargs)
            self._label = label

        def set_label(self, text):
            self._label = text

        def get_label(self):
            return self._label

    class Button(Widget):
        def __init__(self, label=None, **kwargs):
            super().__init__(**kwargs)
            self._label = label
            self._child = Label(label=label) if label is not None else None

        def set_label(self, text):
            self._label = text
            self._child = Label(label=text) if text is not None else None

        def get_label(self):
            return self._label

        def set_child(self, child):
            self._child = child
            self._label = None

        def get_child(self):
            return self._child

    class ToggleButton(Button):
        def __init__(self, label=None, **kwargs):
            super().__init__(label=label, **kwargs)
            self._active = False
            self._group = None

        def set_group(self, first):
            self._group = first

        def set_active(self, val):
            self._active = bool(val)
            self.emit("toggled")

        def get_active(self):
            return self._active

    class Entry(Widget):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._text = kwargs.get("text", "")

        def set_text(self, text):
            if text is None:
                raise TypeError("Argument 1 does not allow None as a value")
            self._text = text

        def get_text(self):
            return self._text

    class ScrolledWindow(Widget):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._child = kwargs.get("child")

        def get_child(self):
            return self._child

    class ListBox(Widget):
        def append(self, row):
            self._children.append(row)

        def remove(self, row):
            if row in self._children:
                self._children.remove(row)

    class ListBoxRow(Widget):
        pass

    class TextBuffer(_AttrObj):
        def __init__(self):
            super().__init__()
            self._text = ""
            self._insert_mark = object()

        def create_tag(self, name, **kwargs):
            return _AttrObj(name=name, **kwargs)

        def get_end_iter(self):
            return len(self._text)

        def insert(self, _it, text):
            self._text += text

        def insert_with_tags_by_name(self, _it, text, *_tags):
            self._text += text

        def place_cursor(self, _it):
            pass

        def get_insert(self):
            return self._insert_mark

        def set_text(self, text):
            self._text = text

    class TextView(Widget):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._buffer = TextBuffer()

        def get_buffer(self):
            return self._buffer

        def scroll_to_mark(self, *_args):
            pass

    class DropDown(Widget):
        @classmethod
        def new_from_strings(cls, items):
            return cls(items=list(items))

        def __init__(self, items=None, **kwargs):
            super().__init__(**kwargs)
            self._items = items or []
            self._selected = 0

        def set_selected(self, idx):
            self._selected = idx

        def get_selected(self):
            return self._selected

    class ShortcutController(_AttrObj):
        def add_shortcut(self, sc):
            self._children.append(sc)

    class Shortcut(_AttrObj):
        pass

    class ShortcutTrigger:
        @staticmethod
        def parse_string(accel):
            return accel

    class CallbackAction:
        @staticmethod
        def new(cb):
            return cb

    class FileDialog(_AttrObj):
        def select_folder(self, *_args):
            pass

    class CssProvider(_AttrObj):
        def load_from_string(self, _s):
            pass

    class StyleContext:
        @staticmethod
        def remove_provider_for_display(*_args):
            pass

        @staticmethod
        def add_provider_for_display(*_args):
            pass

    class ApplicationWindow(Widget):
        def set_content(self, child):
            self._content = child

        def get_content(self):
            return getattr(self, "_content", None)

        def present(self):
            pass

        def close(self):
            pass

    class Application(_AttrObj):
        def do_startup(self):
            pass

        def get_active_window(self):
            return created["window"]

        def run(self, _argv):
            created["app"] = self
            self.do_startup()
            self.do_activate()
            created["window"] = self.get_active_window() or created["window"]
            return 0

    class HeaderBar(Widget):
        def set_title_widget(self, w):
            self._title_widget = w

        def pack_start(self, w):
            self._children.append(w)

        def pack_end(self, w):
            self._children.append(w)

    class WindowTitle(Widget):
        def set_subtitle(self, text):
            self._subtitle = text

        def get_subtitle(self):
            return getattr(self, "_subtitle", None)

    class Spinner(Widget):
        pass

    class ToastOverlay(Widget):
        def set_child(self, child):
            self._child = child

        def add_toast(self, toast):
            self._props.setdefault("toasts", []).append(toast)

    class Toast(_AttrObj):
        def set_button_label(self, lbl):
            self._props["button_label"] = lbl

    class ToolbarView(Widget):
        def add_top_bar(self, bar):
            self._top_bar = bar

        def set_content(self, child):
            self._content = child

        def get_content(self):
            return getattr(self, "_content", None)

    class AlertDialog(_AttrObj):
        """Records itself in created["dialogs"]; tests answer it with respond()."""

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.responses = {}
            self.appearance = {}
            self.default_response = None
            self.close_response = None
            self.presented = False
            created.setdefault("dialogs", []).append(self)

        def add_response(self, rid, label):
            self.responses[rid] = label

        def set_response_appearance(self, rid, appearance):
            self.appearance[rid] = appearance

        def set_default_response(self, rid):
            self.default_response = rid

        def set_close_response(self, rid):
            self.close_response = rid

        def present(self, *_args):
            self.presented = True

        def respond(self, rid):
            self.emit("response", rid)

    class StyleManager:
        _inst = None

        @classmethod
        def get_default(cls):
            if cls._inst is None:
                cls._inst = cls()
            return cls._inst

        def set_color_scheme(self, _scheme):
            pass

    class GLibError(Exception):
        pass

    def idle_add(fn, *args):
        idle_queue.append((fn, args))
        return len(idle_queue)

    gtk_mod = types.ModuleType("gi.repository.Gtk")
    gtk_mod.Orientation = types.SimpleNamespace(HORIZONTAL=0, VERTICAL=1)
    gtk_mod.Align = types.SimpleNamespace(CENTER=0)
    gtk_mod.PolicyType = types.SimpleNamespace(NEVER=0, AUTOMATIC=1)
    gtk_mod.SelectionMode = types.SimpleNamespace(NONE=0)
    gtk_mod.WrapMode = types.SimpleNamespace(WORD_CHAR=0)
    gtk_mod.ShortcutScope = types.SimpleNamespace(MANAGED=0)
    gtk_mod.STYLE_PROVIDER_PRIORITY_APPLICATION = 600
    gtk_mod.Box = Box
    gtk_mod.Label = Label
    gtk_mod.Button = Button
    gtk_mod.ToggleButton = ToggleButton
    gtk_mod.Entry = Entry
    gtk_mod.ScrolledWindow = ScrolledWindow
    gtk_mod.ListBox = ListBox
    gtk_mod.ListBoxRow = ListBoxRow
    gtk_mod.TextView = TextView
    gtk_mod.DropDown = DropDown
    gtk_mod.ShortcutController = ShortcutController
    gtk_mod.Shortcut = Shortcut
    gtk_mod.ShortcutTrigger = ShortcutTrigger
    gtk_mod.CallbackAction = CallbackAction
    gtk_mod.FileDialog = FileDialog
    gtk_mod.CssProvider = CssProvider
    gtk_mod.StyleContext = StyleContext

    class _WinBase(ApplicationWindow):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            created["window"] = self

    adw_mod = types.ModuleType("gi.repository.Adw")
    adw_mod.ApplicationWindow = _WinBase
    adw_mod.Application = Application
    adw_mod.HeaderBar = HeaderBar
    adw_mod.WindowTitle = WindowTitle
    adw_mod.Spinner = Spinner
    adw_mod.ToastOverlay = ToastOverlay
    adw_mod.Toast = Toast
    adw_mod.ToolbarView = ToolbarView
    adw_mod.AlertDialog = AlertDialog
    adw_mod.StyleManager = StyleManager
    adw_mod.ColorScheme = types.SimpleNamespace(FORCE_LIGHT=1, FORCE_DARK=2, PREFER_DARK=3)
    adw_mod.ResponseAppearance = types.SimpleNamespace(DESTRUCTIVE=1, SUGGESTED=2)

    gdk_mod = types.ModuleType("gi.repository.Gdk")
    gdk_mod.Display = types.SimpleNamespace(get_default=lambda: object())

    gio_mod = types.ModuleType("gi.repository.Gio")
    gio_mod.ApplicationFlags = types.SimpleNamespace(DEFAULT_FLAGS=0)
    gio_mod.FileMonitorFlags = types.SimpleNamespace(NONE=0)
    gio_mod.File = types.SimpleNamespace(
        new_for_path=lambda _p: types.SimpleNamespace(monitor_directory=lambda *_a: _AttrObj())
    )

    glib_mod = types.ModuleType("gi.repository.GLib")
    glib_mod.Error = GLibError
    glib_mod.idle_add = idle_add
    glib_mod.timeout_add = lambda *_a: 1
    glib_mod.timeout_add_seconds = lambda *_a: 1
    glib_mod.source_remove = lambda *_a: True
    glib_mod.markup_escape_text = lambda s: s

    pango_mod = types.ModuleType("gi.repository.Pango")
    pango_mod.EllipsizeMode = types.SimpleNamespace(END=3)
    pango_mod.Weight = types.SimpleNamespace(BOLD=700)

    repo_mod = types.ModuleType("gi.repository")
    repo_mod.Adw = adw_mod
    repo_mod.Gdk = gdk_mod
    repo_mod.Gio = gio_mod
    repo_mod.GLib = glib_mod
    repo_mod.Gtk = gtk_mod
    repo_mod.Pango = pango_mod

    gi_mod = types.ModuleType("gi")
    gi_mod.require_version = lambda *_a: None
    gi_mod.repository = repo_mod

    modules = {
        "gi": gi_mod,
        "gi.repository": repo_mod,
        "gi.repository.Adw": adw_mod,
        "gi.repository.Gdk": gdk_mod,
        "gi.repository.Gio": gio_mod,
        "gi.repository.GLib": glib_mod,
        "gi.repository.Gtk": gtk_mod,
        "gi.repository.Pango": pango_mod,
    }
    return modules, idle_queue, created, gtk_mod, adw_mod, glib_mod, pango_mod


class PaletteAndContrastTests(unittest.TestCase):
    def test_required_themes_meet_wcag_contrast_and_distinct_surfaces(self):
        for name in ("white", "catppuccin-latte", "solitude", "tokyo-night"):
            raw, tdir = load_theme_dict(name)
            with self.subTest(theme=name):
                pal = gui.resolve_palette(raw, theme_dir=tdir)
                self.assertNotEqual(
                    pal["card_bg"],
                    pal["window_bg"],
                    f"{name}: card_bg must differ from window_bg",
                )
                self.assertGreaterEqual(
                    gui.contrast_ratio(pal["accent_bg"], pal["accent_fg"]),
                    4.5,
                    f"{name}: primary/accent button contrast < 4.5:1",
                )
                self.assertGreaterEqual(
                    gui.contrast_ratio(pal["destructive_bg"], pal["destructive_fg"]),
                    4.5,
                    f"{name}: destructive button contrast < 4.5:1",
                )
                for kind in ("success", "warning", "error", "accent", "muted"):
                    self.assertGreaterEqual(
                        gui.contrast_ratio(pal[f"badge_{kind}_bg"], pal[f"badge_{kind}_fg"]),
                        4.5,
                        f"{name}: badge {kind} contrast < 4.5:1",
                    )
                self.assertGreaterEqual(
                    gui.contrast_ratio(pal["entry_bg"], pal["log_err_fg"]),
                    4.5,
                    f"{name}: log error text contrast < 4.5:1",
                )

        sol_pal = gui.resolve_palette(*load_theme_dict("solitude"))
        self.assertEqual(sol_pal["window_bg"], "#101315")
        self.assertNotEqual(sol_pal["card_bg"], sol_pal["window_bg"])

        white_pal = gui.resolve_palette(*load_theme_dict("white"))
        self.assertEqual(white_pal["mode"], "light")
        self.assertEqual(white_pal["window_bg"], "#ffffff")
        self.assertNotEqual(white_pal["card_bg"], "#ffffff")
        self.assertEqual(white_pal["accent_fg"], "#ffffff")

    def test_module_import_is_hermetic(self):
        self.assertEqual(gui.VM, "macos")
        self.assertEqual(gui.ENV_FILE, GUI_HOME / ".config" / "omvm" / "gui.env")
        self.assertTrue(str(gui.HOME).startswith(str(GUI_HOME)))

    def test_all_fixture_themes_parse_from_toml(self):
        files = sorted(FIXTURE_THEMES.glob("*/colors.toml"))
        self.assertEqual(len(files), len(REPRESENTATIVE_THEMES))
        for path in files:
            with self.subTest(theme=path.parent.name):
                raw = gui.parse_colors_toml(path.read_text())
                pal = gui.resolve_palette(raw, theme_dir=path.parent)
                self.assertNotEqual(pal["card_bg"], pal["window_bg"])
                self.assertGreaterEqual(gui.contrast_ratio(pal["accent_bg"], pal["accent_fg"]), 4.5)
                self.assertGreaterEqual(gui.contrast_ratio(pal["destructive_bg"], pal["destructive_fg"]), 4.5)
                for kind in ("success", "warning", "error", "accent", "muted"):
                    self.assertGreaterEqual(
                        gui.contrast_ratio(pal[f"badge_{kind}_bg"], pal[f"badge_{kind}_fg"]),
                        4.5,
                    )

    def test_legacy_palette_keys_and_mode_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            raw = {
                "bg": "#111214",
                "fg": "#dde0e4",
                "color1": "#d55555",
                "color2": "#66bb6a",
                "color3": "#e5c07b",
                "color4": "#528bff",
            }
            pal_dark = gui.resolve_palette(raw, theme_dir=tdir)
            self.assertEqual(pal_dark["mode"], "dark")
            self.assertEqual(pal_dark["background"], "#111214")
            self.assertEqual(pal_dark["foreground"], "#dde0e4")
            self.assertEqual(pal_dark["accent"], "#528bff")

            (tdir / "light.mode").touch()
            pal_lm = gui.resolve_palette(raw, theme_dir=tdir)
            self.assertEqual(pal_lm["mode"], "light")

            pal_lum = gui.resolve_palette({"bg": "#fafafa", "fg": "#202020"})
            self.assertEqual(pal_lum["mode"], "light")

            pal_type = gui.resolve_palette({"theme_type": "dark", "bg": "#fafafa", "fg": "#202020"}, theme_dir=tdir)
            self.assertEqual(pal_type["mode"], "dark")

    def test_css_chrome_and_disabled_buttons_have_no_double_opacity(self):
        css = gui.theme_css(REPRESENTATIVE_THEMES["tokyo-night"], "JetBrainsMono Nerd Font", rounding=0)
        self.assertIn("border-radius: 0px;", css)
        self.assertIn("box-shadow: none;", css)
        self.assertIn("opacity: 1.0;", css)
        self.assertNotIn("opacity: 0.4", css)
        self.assertIn("headerbar {", css)
        self.assertIn("border-bottom: 1px solid", css)

        rounded = gui.theme_css(REPRESENTATIVE_THEMES["white"], "monospace", rounding=6)
        self.assertIn("border-radius: 6px;", rounded)

        self.assertEqual(gui.hypr_rounding(lambda _a, _t: (0, '{"int": 8}', "")), 8)
        self.assertEqual(gui.hypr_rounding(lambda _a, _t: (1, "", "err")), 0)

    def test_disabled_buttons_clear_libadwaita_filter_and_opacity(self):
        css = gui.theme_css(REPRESENTATIVE_THEMES["tokyo-night"], "monospace", rounding=0)
        rules = parse_css_rules(css)
        required_selectors = (
            "button:disabled",
            "button.suggested-action:disabled",
            "button.destructive-action:disabled",
            "button.toggle:disabled",
            "button.toggle:checked:disabled",
        )
        for sel in required_selectors:
            matched = [body for sels, body in rules if sel in sels]
            self.assertTrue(matched, f"missing CSS rule for {sel}")
            self.assertTrue(
                any("filter: none;" in body and "opacity: 1.0;" in body for body in matched),
                f"{sel} must reset both filter: none; and opacity: 1.0; (found {matched})",
            )

    def test_alert_dialog_css_targets_sheet_and_response_buttons_not_dialog_host(self):
        css = gui.theme_css(REPRESENTATIVE_THEMES["tokyo-night"], "monospace", rounding=0)
        rules = parse_css_rules(css)

        for sels, body in rules:
            if "border:" in body or "background:" in body:
                for forbidden in ("dialog", "alertdialog", "window.dialog"):
                    self.assertNotIn(
                        forbidden,
                        sels,
                        f"broad selector {forbidden!r} must not receive border/background: {sels}",
                    )

        popover_rules = [body for sels, body in rules if "popover > contents" in sels]
        self.assertTrue(popover_rules)
        self.assertIn("border: 2px solid", popover_rules[0])
        self.assertIn("border-radius: 0px;", popover_rules[0])

        sheet_rules = [
            body
            for sels, body in rules
            if "dialog.alert sheet" in sels and "dialog-host > dialog.alert sheet" in sels
        ]
        self.assertTrue(sheet_rules, "expected dialog-host > dialog.alert sheet and dialog.alert sheet rule")
        for prop in ("background:", "color:", "border: 2px solid", "border-radius: 0px;", "box-shadow: none;", "outline: none;"):
            self.assertIn(prop, sheet_rules[0])

        resp_rules = [body for sels, body in rules if "dialog.alert .response-area > button" in sels]
        self.assertTrue(resp_rules, "expected dialog.alert .response-area > button rule")
        self.assertIn("border-radius: 0px;", resp_rules[0])
        self.assertIn("border: 1px solid", resp_rules[0])
        self.assertIn("background:", resp_rules[0])

        rounded_rules = parse_css_rules(gui.theme_css(REPRESENTATIVE_THEMES["white"], "monospace", rounding=6))
        rounded_resp = [body for sels, body in rounded_rules if "dialog.alert .response-area > button" in sels]
        self.assertIn("border-radius: 6px;", rounded_resp[0])

        card_rules = [body for sels, body in rules if ".omvm-card" in sels]
        self.assertIn("padding: 8px 10px;", card_rules[0])
        col_scroll = [body for sels, body in rules if "scrolledwindow.omvm-col-scroll" in sels]
        self.assertTrue(col_scroll)
        self.assertIn("border: none;", col_scroll[0])


class SepStatusTests(unittest.TestCase):
    """The card's readiness comes from `omvm apple-services status NAME` (tested in
    test_apple_services_status.py); the GUI only runs it and parses the JSON."""

    def sample(self, **kw):
        info = {"vm": "macos", "tier": "basic", "action": "enable", "actionable": True,
                "button_label": "Enable SEP", "badge_text": "Basic", "badge_kind": "muted",
                "subtitle": "Ready to enable", "details": "SEP ok · UID1 ok · QEMU ok · Enrolled ok"}
        info.update(kw)
        return info

    def test_probe_runs_only_the_cli_status_verb(self):
        calls = []

        def fake_run(argv, timeout=30):
            calls.append(list(argv))
            return 0, json.dumps(self.sample()), ""
        res = gui.probe_sep("vm1", run_fn=fake_run)
        self.assertEqual(calls, [[gui.omvm_bin(), "apple-services", "status", "vm1"]])
        self.assertEqual(res["action"], "enable")
        self.assertTrue(res["actionable"])
        # The GUI no longer reads host files or runs sudo/virsh itself.
        text = GUI_PATH.read_text()
        for gone in ("omvm-apple-helpers", "identity-provider.json", "/proc/device-tree",
                     "apple-helpers.json", '"sudo"'):
            self.assertNotIn(gone, text)

    def test_failures_become_an_unactionable_error_card(self):
        for rc, out, err in ((1, "", "error: invalid OMVM_TIER='x' (expected 'basic' or 'apple-services')"),
                             (124, "", "timed out after 30s"),
                             (0, "not json", ""),
                             (0, json.dumps({"tier": "basic"}), ""),
                             (0, json.dumps([1, 2]), "")):
            with self.subTest(rc=rc, out=out):
                res = gui.parse_sep_status("vm1", rc, out, err)
                self.assertEqual(res["action"], "error")
                self.assertFalse(res["actionable"])
                self.assertIn("unavailable", res["subtitle"])
        self.assertIn("invalid OMVM_TIER", gui.parse_sep_status("vm1", 1, "", "error: invalid OMVM_TIER='x'")["subtitle"])

    def test_actionable_only_for_known_actions(self):
        for action in ("unknown", "unsupported", "enable_blocked", "not_defined", "bogus"):
            with self.subTest(action=action):
                res = gui.parse_sep_status("vm1", 0, json.dumps(self.sample(action=action, actionable=True)))
                self.assertFalse(res["actionable"])
        res = gui.parse_sep_status("vm1", 0, json.dumps(self.sample(action="enable", actionable=False)))
        self.assertFalse(res["actionable"])


class MiscAndLegacyRemovalTests(unittest.TestCase):
    def test_redact_hides_credential_lines_only(self):
        """The on-screen log shows command output through redact(): a line that may carry a
        credential is replaced whole, every other line is kept as it is."""
        hidden = "[line hidden: may contain credentials]"
        for line in ("Password: hunter2", "export PASSWD=x", "creds.json written",
                     "running omvm-webui-login", "Saved credentials to ~/.netrc",
                     "curl -u admin:s3cret https://host/", "PASSWORD reset"):
            with self.subTest(line=line):
                self.assertEqual(gui.redact(f"before\n{line}\nafter"), f"before\n{hidden}\nafter")
        plain = "==> starting macos\n  ✓ macos: basic tier\ncurl -u-flag-less https://host/"
        self.assertEqual(gui.redact(plain), plain)
        self.assertEqual(gui.redact(""), "")

    def _selftest(self, platform, run_fn, sep, defined=(), lookup=None, virsh_run=None,
                  which=lambda cmd, path=None: f"/usr/bin/{cmd}"):
        """Run gui.selftest() with every external program mocked; -> (rc, output).
        `defined` is a successful domain lookup; `lookup` injects another (names|None, detail);
        `virsh_run` instead fakes subprocess.run so the real domain_lookup() parses it."""
        import io
        buf = io.StringIO()
        with ExitStack() as ctx:
            ctx.enter_context(mock.patch.object(gui.sys, "platform", platform))
            ctx.enter_context(mock.patch.object(gui.shutil, "which", side_effect=which))
            if virsh_run is None:
                ctx.enter_context(mock.patch.object(
                    gui, "domain_lookup",
                    return_value=lookup or (sorted(defined), f"{len(defined)} session domains")))
            ctx.enter_context(mock.patch.object(gui, "run_sync", side_effect=run_fn))
            ctx.enter_context(mock.patch.object(gui, "probe_sep", side_effect=lambda vm, run_fn=None: dict(sep)))
            ctx.enter_context(mock.patch("subprocess.run", side_effect=virsh_run or
                                         AssertionError("no live commands")))
            ctx.enter_context(mock.patch("subprocess.Popen", side_effect=AssertionError("no live commands")))
            ctx.enter_context(mock.patch("sys.stdout", buf))
            rc = gui.selftest()
        return rc, buf.getvalue()

    def test_watchdog_parser_and_selftest_accept_local_mode_rc4(self):
        self.assertEqual(gui.parse_watchdog(0, "active", ""), (True, "active"))
        self.assertEqual(gui.parse_watchdog(3, "inactive", ""), (True, "inactive"))
        self.assertEqual(
            gui.parse_watchdog(4, "inactive", f"Unit {gui.WATCHDOG} could not be found."),
            (True, "not installed (local mode)"),
        )
        self.assertEqual(gui.parse_watchdog(1, "", "failed"), (False, "failed"))

        def fake_run(argv, timeout=30):
            if len(argv) >= 2 and argv[1] == "help":
                return 0, "  omvm start|stop|restart|pause|resume NAME\n  omvm mode NAME\n  omvm show [NAME]\n", ""
            if "domstate" in argv:
                return 0, "running", ""
            if len(argv) >= 2 and argv[1] == "mode":
                return 0, "local", ""
            if len(argv) >= 2 and argv[1] == "perf":
                return 0, "always\n  governor schedutil, power AC, local VMs: none\n", ""
            if argv[:3] == ["systemctl", "--user", "is-active"]:
                return 4, "inactive", f"Unit {gui.WATCHDOG} could not be found."
            if argv[0] == "lsusb":
                return 0, "", ""
            if argv[0] == "fc-match":
                return 0, "monospace", ""
            return 0, "", ""

        fake_sep = {
            "tier": "basic",
            "action": "import",
            "button_label": "Import (Terminal)",
            "subtitle": "Needs one-time import + reboot: SEP identity",
        }
        rc, out = self._selftest("linux", fake_run, fake_sep, defined=[gui.VM])
        self.assertEqual(rc, 0, out)
        self.assertIn(f"ok  watchdog: {gui.WATCHDOG} not installed (local mode)", out)
        self.assertNotIn("FAIL watchdog", out)

    @staticmethod
    def _no_guest_run(help_rc=0, help_err=""):
        """A Linux host where omvm works but no libvirt guest is defined."""
        def run(argv, timeout=30):
            if len(argv) >= 2 and argv[1] == "help":
                if help_rc:
                    return help_rc, "", help_err
                return 0, "  omvm start|stop|restart|pause|resume NAME\n  omvm mode NAME\n", ""
            if "domstate" in argv:
                return 1, "", f"error: failed to get domain '{gui.VM}'"
            if len(argv) >= 2 and argv[1] == "mode":
                return 1, "", f"error: {gui.VM}: no such VM"
            if len(argv) >= 2 and argv[1] == "perf":
                return 1, "", "error: perf unavailable"
            if argv[:3] == ["systemctl", "--user", "is-active"]:
                return 4, "inactive", f"Unit {gui.WATCHDOG} could not be found."
            if argv[0] == "lsusb":
                return 1, "", ""
            return 0, "", ""
        return run

    def test_selftest_passes_on_linux_with_no_defined_guests(self):
        # `omvm apple-services status NAME` exits 0 with JSON for an undefined VM
        # (dumpxml fails -> empty XML; share/apple-services-status.py still reports),
        # so the required SEP check holds; only domain-dependent checks relax.
        for sep in ({"tier": "basic", "action": "unsupported", "subtitle": "Unavailable on unknown board"},
                    {"tier": "apple-services", "action": "not_defined",
                     "subtitle": f"{gui.VM} is not a libvirt VM yet (omvm virt {gui.VM})"}):
            with self.subTest(action=sep["action"]):
                rc, out = self._selftest("linux", self._no_guest_run(), sep)
                self.assertEqual(rc, 0, out)
                self.assertIn("warn virsh domstate", out)
                self.assertIn("ok  SEP status", out)
                self.assertNotIn("FAIL", out)

    def test_selftest_still_fails_on_linux_when_sep_status_errors(self):
        # A failing status command is a broken supported feature, not an optional probe.
        sep = gui.sep_unavailable(gui.VM, "omvm: apple-services: unknown command")
        rc, out = self._selftest("linux", self._no_guest_run(), sep)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL SEP status", out)

    def test_selftest_shows_omvm_help_error_where_it_is_required(self):
        run = self._no_guest_run(help_rc=127, help_err="/usr/bin/omvm: No such file or directory")
        sep = {"tier": "basic", "action": "unsupported", "subtitle": "x"}
        rc, out = self._selftest("linux", run, sep)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL omvm help: rc 127, 0 commands (/usr/bin/omvm: No such file or directory)", out)
        # off Linux it is only a warning, and the reason is still shown
        rc, out = self._selftest("darwin", run, sep)
        self.assertEqual(rc, 0, out)
        self.assertIn("warn omvm help: rc 127, 0 commands (/usr/bin/omvm: No such file or directory)", out)
        # a passing help prints no stray reason
        rc, out = self._selftest("linux", self._no_guest_run(), sep)
        self.assertRegex(out, r"ok  omvm help: rc 0, \d+ commands\n")

    def test_selftest_fails_on_linux_when_virsh_list_fails(self):
        sep = {"tier": "basic", "action": "unsupported", "subtitle": "x"}
        # a broken enumeration used to look like "no guest defined" and the self-test passed
        broken = DomainLookupTests.fake_run(rc=1, stderr="error: failed to connect to the hypervisor")
        rc, out = self._selftest("linux", self._no_guest_run(), sep, virsh_run=broken)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL virsh list: rc 1 (failed to connect to the hypervisor)", out)
        broken = DomainLookupTests.fake_run(rc=1, stdout=f"{gui.VM}\n",
                                            stderr="error: failed to connect to the hypervisor")
        rc, out = self._selftest("linux", self._no_guest_run(), sep, virsh_run=broken)
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL virsh list: rc 1 (failed to connect to the hypervisor)", out)
        # partial stdout naming the VM must not make the guest checks look optional-but-defined
        self.assertIn("warn virsh domstate", out)
        rc, out = self._selftest("linux", self._no_guest_run(), sep, lookup=(None, "timed out after 10s"))
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL virsh list: timed out after 10s", out)

    def test_selftest_virsh_list_is_only_a_warning_off_linux(self):
        sep = {"tier": "basic", "action": "unsupported", "subtitle": "x"}
        broken = DomainLookupTests.fake_run(rc=1, stderr="error: failed to connect to the hypervisor")
        rc, out = self._selftest("darwin", self._no_guest_run(), sep, virsh_run=broken)
        self.assertEqual(rc, 0, out)
        self.assertIn("warn virsh list: rc 1 (failed to connect to the hypervisor)", out)
        # virsh not on PATH: no lookup at all, still just a warning off Linux
        rc, out = self._selftest("darwin", self._no_guest_run(), sep,
                                 virsh_run=AssertionError("virsh must not run"),
                                 which=lambda cmd, path=None: None if cmd == "virsh" else f"/usr/bin/{cmd}")
        self.assertEqual(rc, 0, out)
        self.assertIn("warn virsh list: virsh not on PATH", out)
        # ...but required on Linux
        rc, out = self._selftest("linux", self._no_guest_run(), sep,
                                 virsh_run=AssertionError("virsh must not run"),
                                 which=lambda cmd, path=None: None if cmd == "virsh" else f"/usr/bin/{cmd}")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL virsh list: virsh not on PATH", out)

    def test_selftest_reports_a_good_virsh_list(self):
        sep = {"tier": "basic", "action": "unsupported", "subtitle": "x"}
        rc, out = self._selftest("linux", self._no_guest_run(), sep,
                                 virsh_run=DomainLookupTests.fake_run(stdout="other\n"))
        self.assertEqual(rc, 0, out)
        self.assertIn("ok  virsh list: 1 session domains", out)
        self.assertNotIn("FAIL", out)

    def test_zero_legacy_streaming_strings_in_omvm_gui(self):
        text = GUI_PATH.read_text()
        lower = text.lower()
        for forbidden in ("moon" + "light", "sun" + "shine", "paired_" + "clients", "build_" + "moon" + "light"):
            self.assertNotIn(forbidden, lower, f"bin/omvm-gui must not reference {forbidden}")
        self.assertNotIn("HOSTS =", text)

    def test_terminal_launcher_resolution(self):
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td)
            om_term = bdir / "omarchy-launch-floating-terminal-with-presentation"
            om_term.write_text("#!/bin/sh\n")
            om_term.chmod(0o755)
            argv = gui.terminal_argv("omarchy-macos-vm apple-services enable", {"PATH": str(bdir)})
            self.assertEqual(argv, ["omarchy-launch-floating-terminal-with-presentation",
                                    "omarchy-macos-vm apple-services enable"])

            om_term.unlink()
            ghostty = bdir / "ghostty"
            ghostty.write_text("#!/bin/sh\n")
            ghostty.chmod(0o755)
            argv2 = gui.terminal_argv("echo hi", {"PATH": str(bdir)})
            self.assertEqual(argv2[:3], ["ghostty", "-e", "bash"])

            ghostty.unlink()
            self.assertIsNone(gui.terminal_argv("echo hi", {"PATH": str(bdir)}))


class DomainLookupTests(unittest.TestCase):
    """`virsh list` enumeration: only rc 0 is a domain list; failures are reported, not []."""
    ARGV = gui.VIRSH + ["list", "--name", "--all"]

    @staticmethod
    def fake_run(rc=0, stdout="", stderr=""):
        """An inert subprocess.run stand-in (never starts a process)."""
        return lambda argv, **kw: gui.subprocess.CompletedProcess(argv, rc, stdout, stderr)

    def lookup(self, side_effect):
        """-> (domain_lookup(), domains()) with subprocess.run faked; checks the argv/timeout."""
        with mock.patch.object(gui.subprocess, "run", side_effect=side_effect) as run:
            got, shown = gui.domain_lookup(), gui.domains()
        self.assertEqual(run.call_count, 2)
        for argv, kw in [(c.args[0], c.kwargs) for c in run.call_args_list]:
            self.assertEqual(argv, self.ARGV)
            self.assertEqual(kw.get("timeout"), 10)
        return got, shown

    def test_empty_session_is_a_successful_empty_list(self):
        (names, detail), shown = self.lookup(self.fake_run(stdout=""))
        self.assertEqual((names, shown), ([], []))
        self.assertEqual(detail, "0 session domains")

    def test_names_are_sorted(self):
        (names, detail), shown = self.lookup(self.fake_run(stdout="macos27\n\n macos \n"))
        self.assertEqual(names, ["macos", "macos27"])
        self.assertEqual(shown, ["macos", "macos27"])
        self.assertEqual(detail, "2 session domains")

    def test_nonzero_rc_drops_partial_stdout(self):
        run = self.fake_run(rc=1, stdout="macos\n", stderr="error: failed to connect\nerror: Permission denied")
        (names, detail), shown = self.lookup(run)
        self.assertIsNone(names)
        self.assertEqual(detail, "rc 1 (Permission denied)")
        self.assertEqual(shown, [])

    def test_domains_ignores_partial_stdout_of_a_failed_list(self):
        with mock.patch.object(gui.subprocess, "run",
                               side_effect=self.fake_run(rc=1, stdout="macos\n", stderr="error: x")):
            self.assertEqual(gui.domains(), [])
            self.assertEqual(gui.domains("--state-running", "--state-paused"), [])

    def test_timeout_is_reported(self):
        (names, detail), shown = self.lookup(gui.subprocess.TimeoutExpired(self.ARGV, 10))
        self.assertIsNone(names)
        self.assertEqual(detail, "timed out after 10s")
        self.assertEqual(shown, [])

    def test_missing_virsh_is_reported_unavailable(self):
        (names, detail), shown = self.lookup(FileNotFoundError(2, "No such file or directory", "virsh"))
        self.assertIsNone(names)
        self.assertEqual(detail, "unavailable (No such file or directory)")
        self.assertEqual(shown, [])


class ImportTimeLookupTests(unittest.TestCase):
    """Import with OMVM_VM unset runs pick_vm() -> `virsh list` before the rest of the module."""

    def test_failed_virsh_list_at_import_falls_back_to_macos(self):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw.get("timeout")))
            return gui.subprocess.CompletedProcess(argv, 1, "macos\n", "error: failed to connect")

        mod, _home = _load_gui(omvm_vm=None, run=run)
        self.assertEqual(mod.VM, "macos")
        self.assertNotIn("OMVM_VM", mod.ENV)
        self.assertEqual(calls, [(gui.VIRSH + ["list", "--name", "--state-running", "--state-paused"], 10)])


class GuiWindowRegressionTests(unittest.TestCase):
    def launch_window(self, *, run_sync_fn=None, probe_sep_fn=None):
        modules, idle_queue, created, gtk_mod, adw_mod, glib_mod, pango_mod = make_fake_gi()
        threads = []

        class FakeThread:
            def __init__(self, target=None, daemon=False):
                self._target = target

            def start(self):
                threads.append(self._target)

        def default_run_sync(argv, timeout=30):
            if "domstate" in argv:
                return 0, "running", ""
            if len(argv) >= 2 and argv[1] == "help":
                return 0, "  omvm start|stop|restart|pause|resume NAME\n  omvm show [NAME]\n  omvm mode NAME\n", ""
            if len(argv) >= 2 and argv[1] == "mode":
                return 0, "local", ""
            if len(argv) >= 2 and argv[1] == "perf":
                return 0, "always\n  governor schedutil, power AC, local VMs: none\n", ""
            if argv[0] == "systemctl":
                return 0, "active", ""
            if argv[0] == "lsusb":
                return 0, "", ""
            return 0, "", ""

        default_sep = {
            "vm": "macos",
            "tier": "basic",
            "action": "enable",
            "actionable": True,
            "button_label": "Enable SEP",
            "badge_text": "Basic",
            "badge_kind": "muted",
            "subtitle": "Ready to enable · restarts VM & blocks suspend",
            "details": "SEP ok · UID1 ok · QEMU ok · Enrolled ok",
        }

        def drain():
            while threads or idle_queue:
                while threads:
                    threads.pop(0)()
                while idle_queue:
                    fn, args = idle_queue.pop(0)
                    fn(*args)

        run_fn = run_sync_fn or default_run_sync
        sep_fn = probe_sep_fn or (lambda _vm: dict(default_sep))

        fake_threading = types.SimpleNamespace(Thread=FakeThread)
        ctx = ExitStack()
        # Undo every patch even when setup below raises (closing twice is harmless).
        self.addCleanup(ctx.close)
        self.created = created
        ctx.enter_context(mock.patch.dict(sys.modules, modules))
        ctx.enter_context(mock.patch.object(gui, "domains", return_value=["macos"]))
        ctx.enter_context(mock.patch.object(gui, "run_sync", side_effect=run_fn))
        ctx.enter_context(mock.patch.object(gui, "probe_sep", side_effect=sep_fn))
        ctx.enter_context(mock.patch.object(gui, "notify", return_value=None))
        ctx.enter_context(mock.patch.object(gui, "threading", fake_threading))

        gui.main_gui()
        drain()
        win = created["window"]
        return win, threads, idle_queue, drain, ctx, gtk_mod, adw_mod, glib_mod, pango_mod

    def test_per_button_busy_tracking_does_not_clobber_open_and_action(self):
        win, threads, idle_queue, drain, ctx, gtk_mod, adw_mod, _glib, pango_mod = self.launch_window()
        with ctx:
            self.assertFalse(hasattr(win, "busy_btn"))
            win.state = "running"
            win.features = {"show", "start", "stop", "restart", "pause", "resume"}
            win.render_state()
            self.assertTrue(win.btn_open.get_sensitive())

            # Start open_desktop (`omvm show`) and leave its worker thread pending.
            win.open_desktop()
            self.assertTrue(win.opening)
            self.assertIn(win.btn_open, win._btn_orig)
            self.assertFalse(win.btn_open.get_sensitive())
            open_child = win.btn_open.get_child()
            self.assertIsInstance(open_child, gtk_mod.Box)
            self.assertTrue(any(isinstance(c, adw_mod.Spinner) for c in open_child._children))
            open_lbl = next(c for c in open_child._children if isinstance(c, gtk_mod.Label))
            self.assertEqual(open_lbl._props.get("ellipsize"), pango_mod.EllipsizeMode.END)
            self.assertLessEqual(open_lbl._props.get("max_width_chars"), 8)

            # Begin a concurrent lifecycle action (`stop`); must not restore or clobber btn_open.
            win.begin_action("stop", win.btn["stop"], "Stopping…")
            self.assertIn(win.btn_open, win._btn_orig)
            self.assertIn(win.btn["stop"], win._btn_orig)
            self.assertIs(win.btn_open.get_child(), open_child)
            self.assertFalse(win.btn_open.get_sensitive())
            self.assertFalse(win.btn["stop"].get_sensitive())

            # Finish ONLY open_desktop while action=="stop" is still active.
            open_worker = threads.pop(0)
            open_worker()
            while idle_queue:
                fn, args = idle_queue.pop(0)
                fn(*args)
            self.assertFalse(win.opening)
            self.assertNotIn(win.btn_open, win._btn_orig)
            self.assertEqual(win.btn_open.get_label(), "Open Desktop")
            self.assertFalse(win.btn_open.get_sensitive(), "btn_open stays disabled while action=='stop'")
            self.assertIn(win.btn["stop"], win._btn_orig)

            # Finish the lifecycle action; btn["stop"] and btn_open return to normal sensitivity.
            win.end_action()
            drain()
            self.assertNotIn(win.btn["stop"], win._btn_orig)
            self.assertEqual(win.btn["stop"].get_label(), "Stop")
            self.assertTrue(win.btn_open.get_sensitive())

            # Reverse race: end_action runs while open_desktop is still pending.
            win.open_desktop()
            win.begin_action("restart", win.btn["restart"], "Restarting…")
            restart_child = win.btn["restart"].get_child()
            self.assertTrue(any(isinstance(c, adw_mod.Spinner) for c in restart_child._children))
            self.assertFalse(
                any(isinstance(c, gtk_mod.Label) for c in restart_child._children),
                "compact power button must show spinner-only so power_row never widens past 875px",
            )
            self.assertEqual(win.btn["restart"].get_tooltip_text(), "Restarting…")

            win.end_action()
            self.assertTrue(win.opening)
            self.assertIn(win.btn_open, win._btn_orig)
            self.assertFalse(win.btn_open.get_sensitive(), "end_action must not clear active open_desktop")
            self.assertIsNone(win.btn["restart"].get_tooltip_text())
            drain()
            self.assertFalse(win.opening)
            self.assertTrue(win.btn_open.get_sensitive())

    def test_left_column_scrolled_window_and_sep_subtitle_constraints(self):
        win, _threads, _idle, _drain, ctx, gtk_mod, _adw, _glib, pango_mod = self.launch_window()
        with ctx:
            root = win.get_content()._child.get_content()
            left_scroll = root._children[0]
            self.assertIsInstance(left_scroll, gtk_mod.ScrolledWindow)
            self.assertEqual(left_scroll._props.get("hscrollbar_policy"), gtk_mod.PolicyType.NEVER)
            self.assertEqual(left_scroll._props.get("vscrollbar_policy"), gtk_mod.PolicyType.AUTOMATIC)
            self.assertIs(left_scroll._props.get("propagate_natural_height"), False)
            self.assertEqual(left_scroll._props.get("min_content_width"), 410)
            self.assertNotIn("omvm-scroll", left_scroll.get_css_classes())
            self.assertIn("omvm-col-scroll", left_scroll.get_css_classes())

            self.assertIs(win.sep_subtitle._props.get("wrap"), True)
            self.assertEqual(win.sep_subtitle._props.get("lines"), 2)
            self.assertEqual(win.sep_subtitle._props.get("ellipsize"), pango_mod.EllipsizeMode.END)
            self.assertEqual(win.sep_subtitle.get_tooltip_text(), win.sep_info["subtitle"])

    def test_sep_shutdown_sensitivity_and_atomic_switch_tier_update(self):
        phase = {"tier": "basic"}

        def fake_run(argv, timeout=30):
            if "domstate" in argv:
                return 0, "running", ""
            if len(argv) == 4 and argv[1] == "tier":
                phase["tier"] = argv[3]
                return 0, "switched", ""
            if len(argv) >= 2 and argv[1] == "help":
                return 0, "  omvm start|stop|restart|pause|resume NAME\n  omvm show [NAME]\n", ""
            if len(argv) >= 2 and argv[1] == "mode":
                return 0, "local", ""
            if len(argv) >= 2 and argv[1] == "perf":
                return 0, "always\n", ""
            if argv[0] == "systemctl":
                return 0, "active", ""
            return 0, "", ""

        probe_calls = []

        def fake_probe(_vm):
            probe_calls.append(phase["tier"])
            if phase["tier"] == "apple-services":
                return {
                    "vm": "macos",
                    "tier": "apple-services",
                    "action": "disable",
                    "actionable": True,
                    "button_label": "Disable SEP",
                    "badge_text": "Apple Services (SEP)",
                    "badge_kind": "success",
                    "subtitle": "Active · SEP & UID1 ready · blocks suspend",
                    "details": "SEP ok · UID1 ok · QEMU ok · Enrolled ok",
                }
            return {
                "vm": "macos",
                "tier": "basic",
                "action": "enable",
                "actionable": True,
                "button_label": "Enable SEP",
                "badge_text": "Basic",
                "badge_kind": "muted",
                "subtitle": "Ready to enable · restarts VM & blocks suspend",
                "details": "SEP ok · UID1 ok · QEMU ok · Enrolled ok",
            }

        win, threads, idle_queue, drain, ctx, _gtk, _adw, _glib, _pango = self.launch_window(
            run_sync_fn=fake_run, probe_sep_fn=fake_probe
        )
        with ctx:
            # 1) SEP button must stay insensitive while VM is in shutdown.
            win.state = "in shutdown"
            win.action = None
            win.render_state()
            self.assertFalse(win.sep_btn.get_sensitive())
            self.assertFalse(win.btn_open.get_sensitive())

            win.state = "running"
            win.render_state()
            self.assertTrue(win.sep_btn.get_sensitive())

            # 2) switch_tier probes SEP inside worker before finish/end_action -> no stale-label flash.
            label_history = []
            orig_set_label = win.sep_btn.set_label

            def track_set_label(txt):
                label_history.append(txt)
                orig_set_label(txt)

            win.sep_btn.set_label = track_set_label
            probe_calls.clear()

            win.switch_tier("apple-services")
            self.assertEqual(label_history, [])
            # Run ONLY the switch_tier worker thread + finish idle callback first.
            threads.pop(0)()
            self.assertEqual(probe_calls, ["apple-services"], "switch_tier must probe_sep inside worker")
            finish_fn, finish_args = idle_queue.pop(0)
            finish_fn(*finish_args)

            self.assertNotIn("Enable SEP", label_history, "stale 'Enable SEP' label must never flash")
            self.assertEqual(label_history, ["Disable SEP"])
            self.assertEqual(win.sep_btn.get_label(), "Disable SEP")
            self.assertEqual(win.tier, "apple-services")
            self.assertEqual(win.sep_info["action"], "disable")
            drain()

    # ---------------------------------------------------------------- argv + confirm gate
    def strict_window(self, results=None, state="running", sep=None):
        """A window whose run_sync records every argv and fails on any command it doesn't know.
        results: {tuple(argv): (rc, out, err)} for the mutating commands a test expects."""
        results = dict(results or {})
        calls = []
        omvm = gui.omvm_bin()

        def fake_run(argv, timeout=30):
            calls.append(list(argv))
            key = tuple(argv)
            if key in results:
                return results[key]
            if argv == gui.VIRSH + ["domstate", "macos"]:
                return 0, state, ""
            if argv == [omvm, "help"]:
                return 0, ("  omvm start|stop|restart|pause|resume NAME\n  omvm show [NAME]\n"
                           "  omvm mode NAME\n  omvm share add|remove PATH\n  omvm usb list|attach NAME\n"), ""
            if argv == [omvm, "mode", "macos"]:
                return 0, "local", ""
            if argv == [omvm, "perf"]:
                return 0, "always\n  governor schedutil\n", ""
            if argv == ["systemctl", "--user", "is-active", "omvm-vm@macos.timer"]:
                return 0, "active", ""
            if argv == ["lsusb"]:
                return 0, "Bus 003 Device 004: ID 05ac:12a8 Apple iPhone", ""
            if argv[:1] in (["fc-match"], ["hyprctl"]):
                return 1, "", ""
            raise AssertionError(f"unexpected command from the window: {argv}")

        sep_info = dict(sep or {"vm": "macos", "tier": "basic", "action": "enable", "actionable": True,
                                "button_label": "Enable SEP", "badge_text": "Basic", "badge_kind": "muted",
                                "subtitle": "Ready to enable", "details": ""})
        win, threads, idle, drain, ctx, gtk, adw, glib, pango = self.launch_window(
            run_sync_fn=fake_run, probe_sep_fn=lambda _vm: dict(sep_info))
        win.features = {"start", "stop", "restart", "pause", "resume", "show", "mode", "share", "usb"}
        mutations = lambda: [c for c in calls if not self.read_only(c)]
        calls.clear()
        return win, calls, mutations, drain, ctx

    def read_only(self, argv):
        omvm = gui.omvm_bin()
        return argv in (gui.VIRSH + ["domstate", "macos"], [omvm, "help"], [omvm, "perf"],
                        [omvm, "mode", "macos"], [omvm, "res", "macos"], ["lsusb"],
                        ["systemctl", "--user", "is-active", "omvm-vm@macos.timer"]) or \
            argv[:1] in (["fc-match"], ["hyprctl"])

    def last_dialog(self):
        dialogs = self.created.get("dialogs", [])
        self.assertTrue(dialogs, "expected a confirmation dialog")
        d = dialogs[-1]
        self.assertTrue(d.presented)
        self.assertEqual(d.default_response, "cancel", "Cancel must be the default")
        self.assertEqual(d.close_response, "cancel", "closing the dialog must cancel")
        self.assertIn("cancel", d.responses)
        self.assertIn("ok", d.responses)
        return d

    def assert_gated(self, trigger, expected, drain, mutations):
        """trigger() asks first; Cancel and any other response run nothing; "ok" runs exactly expected."""
        for answer in ("cancel", "close", None):
            trigger()
            d = self.last_dialog()
            if answer:
                d.respond(answer)
            drain()
            self.assertEqual(mutations(), [], f"response {answer!r} must not run anything")
        trigger()
        self.last_dialog().respond("ok")
        drain()
        self.assertEqual(mutations(), expected)

    def test_power_actions_argv_and_confirmation(self):
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window(results={
            (omvm, "stop", "macos"): (0, "", ""), (omvm, "restart", "macos"): (0, "", ""),
            (omvm, "pause", "macos"): (0, "", ""), (omvm, "start", "macos"): (0, "", "")})
        with ctx:
            self.assert_gated(lambda: win.on_power("stop"), [[omvm, "stop", "macos"]], drain, mutations)
            calls.clear()
            self.assert_gated(lambda: win.on_power("restart"), [[omvm, "restart", "macos"]], drain, mutations)
            calls.clear()
            n = len(self.created.get("dialogs", []))
            win.state = "running"
            win.on_power("pause")       # not destructive: no dialog
            drain()
            self.assertEqual(len(self.created.get("dialogs", [])), n)
            self.assertEqual(mutations(), [[omvm, "pause", "macos"]])
            calls.clear()
            win.on_power("start")
            drain()
            self.assertEqual(mutations(), [[omvm, "start", "macos"]])

    def test_pause_from_paused_resumes(self):
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window(
            state="paused", results={(omvm, "resume", "macos"): (0, "", "")})
        with ctx:
            win.state = "paused"
            win.on_power("pause")
            drain()
            self.assertEqual(mutations(), [[omvm, "resume", "macos"]])

    def test_no_second_action_while_one_runs(self):
        """While a power, mode or tier action runs, every other one is ignored: no dialog, no command."""
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window()
        with ctx:
            win.mode = "local"
            win.render_state()
            win.begin_action("restart", win.btn["restart"], "Restarting…")
            calls.clear()
            n = len(self.created.get("dialogs", []))
            for label, trigger in (("start", lambda: win.on_power("start")),
                                   ("pause", lambda: win.on_power("pause")),
                                   ("stop", lambda: win.on_power("stop")),
                                   ("restart", lambda: win.on_power("restart")),
                                   ("mode", lambda: win.on_mode_toggled("remote")),
                                   ("sep", win.on_sep_action)):
                with self.subTest(trigger=label):
                    trigger()
                    drain()
                    self.assertEqual(len(self.created.get("dialogs", [])), n, f"{label} asked while busy")
                    self.assertEqual(mutations(), [], f"{label} ran while busy")
            self.assertEqual(win.action, "restart")

    def test_force_off_is_virsh_destroy_after_confirmation(self):
        win, calls, mutations, drain, ctx = self.strict_window(results={
            tuple(gui.VIRSH + ["destroy", "macos"]): (0, "", "")})
        with ctx:
            self.assert_gated(win.force_off, [gui.VIRSH + ["destroy", "macos"]], drain, mutations)

    def test_failed_stop_offers_force_off_toast(self):
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window(results={
            (omvm, "stop", "macos"): (1, "", "error: macos is still running after 4 min")})
        with ctx:
            win.on_power("stop")
            self.last_dialog().respond("ok")
            drain()
            toast = win.toasts._props["toasts"][-1]
            self.assertIn("macos is still running after 4 min", toast._props["title"])
            self.assertEqual(toast._props.get("button_label"), "Force off")
            self.assertEqual(mutations(), [[omvm, "stop", "macos"]])

    def test_mode_switch_argv_and_confirmation(self):
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window(results={
            (omvm, "mode", "remote", "macos"): (0, "", "")})
        with ctx:
            win.mode = "local"
            self.assert_gated(lambda: win.on_mode_toggled("remote"), [[omvm, "mode", "remote", "macos"]],
                              drain, mutations)

    def test_tier_switch_is_one_omvm_tier_call(self):
        omvm = gui.omvm_bin()
        for action, target in (("disable", "basic"), ("enable", "apple-services")):
            for state in ("running", "shut off"):
                with self.subTest(action=action, state=state):
                    sep = {"vm": "macos", "tier": "basic", "action": action, "actionable": True,
                           "button_label": "x", "badge_text": "x", "badge_kind": "muted",
                           "subtitle": "x", "details": ""}
                    win, calls, mutations, drain, ctx = self.strict_window(
                        state=state, sep=sep,
                        results={(omvm, "tier", "macos", target): (0, f"  ✓ macos: {target} tier", "")})
                    with ctx:
                        win.render_state()
                        self.assertTrue(win.sep_btn.get_sensitive())
                        # The CLI does stop/redefine/start; the window never runs stop/virt/start itself.
                        self.assert_gated(win.on_sep_action, [[omvm, "tier", "macos", target]], drain, mutations)
                        self.assertIn(f"macos: {target} tier", win.toasts._props["toasts"][-1]._props["title"])

    def test_tier_switch_failure_toasts_the_cli_error(self):
        omvm = gui.omvm_bin()
        why = "macos: redefining in the basic tier failed; its definition is unchanged and the VM is now off (omvm start macos)"
        sep = {"vm": "macos", "tier": "apple-services", "action": "disable", "actionable": True,
               "button_label": "Disable SEP", "badge_text": "x", "badge_kind": "muted", "subtitle": "x", "details": ""}
        win, calls, mutations, drain, ctx = self.strict_window(
            sep=sep, results={(omvm, "tier", "macos", "basic"): (1, "==> shutting macos down", f"error: {why}")})
        with ctx:
            win.on_sep_action()
            self.last_dialog().respond("ok")
            drain()
            self.assertEqual(mutations(), [[omvm, "tier", "macos", "basic"]])
            toast = win.toasts._props["toasts"][-1]
            self.assertIn("the VM is now off (omvm start macos)", toast._props["title"])
            self.assertIsNone(win.action)

    def test_unactionable_sep_states_disable_the_button_and_run_nothing(self):
        for action in ("unknown", "unsupported", "enable_blocked", "not_defined", "error"):
            with self.subTest(action=action):
                sep = {"vm": "macos", "tier": "basic", "action": action, "actionable": False,
                       "button_label": "x", "badge_text": "x", "badge_kind": "warning", "subtitle": "x",
                       "details": ""}
                win, calls, mutations, drain, ctx = self.strict_window(sep=sep)
                with ctx:
                    win.render_state()
                    self.assertFalse(win.sep_btn.get_sensitive())
                    n = len(self.created.get("dialogs", []))
                    win.on_sep_action()
                    drain()
                    self.assertEqual(len(self.created.get("dialogs", [])), n)
                    self.assertEqual(mutations(), [])

    def test_enroll_and_import_need_omarchy_macos_vm(self):
        for action in ("enroll", "import"):
            sep = {"vm": "macos", "tier": "basic", "action": action, "actionable": True,
                   "button_label": "x", "badge_text": "x", "badge_kind": "muted", "subtitle": "needs it",
                   "details": ""}
            with self.subTest(action=action, tool="missing"):
                win, calls, mutations, drain, ctx = self.strict_window(sep=sep)
                with ctx, mock.patch.object(gui, "sep_tool_missing", return_value=True), \
                        mock.patch.object(gui.subprocess, "Popen") as popen:
                    win.got_sep(dict(sep, actionable=True))
                    self.assertFalse(win.sep_btn.get_sensitive())
                    self.assertIn("omarchy-macos-vm is not installed", win.sep_subtitle.get_label())
                    n = len(self.created.get("dialogs", []))
                    win.on_sep_action()
                    self.assertEqual(len(self.created.get("dialogs", [])), n, "no dialog without the tool")
                    popen.assert_not_called()
            with self.subTest(action=action, tool="present"):
                win, calls, mutations, drain, ctx = self.strict_window(sep=sep)
                with ctx, mock.patch.object(gui, "sep_tool_missing", return_value=False), \
                        mock.patch.object(gui, "terminal_argv", side_effect=lambda cmd, env=None: ["term", cmd]), \
                        mock.patch.object(gui.subprocess, "Popen") as popen:
                    win.render_state()
                    self.assertTrue(win.sep_btn.get_sensitive())
                    win.on_sep_action()
                    self.last_dialog().respond("cancel")
                    popen.assert_not_called()
                    win.on_sep_action()
                    self.last_dialog().respond("ok")
                    popen.assert_called_once()
                    argv = popen.call_args[0][0]
                    self.assertEqual(argv[0], "term")
                    if action == "enroll":
                        self.assertEqual(argv[1], "OMVM_VM=macos omarchy-macos-vm apple-services enable")
                    else:
                        self.assertEqual(argv[1], gui.SEP_IMPORT_CMD)
                        self.assertIn('omarchy-macos-vm apple-services import "$src"', argv[1])
                        self.assertNotIn("import old-root", argv[1])
                    self.assertEqual(mutations(), [])

    def test_refresh_sep_survives_a_raising_probe(self):
        win, threads, idle, drain, ctx, *_ = self.launch_window(
            probe_sep_fn=mock.Mock(side_effect=RuntimeError("boom")))
        with ctx:
            self.assertEqual(win.busy, 0)
            self.assertFalse(win.spinner.get_visible())
            self.assertEqual(win.sep_info["action"], "error")
            self.assertIn("boom", win.sep_subtitle.get_label())
            self.assertNotEqual(win.sep_btn.get_label(), "Checking…")
            self.assertFalse(win.sep_btn.get_sensitive())

    def test_share_perf_res_usb_argv(self):
        omvm = gui.omvm_bin()
        win, calls, mutations, drain, ctx = self.strict_window(results={
            (omvm, "share", "add", "/srv/shared"): (0, "", ""),
            (omvm, "perf", "ac"): (0, "", ""),
            (omvm, "res", "macos", "2560x1440"): (0, "", ""),
            (omvm, "usb", "attach", "05ac:12a8", "macos"): (0, "", "")})
        with ctx:
            win.share_entry.set_text("/srv/shared")
            win.share("add")
            win.perf = "always"
            win.on_perf_toggled("ac")
            win.res_entry.set_text("2560x1440")
            win.on_res_apply()
            win.res_entry.set_text("not-a-size")
            win.on_res_apply()
            drain()
            self.assertEqual(mutations(), [[omvm, "share", "add", "/srv/shared"], [omvm, "perf", "ac"],
                                           [omvm, "res", "macos", "2560x1440"]])
            calls.clear()
            win.refresh_usb(False)
            drain()
            row = win.usb_list._children[-1]._props["child"]
            btns = row._children[-1]
            attach = next(b for b in btns._children if b.get_label() == "Attach")
            attach.emit("clicked")
            drain()
            self.assertEqual(mutations(), [[omvm, "usb", "attach", "05ac:12a8", "macos"]])

    def test_file_dialog_picked_guards_none_path(self):
        win, _threads, _idle, _drain, ctx, _gtk, _adw, glib_mod, _pango = self.launch_window()
        with ctx:
            win.share_entry.set_text("/existing/share")

            class FakeDlg:
                def __init__(self, result=None, exc=None):
                    self._result = result
                    self._exc = exc

                def select_folder_finish(self, _res):
                    if self._exc is not None:
                        raise self._exc
                    return self._result

            # Non-local URI where get_path() returns None must not crash or clobber entry.
            win._picked(FakeDlg(result=types.SimpleNamespace(get_path=lambda: None)), object())
            self.assertEqual(win.share_entry.get_text(), "/existing/share")

            # Null file return or GLib.Error cancel must leave entry intact.
            win._picked(FakeDlg(result=None), object())
            self.assertEqual(win.share_entry.get_text(), "/existing/share")
            win._picked(FakeDlg(exc=glib_mod.Error("cancelled")), object())
            self.assertEqual(win.share_entry.get_text(), "/existing/share")

            # Valid local path updates share_entry.
            win._picked(FakeDlg(result=types.SimpleNamespace(get_path=lambda: "/tmp/shared")), object())
            self.assertEqual(win.share_entry.get_text(), "/tmp/shared")

    def test_theme_lookups_run_off_ui_thread_and_stale_results_are_dropped(self):
        """apply_theme() must not run fc-match/hyprctl on the GTK thread, and a slow lookup from
        an older theme change must not overwrite the CSS of a newer one."""
        lookups = []
        answers = {"font": "JetBrainsMono Nerd Font", "rounding": "6"}

        def run_fn(argv, timeout=30):
            if argv[0] in ("fc-match", "hyprctl"):
                lookups.append((argv[0], timeout))
                if argv[0] == "fc-match":
                    return 0, answers["font"], ""
                return 0, '{"int": %s}' % answers["rounding"], ""
            return 0, "", ""

        tdir = Path(tempfile.mkdtemp(prefix="omvm-theme-"))
        self.addCleanup(shutil.rmtree, tdir, True)
        (tdir / "theme").mkdir()
        (tdir / "theme" / "colors.toml").write_text(
            "".join(f'{k} = "{v}"\n' for k, v in REPRESENTATIVE_THEMES["tokyo-night"].items()))
        css_calls = []
        real_css = gui.theme_css

        def record_css(pal, font, rounding=None, theme_dir=None):
            css_calls.append((font, rounding, pal.get("window_bg")))
            return real_css(pal, font, rounding=rounding, theme_dir=theme_dir)

        with mock.patch.object(gui, "THEME_DIRS", [tdir]), \
                mock.patch.object(gui, "theme_css", side_effect=record_css):
            win, threads, _idle, drain, ctx, *_ = self.launch_window(run_sync_fn=run_fn)
            with ctx:
                app = self.created["app"]
                # Startup: CSS applied at once with fallbacks, then re-rendered by the async lookup.
                self.assertEqual(css_calls[0][:2], ("monospace", 0))
                self.assertEqual(css_calls[-1][:2], ("JetBrainsMono Nerd Font", 6))
                self.assertTrue(lookups and all(t <= 5 for _cmd, t in lookups), lookups)
                theme_bg = css_calls[-1][2]
                self.assertTrue(theme_bg)

                # Theme change: CSS is rebuilt synchronously with the last known font/rounding,
                # and no subprocess runs until the worker thread does.
                lookups.clear()
                css_calls.clear()
                app.apply_theme()
                self.assertEqual(lookups, [], "apply_theme ran a theme subprocess on the UI thread")
                self.assertEqual(css_calls, [("JetBrainsMono Nerd Font", 6, theme_bg)])
                first_worker = threads.pop()

                # A second change lands before the first lookup finishes.
                app.apply_theme()
                second_worker = threads.pop()
                self.assertEqual(lookups, [])
                css_calls.clear()
                answers.update(font="Newer Mono", rounding="12")
                second_worker()
                answers.update(font="Stale Mono", rounding="3")
                first_worker()  # finishes last, carrying an outdated answer
                drain()
                self.assertEqual([c[:2] for c in css_calls], [("Newer Mono", 12)])
                self.assertEqual((app._font, app._rounding), ("Newer Mono", 12))

                # CSS-unsafe font names fall back; rounding is clamped.
                css_calls.clear()
                answers.update(font='Evil"; } * { color: red', rounding="99")
                app.apply_theme()
                drain()
                self.assertEqual(css_calls[-1][:2], ("monospace", 24))
        self.assertEqual(gui.mono_font(lambda _a, _t: (1, "", "boom")), "monospace")
        self.assertEqual(gui.mono_font(lambda _a, _t: (0, "Iosevka, Iosevka Term", "")), "Iosevka")


if __name__ == "__main__":
    unittest.main()
