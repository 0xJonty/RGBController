"""Preset naming (no silent clobbering) and import validation."""

import importlib
import json
import sys
import types

import pytest

import rgbctl.ui
from rgbctl.core import presets as presets_mod
from rgbctl.core.color import RGB
from rgbctl.core.presets import Preset, SavePlan, ZoneState, find_existing, plan_save, safe_name


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(presets_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(presets_mod, "PRESET_DIR", tmp_path / "presets")
    monkeypatch.setattr(presets_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    return tmp_path


def test_punctuation_variants_resolve_to_one_file_and_clash_is_reported():
    assert safe_name("a:b") == safe_name("ab") == "ab"
    assert find_existing("a:b") is None
    presets_mod.save(Preset("ab"))
    assert find_existing("a:b") == "ab"
    assert find_existing(safe_name("a:b")) == "ab"


def test_clash_is_case_insensitive_like_the_windows_file_system():
    presets_mod.save(Preset("Night"))
    assert find_existing("night") == "Night"
    assert find_existing("NIGHT") == "Night"
    assert find_existing("Day") is None


@pytest.mark.parametrize("name", ["CON", "con", "Prn", "aux", "NUL", "COM1", "com9", "LPT1",
                                  "lpt9", "COM¹"])
def test_windows_reserved_device_names_are_avoided(name):
    assert safe_name(name) == f"{name}_"
    assert safe_name(f" {name}. ") == f"{name}_"


@pytest.mark.parametrize("name", ["CONSOLE", "COM10", "COM", "LPT", "NULL", "my CON"])
def test_names_merely_containing_reserved_words_are_kept(name):
    assert safe_name(name) == name


def test_reserved_name_saves_to_a_regular_file(config_dir):
    assert presets_mod.save(Preset("aux")) == "aux_"
    assert (config_dir / "presets" / "aux_.json").is_file()


@pytest.mark.parametrize(("typed", "final"), [
    ("night...", "night"),
    ("a. . .", "a"),
    ("...", "unnamed"),
    ("   ", "unnamed"),
    ("", "unnamed"),
    ("Night / Day", "Night  Day"),
    ("x" * 100, "x" * 64),
    ("a" * 63 + " b", "a" * 63),  # the cap must not leave a trailing space
])
def test_safe_name(typed, final):
    assert safe_name(typed) == final
    assert len(safe_name(typed)) <= presets_mod.MAX_NAME


def test_save_stores_the_final_name_inside_the_file(config_dir):
    assert presets_mod.save(Preset("a:b")) == "ab"
    data = json.loads((config_dir / "presets" / "ab.json").read_text(encoding="utf-8"))
    assert data["name"] == "ab"
    assert presets_mod.load("ab").name == "ab"


def _enabled_after_import(value):
    zone = {"color": "#102030"}
    if value is not ...:
        zone["enabled"] = value
    return Preset.from_json({"zones": {"dev": {"z": zone}}}).zones["dev"]["z"].enabled


@pytest.mark.parametrize(("value", "expected"), [
    (True, True),
    (False, False),
    ("false", False),
    (" FALSE ", False),
    ("true", True),
    ("True", True),
    (0, False),
    (1, True),
    ("garbage", True),
    ("", True),
    ("0", True),
    (None, True),
    ([], True),
    ({}, True),
    (0.0, True),
    (..., True),  # key missing
])
def test_enabled_flag_is_validated_explicitly(value, expected):
    assert _enabled_after_import(value) is expected


def test_round_trip():
    original = Preset(
        name="Evening", mode="breathing", speed=7,
        zones={
            "gpu": {"top": ZoneState(RGB(255, 128, 0), True),
                    "fan": ZoneState(RGB(0, 0, 255), False)},
            "mobo": {"pcb": ZoneState(RGB(1, 2, 3), True)},
        },
    )
    assert presets_mod.save(original) == "Evening"
    assert presets_mod.list_presets() == ["Evening"]
    assert presets_mod.load("Evening") == original
    assert Preset.from_json(original.to_json()) == original


# --- save planning: the dialog must name the file that is actually written ----------

@pytest.mark.parametrize(("existing", "typed", "plan"), [
    (None, "Fresh", SavePlan("Fresh", replaces=False, renamed=False)),
    (None, "  Fresh  ", SavePlan("Fresh", replaces=False, renamed=False)),
    (None, "a:b", SavePlan("ab", replaces=False, renamed=True)),
    (None, "aux", SavePlan("aux_", replaces=False, renamed=True)),
    ("Night", "Night", SavePlan("Night", replaces=True, renamed=False)),
    ("Night", "night", SavePlan("Night", replaces=True, renamed=True)),
    # The reported case: punctuation stripped AND a case-insensitive clash. The final
    # name is the existing spelling, not safe_name("night!") == "night".
    ("Night", "night!", SavePlan("Night", replaces=True, renamed=True)),
    ("Night", "Night!", SavePlan("Night", replaces=True, renamed=True)),
    ("ab", "A:B", SavePlan("ab", replaces=True, renamed=True)),
    ("Night", "Day", SavePlan("Day", replaces=False, renamed=False)),
])
def test_plan_save(existing, typed, plan):
    if existing is not None:
        presets_mod.save(Preset(existing))
    assert plan_save(typed) == plan
    # The plan's name is exactly the file save() writes, and nothing else appears.
    assert presets_mod.save(Preset(plan.final)) == plan.final
    assert presets_mod.list_presets() == sorted({plan.final} | ({existing} - {None}))


class _Answers:
    """Scripted messagebox: records (kind, title, message), returns queued answers."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def _ask(self, kind):
        def ask(title, message, **_kw):
            self.calls.append((kind, title, message))
            return self.answers.pop(0)
        return ask


@pytest.fixture
def save_dialog(monkeypatch):
    """App._save_preset bound to a fake window; Tk/CustomTkinter are stubbed, since the
    test interpreter has no tkinter. Returns run(typed, *answers) -> (answers, self)."""
    tk = types.ModuleType("tkinter")
    messagebox = types.ModuleType("tkinter.messagebox")
    simpledialog = types.ModuleType("tkinter.simpledialog")
    tk.messagebox, tk.simpledialog = messagebox, simpledialog
    ctk = types.ModuleType("customtkinter")
    ctk.set_appearance_mode = ctk.set_default_color_theme = lambda *a, **k: None
    picker = types.ModuleType("rgbctl.ui.color_picker")
    picker.InlineColorPicker = object
    for name, module in {"tkinter": tk, "tkinter.messagebox": messagebox,
                         "tkinter.simpledialog": simpledialog, "customtkinter": ctk,
                         "rgbctl.ui.color_picker": picker}.items():
        monkeypatch.setitem(sys.modules, name, module)
    # Import fresh against the stubs; both entries are removed again on teardown.
    monkeypatch.delitem(sys.modules, "rgbctl.ui.app", raising=False)
    monkeypatch.setattr(rgbctl.ui, "app", None, raising=False)
    app_mod = importlib.import_module("rgbctl.ui.app")

    class Combo:
        value = None

        def configure(self, **_kw):
            pass

        def set(self, value):
            self.value = value

    def run(typed, *answers):
        script = _Answers(*answers)
        monkeypatch.setattr(simpledialog, "askstring", lambda *a, **k: typed, raising=False)
        for kind in ("askyesno", "askokcancel", "showerror"):
            monkeypatch.setattr(messagebox, kind, script._ask(kind), raising=False)
        saved = []
        fake = types.SimpleNamespace(
            root=object(),
            engine=types.SimpleNamespace(
                snapshot_preset=lambda name: Preset(name, mode="breathing")),
            _writes=types.SimpleNamespace(flush_now=lambda: None),
            preset_combo=Combo(),
            scheduler=types.SimpleNamespace(preset_saved=saved.append),
            on_presets_changed=None,
        )
        app_mod.App._save_preset(fake)
        assert script.answers == [], "every scripted answer must be consumed"
        return script.calls, fake, saved

    return run


def test_case_clash_dialog_names_the_existing_spelling_that_is_written(save_dialog):
    presets_mod.save(Preset("Night", mode="static"))
    calls, app, saved = save_dialog("night!", True)
    assert len(calls) == 1
    kind, title, message = calls[0]
    assert (kind, title) == ("askyesno", "Replace preset")
    assert '"night!" will be saved as "Night".' in message
    assert 'A preset named "Night" already exists. Replace it?' in message
    assert '"night"' not in message  # the name that was never written
    assert presets_mod.list_presets() == ["Night"]
    assert presets_mod.load("Night").mode == "breathing"
    assert app.preset_combo.value == "Night" and saved == ["Night"]


def test_exact_name_clash_only_asks_to_replace(save_dialog):
    presets_mod.save(Preset("Night"))
    calls, _app, _saved = save_dialog("Night", True)
    assert calls == [("askyesno", "Replace preset",
                      'A preset named "Night" already exists. Replace it?')]


def test_case_only_clash_is_reported_as_a_rename(save_dialog):
    presets_mod.save(Preset("Night"))
    calls, _app, _saved = save_dialog("night", True)
    assert '"night" will be saved as "Night".' in calls[0][2]
    assert presets_mod.list_presets() == ["Night"]


def test_declining_replace_writes_nothing(save_dialog):
    presets_mod.save(Preset("Night", mode="static"))
    _calls, app, saved = save_dialog("night!", False)
    assert presets_mod.load("Night").mode == "static"
    assert app.preset_combo.value is None and saved == []


def test_rename_without_clash_confirms_the_final_name(save_dialog):
    calls, _app, _saved = save_dialog("a:b", True)
    assert calls == [("askokcancel", "Save preset", '"a:b" will be saved as "ab".')]
    assert presets_mod.list_presets() == ["ab"]


def test_plain_new_name_saves_without_a_dialog(save_dialog):
    calls, _app, saved = save_dialog("  Fresh ")
    assert calls == []
    assert presets_mod.list_presets() == ["Fresh"] and saved == ["Fresh"]
