"""System tray icon — minimize/close to tray, quick preset loading, open window, quit.

pystray runs its own loop; Tkinter must own the main thread, so the tray runs in a
background thread and marshals window actions back via `root.after`. Optional: if
pystray is unavailable, or the tray icon cannot be built, the app still works as a plain
window (no tray). Pillow itself is not optional: the colour picker imports it.
"""

from __future__ import annotations

import logging
import threading

from ..core import presets as presets_mod

log = logging.getLogger(__name__)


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
        self._icon = None
        # The window calls this after a successful save so the tray lists the new
        # preset without a restart (main.py needs no wiring for it).
        app.on_presets_changed = self.refresh

    def _load_preset(self, name: str) -> None:
        self.app.root.after(0, lambda: self.app.apply_preset(name, manual=True))

    def _preset_items(self):
        import pystray

        # Re-read on every menu rebuild: pystray re-invokes a callable Menu each time it
        # builds the native menu (start, update_menu(), after any item activation).
        return tuple(
            pystray.MenuItem(n, (lambda n: lambda *_: self._load_preset(n))(n))
            for n in presets_mod.list_presets()
        )

    def _build_menu(self):
        import pystray

        return pystray.Menu(
            pystray.MenuItem("Open", lambda *_: self.app.root.after(0, self.app.show),
                             default=True),
            # A submenu item is only visible while its submenu has visible items, so
            # this entry hides itself with zero presets and appears after the first save.
            pystray.MenuItem("Load preset", pystray.Menu(self._preset_items)),
            pystray.MenuItem("Quit", lambda *_: self.app.root.after(0, self.app.quit)),
        )

    def start(self) -> bool:
        """Start the tray thread, or keep the window available without a tray."""
        try:
            import pystray

            self._icon = pystray.Icon("rgbctl", _make_icon_image(), "rgbctl", self._build_menu())
        except Exception:
            return False
        threading.Thread(target=self._icon.run, daemon=True).start()
        return True

    def refresh(self) -> None:
        """Rebuild the native menu. Windows caches it, so external changes need this."""
        if self._icon is None:
            return
        try:
            self._icon.update_menu()
        except Exception:
            # A stale tray menu is cosmetic; never let it fail the save that triggered it.
            log.warning("Could not refresh the tray menu.", exc_info=True)

    def stop(self) -> None:
        if getattr(self.app, "on_presets_changed", None) == self.refresh:
            self.app.on_presets_changed = None
        if self._icon:
            self._icon.stop()
