"""Tray preset menu follows saves at runtime (fake pystray, no OS tray)."""

import sys
import types

import pytest

from rgbctl.core import presets as presets_mod
from rgbctl.core.presets import Preset
from rgbctl.ui import tray as tray_mod


class FakeMenu:
    """Mirrors pystray 0.19.5: a single callable argument is re-invoked per build."""

    def __init__(self, *items):
        if len(items) == 1 and callable(items[0]):
            self._items = items[0]
        else:
            self._items = tuple(items)

    @property
    def items(self):
        return tuple(self._items()) if callable(self._items) else self._items

    def __iter__(self):
        return iter([i for i in self.items if i.visible])

    def __bool__(self):
        return any(True for _ in self)


class FakeMenuItem:
    def __init__(self, text, action, checked=None, radio=False, default=False,
                 visible=True, enabled=True):
        self.text, self.action, self.default, self._visible = text, action, default, visible

    @property
    def visible(self):
        # pystray: a submenu item is visible only while its submenu has visible items.
        if isinstance(self.action, FakeMenu):
            return self._visible and bool(self.action)
        return self._visible

    def __call__(self, icon):
        if not isinstance(self.action, FakeMenu):
            return self.action(icon, self)


def _render(menu):
    return [(i.text, _render(i.action)) if isinstance(i.action, FakeMenu) else i.text
            for i in menu]


class FakeIcon:
    """Like the Win32 backend: the native menu is built once and cached until
    update_menu() rebuilds it."""

    def __init__(self, name, icon=None, title=None, menu=None):
        self.menu = menu
        self.native = _render(menu)
        self.updates = 0
        self.stopped = False
        self.fail_update = False

    def run(self, setup=None):
        pass

    def update_menu(self):
        if self.fail_update:
            raise OSError("menu rebuild failed")
        self.updates += 1
        self.native = _render(self.menu)

    def stop(self):
        self.stopped = True


class FakeRoot:
    def __init__(self):
        self.calls = []

    def after(self, ms, fn):
        # Tray callbacks must go through root.after (Tk owns the main thread).
        self.calls.append(ms)
        fn()


class FakeApp:
    def __init__(self):
        self.root = FakeRoot()
        self.on_presets_changed = None
        self.applied = []
        self.shown = 0
        self.quit_called = 0

    def apply_preset(self, name, *, manual=False):
        self.applied.append((name, manual))
        return True

    def show(self):
        self.shown += 1

    def quit(self):
        self.quit_called += 1


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(presets_mod, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(presets_mod, "PRESET_DIR", tmp_path / "presets")
    monkeypatch.setattr(presets_mod, "SETTINGS_FILE", tmp_path / "settings.json")
    fake = types.ModuleType("pystray")
    fake.Menu, fake.MenuItem, fake.Icon = FakeMenu, FakeMenuItem, FakeIcon
    monkeypatch.setitem(sys.modules, "pystray", fake)
    monkeypatch.setattr(tray_mod, "_make_icon_image", lambda: object())


def _item(menu, *path):
    items = list(menu)
    for text in path:
        item = next(i for i in items if i.text == text)
        items = list(item.action) if isinstance(item.action, FakeMenu) else items
    return item


def test_tray_registers_its_refresh_on_the_app():
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert app.on_presets_changed == tray.refresh
    tray.refresh()  # before start(): no icon yet, must be a harmless no-op


def test_first_save_appears_in_the_running_tray_menu():
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert tray.start()
    icon = tray._icon
    assert icon.native == ["Open", "Quit"]  # zero presets: submenu hidden

    presets_mod.save(Preset("Evening"))
    assert icon.native == ["Open", "Quit"]  # Windows keeps the cached menu...
    app.on_presets_changed()                # ...until the app reports the save
    assert icon.updates == 1
    assert icon.native == ["Open", ("Load preset", ["Evening"]), "Quit"]

    presets_mod.save(Preset("Day"))
    app.on_presets_changed()
    assert icon.native == ["Open", ("Load preset", ["Day", "Evening"]), "Quit"]


def test_menu_actions_marshal_to_tk():
    presets_mod.save(Preset("Evening"))
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert tray.start()
    menu = tray._icon.menu

    _item(menu, "Load preset", "Evening")(tray._icon)
    assert app.applied == [("Evening", True)]
    _item(menu, "Open")(tray._icon)
    _item(menu, "Quit")(tray._icon)
    assert (app.shown, app.quit_called) == (1, 1)
    assert app.root.calls == [0, 0, 0]


def test_refresh_failure_is_contained():
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert tray.start()
    tray._icon.fail_update = True
    tray.refresh()  # must not raise into the save path


def test_stop_unregisters_and_stops_icon():
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert tray.start()
    tray.stop()
    assert tray._icon.stopped
    assert app.on_presets_changed is None


def test_start_without_pystray_keeps_the_window_only(monkeypatch):
    monkeypatch.setitem(sys.modules, "pystray", None)  # import raises ImportError
    app = FakeApp()
    tray = tray_mod.Tray(app)
    assert not tray.start()
    tray.refresh()
