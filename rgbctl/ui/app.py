"""Main window — modern dark-mode UI built with CustomTkinter.

Layout:
  +────────────────────+──────────────────────────────────────+
  │ rgbctl             │  Device Name           [USB]         │
  │ RGB Controller     │  ─────────────────────────────────── │
  │ ─────────────────  │  [Select All]  [Pick Color]          │
  │ DEVICES            │                                       │
  │  ● Mobo            │  ┌──────────┐ ┌──────────┐           │
  │    RAM             │  │ Zone A   │ │ Zone B   │           │
  │    GPU             │  │ ████████ │ │ ████████ │           │
  │ ─────────────────  │  │ ☑ Enabled│ │ ☑ Enabled│           │
  │ PRESETS            │  │ ☑ Selected│ │ ☑ Selected│         │
  │  [preset v]        │  └──────────┘ └──────────┘           │
  │  [Save]  [Load]    │                                       │
  │ ─────────────────  │                                       │
  │ MODE               │                                       │
  │  [static v]        │                                       │
  │ SPEED              │                                       │
  │  [──────●──]       │                                       │
  +────────────────────+──────────────────────────────────────+
"""

from __future__ import annotations

import tkinter as tk
from tkinter import colorchooser, simpledialog

import customtkinter as ctk

from ..core import presets as presets_mod
from ..core.color import MODES, RGB
from ..core.engine import Engine

# ── Theme ────────────────────────────────────────────────────────────────────

_BG      = "#121212"
_SURFACE = "#1A1A1A"
_CARD    = "#1E1E1E"
_RAISED  = "#252525"
_ACCENT  = "#7C3AED"
_ACCH    = "#6D28D9"
_TEXT    = "#F1F5F9"
_DIM     = "#64748B"
_BORDER  = "#2D2D2D"
_RADIUS  = 12

ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("dark-blue")


def _sep(parent: ctk.CTkFrame) -> None:
    ctk.CTkFrame(parent, height=1, fg_color=_BORDER).pack(fill=tk.X, padx=12, pady=6)


def _section_label(parent: ctk.CTkFrame, text: str) -> None:
    ctk.CTkLabel(
        parent, text=text,
        font=ctk.CTkFont(size=10, weight="bold"),
        text_color=_DIM,
    ).pack(anchor=tk.W, padx=20, pady=(12, 4))


class App:
    def __init__(self, engine: Engine, start_minimized: bool = False, on_close=None):
        self.engine = engine
        self.on_close = on_close
        self._zone_widgets: dict[tuple[str, str], dict] = {}
        self._dev_buttons: list[ctk.CTkButton] = []
        self._active_device = None

        self.root = ctk.CTk()
        self.root.title("rgbctl")
        self.root.geometry("960x580")
        self.root.minsize(780, 480)
        self.root.configure(fg_color=_BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._build()

        if engine.devices:
            self._select_device(engine.devices[0])
        if start_minimized:
            self.root.withdraw()

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        self._build_sidebar()
        self._build_main()

    def _build_sidebar(self) -> None:
        sb = ctk.CTkFrame(self.root, width=220, corner_radius=0, fg_color=_SURFACE)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        sb.pack_propagate(False)

        # Logo
        ctk.CTkLabel(
            sb, text="rgbctl",
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color=_TEXT,
        ).pack(anchor=tk.W, padx=20, pady=(20, 0))
        ctk.CTkLabel(
            sb, text="RGB Controller",
            font=ctk.CTkFont(size=11),
            text_color=_DIM,
        ).pack(anchor=tk.W, padx=20, pady=(2, 14))

        _sep(sb)

        # Devices
        _section_label(sb, "DEVICES")
        dev_frame = ctk.CTkScrollableFrame(
            sb, fg_color="transparent",
            scrollbar_button_color=_RAISED,
            height=130,
        )
        dev_frame.pack(fill=tk.X, padx=8)

        for d in self.engine.devices:
            btn = ctk.CTkButton(
                dev_frame,
                text=f"  {d.name}",
                font=ctk.CTkFont(size=12),
                anchor="w",
                fg_color="transparent",
                text_color=_DIM,
                hover_color=_RAISED,
                corner_radius=8,
                height=34,
                command=lambda dev=d: self._select_device(dev),
            )
            btn.pack(fill=tk.X, pady=2)
            self._dev_buttons.append(btn)

        if not self.engine.devices:
            ctk.CTkLabel(
                dev_frame, text="No devices detected",
                font=ctk.CTkFont(size=11), text_color=_DIM,
            ).pack(pady=8)

        _sep(sb)

        # Presets
        _section_label(sb, "PRESETS")
        preset_vals = presets_mod.list_presets()
        self.preset_combo = ctk.CTkComboBox(
            sb,
            values=preset_vals if preset_vals else [""],
            fg_color=_RAISED,
            border_color=_BORDER,
            button_color=_ACCENT,
            button_hover_color=_ACCH,
            dropdown_fg_color=_CARD,
            text_color=_TEXT,
            font=ctk.CTkFont(size=12),
            state="readonly",
        )
        self.preset_combo.pack(fill=tk.X, padx=12, pady=(0, 8))

        preset_btns = ctk.CTkFrame(sb, fg_color="transparent")
        preset_btns.pack(fill=tk.X, padx=12)
        ctk.CTkButton(
            preset_btns, text="Save", width=88,
            fg_color=_RAISED, hover_color=_BORDER, text_color=_TEXT,
            font=ctk.CTkFont(size=12), corner_radius=8,
            command=self._save_preset,
        ).pack(side=tk.LEFT, padx=(0, 4))
        ctk.CTkButton(
            preset_btns, text="Load", width=88,
            fg_color=_ACCENT, hover_color=_ACCH, text_color="#FFFFFF",
            font=ctk.CTkFont(size=12), corner_radius=8,
            command=self._load_preset,
        ).pack(side=tk.LEFT)

        _sep(sb)

        # Mode
        _section_label(sb, "MODE")
        self.mode_var = tk.StringVar(value=self.engine.mode)
        ctk.CTkComboBox(
            sb,
            values=list(MODES),
            variable=self.mode_var,
            fg_color=_RAISED,
            border_color=_BORDER,
            button_color=_ACCENT,
            button_hover_color=_ACCH,
            dropdown_fg_color=_CARD,
            text_color=_TEXT,
            font=ctk.CTkFont(size=12),
            state="readonly",
            command=lambda _v: self._on_mode(),
        ).pack(fill=tk.X, padx=12, pady=(0, 10))

        # Speed
        _section_label(sb, "SPEED")
        self.speed_var = tk.IntVar(value=self.engine.speed)
        ctk.CTkSlider(
            sb,
            from_=1, to=10,
            variable=self.speed_var,
            button_color=_ACCENT,
            button_hover_color=_ACCH,
            progress_color=_ACCENT,
            fg_color=_RAISED,
            command=lambda _v: self._on_mode(),
        ).pack(fill=tk.X, padx=16, pady=(0, 20))

    def _build_main(self) -> None:
        self.main = ctk.CTkFrame(self.root, fg_color=_BG, corner_radius=0)
        self.main.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

    # ── Device rendering ──────────────────────────────────────────────────────

    def _select_device(self, device) -> None:
        self._active_device = device
        for i, d in enumerate(self.engine.devices):
            if i >= len(self._dev_buttons):
                break
            if d is device:
                self._dev_buttons[i].configure(
                    fg_color=_ACCENT, text_color="#FFFFFF", hover_color=_ACCH)
            else:
                self._dev_buttons[i].configure(
                    fg_color="transparent", text_color=_DIM, hover_color=_RAISED)
        self._render_device(device)

    def _render_device(self, device) -> None:
        for w in self.main.winfo_children():
            w.destroy()
        self._zone_widgets.clear()

        # Header
        hdr = ctk.CTkFrame(self.main, fg_color="transparent")
        hdr.pack(fill=tk.X, padx=24, pady=(22, 0))

        ctk.CTkLabel(
            hdr, text=device.name,
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=_TEXT,
        ).pack(side=tk.LEFT)

        badge = ctk.CTkFrame(hdr, fg_color=_RAISED, corner_radius=6)
        badge.pack(side=tk.LEFT, padx=10, pady=4)
        ctk.CTkLabel(
            badge, text=device.bus,
            font=ctk.CTkFont(size=11),
            text_color=_DIM,
        ).pack(padx=10, pady=3)

        # Action bar
        actions = ctk.CTkFrame(self.main, fg_color="transparent")
        actions.pack(fill=tk.X, padx=24, pady=(10, 0))

        ctk.CTkButton(
            actions, text="Select All", width=110,
            fg_color=_RAISED, hover_color=_BORDER, text_color=_TEXT,
            font=ctk.CTkFont(size=13), corner_radius=8,
            command=lambda: self._select_all(device),
        ).pack(side=tk.LEFT, padx=(0, 8))

        ctk.CTkButton(
            actions, text="Pick Color", width=120,
            fg_color=_ACCENT, hover_color=_ACCH, text_color="#FFFFFF",
            font=ctk.CTkFont(size=13, weight="bold"), corner_radius=8,
            command=lambda: self._pick_color(device),
        ).pack(side=tk.LEFT)

        # Divider
        ctk.CTkFrame(self.main, height=1, fg_color=_BORDER).pack(
            fill=tk.X, padx=24, pady=14)

        # Scrollable zone grid
        zones_scroll = ctk.CTkScrollableFrame(
            self.main,
            fg_color="transparent",
            scrollbar_button_color=_RAISED,
            scrollbar_button_hover_color=_BORDER,
        )
        zones_scroll.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 16))

        for col in range(3):
            zones_scroll.columnconfigure(col, weight=1)

        for i, z in enumerate(device.zones):
            card = self._zone_card(zones_scroll, device, z)
            card.grid(row=i // 3, column=i % 3, padx=8, pady=8, sticky="nsew")

    def _zone_card(self, parent, device, zone) -> ctk.CTkFrame:
        card = ctk.CTkFrame(
            parent,
            fg_color=_CARD,
            corner_radius=_RADIUS,
            border_width=1,
            border_color=_BORDER,
        )

        ctk.CTkLabel(
            card, text=zone.name,
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=_TEXT,
        ).pack(anchor=tk.W, padx=14, pady=(12, 8))

        base = self.engine.base[device.id][zone.key]
        swatch = ctk.CTkFrame(card, width=80, height=30,
                              corner_radius=6, fg_color=base.to_hex())
        swatch.pack(padx=14, pady=(0, 10), anchor=tk.W)
        swatch.pack_propagate(False)

        enabled = tk.BooleanVar(value=self.engine.enabled[device.id][zone.key])
        ctk.CTkCheckBox(
            card, text="Enabled", variable=enabled,
            font=ctk.CTkFont(size=12), text_color=_TEXT,
            fg_color=_ACCENT, hover_color=_ACCH,
            border_color=_BORDER, checkmark_color="#FFFFFF",
            command=lambda: self.engine.set_zone_enabled(
                device.id, zone.key, enabled.get()),
        ).pack(anchor=tk.W, padx=14, pady=2)

        selected = tk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            card, text="Selected", variable=selected,
            font=ctk.CTkFont(size=12), text_color=_TEXT,
            fg_color=_ACCENT, hover_color=_ACCH,
            border_color=_BORDER, checkmark_color="#FFFFFF",
        ).pack(anchor=tk.W, padx=14, pady=(2, 12))

        if zone.led_count > 1:
            ctk.CTkLabel(
                card, text=f"{zone.led_count} LEDs",
                font=ctk.CTkFont(size=10), text_color=_DIM,
            ).pack(anchor=tk.W, padx=14, pady=(0, 10))

        self._zone_widgets[(device.id, zone.key)] = {
            "swatch": swatch, "enabled": enabled, "selected": selected,
        }
        return card

    # ── Actions ───────────────────────────────────────────────────────────────

    def _select_all(self, device) -> None:
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w:
                w["selected"].set(True)

    def _pick_color(self, device) -> None:
        rgb, _hexv = colorchooser.askcolor(parent=self.root)
        if rgb is None:
            return
        color = RGB(round(rgb[0]), round(rgb[1]), round(rgb[2]))
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w and w["selected"].get():
                w["swatch"].configure(fg_color=color.to_hex())
                self.engine.set_zone_color(device.id, z.key, color)

    def _on_mode(self) -> None:
        self.engine.set_mode(self.mode_var.get(), int(self.speed_var.get()))

    def _save_preset(self) -> None:
        name = simpledialog.askstring("Save preset", "Preset name:", parent=self.root)
        if not name:
            return
        presets_mod.save(self.engine.snapshot_preset(name))
        vals = presets_mod.list_presets()
        self.preset_combo.configure(values=vals if vals else [""])

    def _load_preset(self) -> None:
        name = self.preset_combo.get()
        if not name:
            return
        p = presets_mod.load(name)
        if p:
            self.engine.apply_preset(p)
            presets_mod.save_last_preset(name)
            if self._active_device:
                self._render_device(self._active_device)

    def _on_window_close(self) -> None:
        if self.on_close:
            self.on_close()
        else:
            self.quit()

    # ── Window control ────────────────────────────────────────────────────────

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()

    def hide(self) -> None:
        self.root.withdraw()

    def run(self) -> None:
        self.root.mainloop()

    def quit(self) -> None:
        self.engine.close()
        self.root.quit()
        self.root.destroy()
