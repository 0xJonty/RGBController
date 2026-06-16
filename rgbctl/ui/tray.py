"""System tray icon — minimize/close to tray, quick preset loading, open window, quit.

pystray runs its own loop; Tkinter must own the main thread, so the tray runs in a
background thread and marshals window actions back via `root.after`. Optional: if
pystray/Pillow are unavailable the app still works as a plain window (no tray).
"""

from __future__ import annotations

import threading

from ..core import presets as presets_mod


def make_app_icon(size: int = 256):
    """Return a PIL RGBA Image for the app icon at the requested size.

    Design: dark circle bg, purple ring, three RGB LED dots (matches app theme).
    """
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # Dark circular background
    d.ellipse([0, 0, size - 1, size - 1], fill=(30, 30, 30, 255))
    # Purple accent ring
    ring_w = max(2, size // 18)
    ring_pad = max(3, size // 12)
    d.ellipse(
        [ring_pad, ring_pad, size - 1 - ring_pad, size - 1 - ring_pad],
        outline=(124, 58, 237),
        width=ring_w,
    )
    # Three RGB LED dots in a triangle
    dot_r = max(2, size // 10)
    cx, cy = size // 2, size // 2
    off = size // 4
    # Red — top-left
    rx, ry = int(cx - off * 0.45), int(cy - off * 0.35)
    d.ellipse([rx - dot_r, ry - dot_r, rx + dot_r, ry + dot_r], fill=(255, 80, 80))
    # Green — top-right
    gx, gy = int(cx + off * 0.45), int(cy - off * 0.35)
    d.ellipse([gx - dot_r, gy - dot_r, gx + dot_r, gy + dot_r], fill=(80, 210, 110))
    # Blue — bottom-center
    bx, by = cx, int(cy + off * 0.5)
    d.ellipse([bx - dot_r, by - dot_r, bx + dot_r, by + dot_r], fill=(100, 150, 255))
    return img


def _make_icon_image():
    return make_app_icon(64)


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
