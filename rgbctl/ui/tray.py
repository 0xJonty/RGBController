"""System tray icon — minimize/close to tray, quick preset loading, open window, quit.

pystray runs its own loop; Tkinter must own the main thread, so the tray runs in a
background thread and marshals window actions back via `root.after`. Optional: if
pystray/Pillow are unavailable the app still works as a plain window (no tray).
"""

from __future__ import annotations

import threading

from ..core import presets as presets_mod


def _make_icon_image():
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # simple RGB rings as the tray glyph
    d.ellipse((8, 8, 56, 56), outline=(255, 0, 0), width=6)
    d.ellipse((18, 18, 46, 46), outline=(0, 255, 0), width=6)
    d.ellipse((26, 26, 38, 38), fill=(0, 0, 255))
    return img


class Tray:
    def __init__(self, app):
        self.app = app
        self.engine = app.engine
        self._icon = None

    def _load_preset(self, name: str):
        def do():
            p = presets_mod.load(name)
            if p:
                self.engine.apply_preset(p)
        self.app.root.after(0, do)

    def _build_menu(self):
        import pystray

        preset_items = [
            pystray.MenuItem(n, (lambda n: lambda *_: self._load_preset(n))(n))
            for n in presets_mod.list_presets()
        ]
        presets_menu = pystray.Menu(*preset_items) if preset_items else None

        items = [
            pystray.MenuItem("Open", lambda *_: self.app.root.after(0, self.app.show),
                             default=True),
        ]
        if presets_menu:
            items.append(pystray.MenuItem("Load preset", presets_menu))
        items.append(pystray.MenuItem("Quit", lambda *_: self._quit()))
        return pystray.Menu(*items)

    def _quit(self):
        if self._icon:
            self._icon.stop()
        self.app.root.after(0, self.app.quit)

    def start(self) -> None:
        """Start tray in a daemon thread. No-op (returns) if pystray missing."""
        try:
            import pystray  # noqa: F401
        except Exception:
            return
        self._icon = __import__("pystray").Icon(
            "rgbctl", _make_icon_image(), "rgbctl", self._build_menu())
        threading.Thread(target=self._icon.run, daemon=True).start()
