"""Inline HSV color picker widget for embedding in the device panel.

InlineColorPicker — a CTkFrame containing:
  • Colour wheel  (hue × saturation, click/drag)
  • Brightness bar (value gradient, click/drag)
  • Preview swatch + hex entry (press Enter to apply)

Fires on_change(RGB) on every colour update.
"""

from __future__ import annotations

import colorsys
import math
import tkinter as tk
from typing import Callable

import customtkinter as ctk
from PIL import Image, ImageDraw, ImageTk

from ..core.color import RGB

try:
    import numpy as np
    _NUMPY = True
except ImportError:
    _NUMPY = False

# ── Theme ────────────────────────────────────────────────────────────────────
_CARD   = "#1E1E1E"
_RAISED = "#252525"
_ACCENT = "#7C3AED"
_TEXT   = "#F1F5F9"
_DIM    = "#64748B"
_BORDER = "#2D2D2D"

# ── Wheel dimensions ─────────────────────────────────────────────────────────
_WD = 180          # wheel diameter
_WR = _WD // 2     # wheel radius
_BW = 22           # brightness bar width
_BH = _WD          # brightness bar height


# ── Wheel image generation ───────────────────────────────────────────────────

def _wheel_np(v: float) -> Image.Image:
    r = _WD / 2
    y_idx, x_idx = np.mgrid[:_WD, :_WD]
    dx = (x_idx - r).astype(float)
    dy = (y_idx - r).astype(float)
    dist = np.hypot(dx, dy)
    mask = dist <= r

    h  = (np.arctan2(dy, dx) / (2.0 * math.pi)) % 1.0
    s  = np.clip(dist / r, 0.0, 1.0)
    i  = (h * 6.0).astype(np.int32) % 6
    f  = h * 6.0 - np.floor(h * 6.0)
    p  = v * (1.0 - s);   q = v * (1.0 - f * s);  t = v * (1.0 - (1.0 - f) * s)
    vv = np.full_like(h, v)

    c  = [i == k for k in range(6)]
    rv = np.select(c, [vv, q,  p,  p,  t,  vv])
    gv = np.select(c, [t,  vv, vv, q,  p,  p ])
    bv = np.select(c, [p,  p,  t,  vv, vv, q ])

    arr       = (np.stack([rv, gv, bv], 2) * 255).clip(0, 255).astype(np.uint8)
    arr[~mask] = [0x1E, 0x1E, 0x1E]
    return Image.fromarray(arr, "RGB")


def _wheel_pil(v: float) -> Image.Image:
    img = Image.new("RGB", (_WD, _WD), (0x1E, 0x1E, 0x1E))
    pix = img.load()
    r   = _WD / 2
    for py in range(_WD):
        for px in range(_WD):
            dx, dy = px - r, py - r
            d = math.hypot(dx, dy)
            if d <= r:
                h      = (math.atan2(dy, dx) / (2.0 * math.pi)) % 1.0
                r_, g_, b_ = colorsys.hsv_to_rgb(h, min(d / r, 1.0), v)
                pix[px, py] = (int(r_*255), int(g_*255), int(b_*255))
    return img


def _make_wheel(v: float) -> Image.Image:
    return _wheel_np(v) if _NUMPY else _wheel_pil(v)


# ── Widget ───────────────────────────────────────────────────────────────────

class InlineColorPicker(ctk.CTkFrame):
    """Embeddable HSV picker. Fires on_change(RGB) on every colour update."""

    def __init__(
        self,
        parent: tk.Misc,
        on_change: Callable[[RGB], None],
        initial_color: RGB | None = None,
    ) -> None:
        super().__init__(parent, fg_color="transparent")
        self._cb = on_change
        self._h  = 0.0
        self._s  = 1.0
        self._v  = 1.0

        if initial_color:
            self._h, self._s, self._v = colorsys.rgb_to_hsv(
                initial_color.r / 255,
                initial_color.g / 255,
                initial_color.b / 255,
            )

        self._wheel_base:  Image.Image | None          = None
        self._cached_v:    float | None                = None
        self._wheel_photo: ImageTk.PhotoImage | None   = None
        self._bar_photo:   ImageTk.PhotoImage | None   = None

        self._build()
        self._refresh_all(fire=False)

    # ── Build ─────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        row = ctk.CTkFrame(self, fg_color="transparent")
        row.pack(anchor=tk.W)

        # Wheel
        ww = ctk.CTkFrame(row, fg_color=_CARD, corner_radius=10,
                          border_width=1, border_color=_BORDER)
        ww.pack(side=tk.LEFT)
        self._wcv = tk.Canvas(ww, width=_WD, height=_WD,
                              bg="#1E1E1E", highlightthickness=0, cursor="crosshair")
        self._wcv.pack(padx=3, pady=3)
        self._wcv.bind("<ButtonPress-1>", self._wheel_press)
        self._wcv.bind("<B1-Motion>",     self._wheel_drag)

        # Brightness bar
        bw = ctk.CTkFrame(row, fg_color=_CARD, corner_radius=10,
                          border_width=1, border_color=_BORDER)
        bw.pack(side=tk.LEFT, padx=(8, 0))
        ctk.CTkLabel(bw, text="V", font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=_DIM).pack(pady=(6, 2))
        self._bcv = tk.Canvas(bw, width=_BW, height=_BH,
                              bg="#1E1E1E", highlightthickness=0,
                              cursor="sb_v_double_arrow")
        self._bcv.pack(padx=6, pady=(0, 8))
        self._bcv.bind("<ButtonPress-1>", self._bar_press)
        self._bcv.bind("<B1-Motion>",     self._bar_drag)

        # Preview + hex
        rp = ctk.CTkFrame(row, fg_color="transparent")
        rp.pack(side=tk.LEFT, padx=(14, 0), anchor=tk.N, pady=3)

        ctk.CTkLabel(rp, text="PREVIEW", font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=_DIM).pack(anchor=tk.W, pady=(4, 4))
        self._swatch = ctk.CTkFrame(rp, width=80, height=48,
                                    corner_radius=8, fg_color="#FFFFFF")
        self._swatch.pack()
        self._swatch.pack_propagate(False)

        ctk.CTkLabel(rp, text="HEX", font=ctk.CTkFont(size=9, weight="bold"),
                     text_color=_DIM).pack(anchor=tk.W, pady=(12, 4))
        self._hex_var = tk.StringVar(value="#FFFFFF")
        he = ctk.CTkEntry(rp, textvariable=self._hex_var, width=96,
                          font=ctk.CTkFont(size=12, family="Courier"),
                          fg_color=_RAISED, border_color=_BORDER, text_color=_TEXT)
        he.pack()
        he.bind("<Return>", self._hex_enter)

    # ── Refresh ───────────────────────────────────────────────────────────────

    def _refresh_wheel(self) -> None:
        if self._cached_v != self._v:
            self._wheel_base = _make_wheel(self._v)
            self._cached_v   = self._v

        img  = self._wheel_base.copy()
        draw = ImageDraw.Draw(img)
        ang  = self._h * 2.0 * math.pi
        rad  = _WR * self._s
        ix   = _WR + int(rad * math.cos(ang))
        iy   = _WR + int(rad * math.sin(ang))
        ro   = 7
        draw.ellipse([ix-ro, iy-ro, ix+ro, iy+ro], outline="#FFFFFF", width=2)
        draw.ellipse([ix-ro+3, iy-ro+3, ix+ro-3, iy+ro-3], outline="#000000", width=1)

        ph = ImageTk.PhotoImage(img)
        self._wheel_photo = ph
        self._wcv.delete("all")
        self._wcv.create_image(0, 0, anchor=tk.NW, image=ph)

    def _refresh_bar(self) -> None:
        img = Image.new("RGB", (_BW, _BH))
        pix = img.load()
        for y in range(_BH):
            v       = 1.0 - y / _BH
            r_, g_, b_ = colorsys.hsv_to_rgb(self._h, self._s, v)
            col     = (int(r_*255), int(g_*255), int(b_*255))
            for x in range(_BW):
                pix[x, y] = col

        draw   = ImageDraw.Draw(img)
        handle = int((1.0 - self._v) * _BH)
        draw.line([(0, handle), (_BW, handle)], fill="#FFFFFF", width=2)
        if handle + 1 < _BH:
            draw.line([(0, handle+1), (_BW, handle+1)], fill="#00000080", width=1)

        ph = ImageTk.PhotoImage(img)
        self._bar_photo = ph
        self._bcv.delete("all")
        self._bcv.create_image(0, 0, anchor=tk.NW, image=ph)

    def _refresh_preview(self) -> None:
        c = self.get_color()
        h = c.to_hex()
        self._swatch.configure(fg_color=h)
        self._hex_var.set(h.upper())

    def _refresh_all(self, fire: bool = True) -> None:
        self._refresh_wheel()
        self._refresh_bar()
        self._refresh_preview()
        if fire:
            self._cb(self.get_color())

    # ── Wheel interaction ─────────────────────────────────────────────────────

    def _wheel_press(self, e: tk.Event) -> None:  self._wheel_update(e.x, e.y)
    def _wheel_drag(self, e: tk.Event)  -> None:  self._wheel_update(e.x, e.y)

    def _wheel_update(self, x: int, y: int) -> None:
        dx, dy   = x - _WR, y - _WR
        self._h  = (math.atan2(dy, dx) / (2.0 * math.pi)) % 1.0
        self._s  = min(math.hypot(dx, dy) / _WR, 1.0)
        self._refresh_all()

    # ── Bar interaction ───────────────────────────────────────────────────────

    def _bar_press(self, e: tk.Event) -> None:  self._bar_update(e.y)
    def _bar_drag(self, e: tk.Event)  -> None:  self._bar_update(e.y)

    def _bar_update(self, y: int) -> None:
        self._v = max(0.0, min(1.0, 1.0 - y / _BH))
        self._refresh_all()

    # ── Hex entry ─────────────────────────────────────────────────────────────

    def _hex_enter(self, _e: tk.Event) -> None:
        raw = self._hex_var.get().strip().lstrip("#")
        if len(raw) != 6:
            return
        try:
            r, g, b = int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)
        except ValueError:
            return
        self._h, self._s, self._v = colorsys.rgb_to_hsv(r/255, g/255, b/255)
        self._refresh_all()

    # ── Public ────────────────────────────────────────────────────────────────

    def get_color(self) -> RGB:
        r, g, b = colorsys.hsv_to_rgb(self._h, self._s, self._v)
        return RGB(round(r*255), round(g*255), round(b*255))

    def set_color(self, rgb: RGB, fire: bool = False) -> None:
        self._h, self._s, self._v = colorsys.rgb_to_hsv(
            rgb.r/255, rgb.g/255, rgb.b/255)
        self._refresh_all(fire=fire)
