"""Main window — modern dark-mode UI built with CustomTkinter.

Layout:
  +────────────────────+─────────────────────────────────────────────────+
  │ rgbctl             │  Device Name               [bus]                │
  │ RGB Controller     │  ──────────────────────────────────────────────  │
  │ ─────────────────  │  [Wheel][Bar]  Preview      ← inline picker     │
  │ DEVICES            │              #FF8000                            │
  │  ● Mobo            │                                                 │
  │    RAM             │  [Select All]                                   │
  │    GPU             │  ──────────────────────────────────────────────  │
  │ ─────────────────  │  ┌──────────┐ ┌──────────┐ ┌──────────┐        │
  │ PRESETS [Schedule…]│  │ Zone A   │ │ Zone B   │ │ Zone C   │        │
  │  [preset v]        │  │ ████████ │ │ ████████ │ │ ████████ │        │
  │  [Save]  [Load]    │  │ ☑ Enabled│ │ ☑ Enabled│ │ ☑ Enabled│        │
  │ ─────────────────  │  │ ☑ Selected│ │ ☑ Selected│ │ ☑ Sel   │        │
  │ MODE               │  └──────────┘ └──────────┘ └──────────┘        │
  │  [static v]        │                                                 │
  │ SPEED              │                                                 │
  │  [──────●──]       │                                                 │
  │                    │                                                 │
  │ Write failed: …    │                                                 │
  +────────────────────+─────────────────────────────────────────────────+

'Schedule…' opens the daily preset-switch editor. The 'Write failed: …' line is pinned
to the bottom of the sidebar and is empty unless a device write is failing.
"""

from __future__ import annotations

import logging
import tkinter as tk
from collections.abc import Callable
from tkinter import messagebox, simpledialog

import customtkinter as ctk

from ..core import presets as presets_mod
from ..core.color import MODES, RGB
from ..core.engine import Engine
from ..core.schedule import DailySchedule, Scheduler, parse_time
from .coalesce import Coalescer
from .color_picker import InlineColorPicker

log = logging.getLogger(__name__)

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
_WARN    = "#FCA5A5"
_RADIUS  = 12

# A picker drag fires far faster than the rig can be written (USB round-trips, the
# GPU's 20 ms inter-zone delay), so writes are coalesced to at most one per window.
_WRITE_COALESCE_MS = 40
_FAILURE_POLL_MS = 500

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
    def __init__(self, engine: Engine, schedule: DailySchedule):
        self.engine = engine
        self.on_close = None
        # Set by the tray so a newly saved preset appears in its menu.
        self.on_presets_changed: Callable[[], None] | None = None
        self.scheduler = Scheduler(schedule, self.apply_preset)
        self._zone_widgets: dict[tuple[str, str], dict] = {}
        self._dev_buttons: list[ctk.CTkButton] = []
        self._active_device = None
        self._color_picker: InlineColorPicker | None = None

        self.root = ctk.CTk()
        self.root.title("rgbctl")
        self.root.geometry("1000x620")
        self.root.minsize(820, 520)
        self.root.configure(fg_color=_BG)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

        self._writes: Coalescer[RGB] = Coalescer(
            self.engine.set_zone_colors, self.root.after, self.root.after_cancel,
            _WRITE_COALESCE_MS,
        )
        self._status_text = ""
        self._status_job: str | None = None

        self._build()

        # Set window/taskbar icon to match the tray icon
        try:
            from PIL import ImageTk
            from .tray import make_app_icon
            _ico = make_app_icon(256)
            self._app_icon = ImageTk.PhotoImage(_ico)
            self.root.iconphoto(True, self._app_icon)
        except Exception:
            pass

        if engine.devices:
            self._select_device(engine.devices[0])
        self._poll_failures()

    # ── Layout ────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        self._build_sidebar()
        self._build_main()

    def _build_sidebar(self) -> None:
        sb = ctk.CTkFrame(self.root, width=220, corner_radius=0, fg_color=_SURFACE)
        sb.pack(side=tk.LEFT, fill=tk.Y)
        sb.pack_propagate(False)

        # Packed first so it keeps its space at the bottom however short the window is.
        # Hardware failures surface here, never as a dialog: the scheduler runs unattended.
        self._status = ctk.CTkLabel(
            sb, text="", text_color=_WARN, font=ctk.CTkFont(size=11),
            wraplength=190, justify="left", anchor="w",
        )
        self._status.pack(side=tk.BOTTOM, fill=tk.X, padx=20, pady=(0, 14))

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
            height=140,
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
        preset_header = ctk.CTkFrame(sb, fg_color="transparent")
        preset_header.pack(fill=tk.X, padx=12, pady=(4, 4))
        ctk.CTkLabel(
            preset_header, text="PRESETS",
            font=ctk.CTkFont(size=10, weight="bold"), text_color=_DIM,
        ).pack(side=tk.LEFT, padx=(8, 0))
        ctk.CTkButton(
            preset_header, text="Schedule…", width=84, height=26,
            fg_color=_RAISED, hover_color=_BORDER, text_color=_TEXT,
            font=ctk.CTkFont(size=12), corner_radius=8, command=self._edit_schedule,
        ).pack(side=tk.RIGHT)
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

        pbtn = ctk.CTkFrame(sb, fg_color="transparent")
        pbtn.pack(fill=tk.X, padx=12)
        ctk.CTkButton(
            pbtn, text="Save", width=88,
            fg_color=_RAISED, hover_color=_BORDER, text_color=_TEXT,
            font=ctk.CTkFont(size=12), corner_radius=8,
            command=self._save_preset,
        ).pack(side=tk.LEFT, padx=(0, 4))
        ctk.CTkButton(
            pbtn, text="Load", width=88,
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
        self._writes.flush_now()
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
        self._color_picker = None

        # Wrap everything in a scrollable main area
        scroll = ctk.CTkScrollableFrame(
            self.main,
            fg_color="transparent",
            scrollbar_button_color=_RAISED,
            scrollbar_button_hover_color=_BORDER,
        )
        scroll.pack(fill=tk.BOTH, expand=True)

        # ── Device header ────────────────────────────────────────────────
        hdr = ctk.CTkFrame(scroll, fg_color="transparent")
        hdr.pack(fill=tk.X, padx=24, pady=(20, 0))

        ctk.CTkLabel(
            hdr, text=device.name,
            font=ctk.CTkFont(size=22, weight="bold"),
            text_color=_TEXT,
        ).pack(side=tk.LEFT)

        badge = ctk.CTkFrame(hdr, fg_color=_RAISED, corner_radius=6)
        badge.pack(side=tk.LEFT, padx=10)
        ctk.CTkLabel(
            badge, text=device.bus,
            font=ctk.CTkFont(size=11),
            text_color=_DIM,
        ).pack(padx=10, pady=3)

        # ── Divider ──────────────────────────────────────────────────────
        ctk.CTkFrame(scroll, height=1, fg_color=_BORDER).pack(
            fill=tk.X, padx=24, pady=(12, 0))

        # ── Inline color picker ───────────────────────────────────────────
        initial = (self.engine.base[device.id][device.zones[0].key]
                   if device.zones else None)

        picker = InlineColorPicker(
            scroll,
            on_change=lambda c: self._apply_color(device, c),
            initial_color=initial,
        )
        picker.pack(anchor=tk.W, padx=24, pady=(16, 0))
        self._color_picker = picker

        # ── Zone controls row ─────────────────────────────────────────────
        zone_hdr = ctk.CTkFrame(scroll, fg_color="transparent")
        zone_hdr.pack(fill=tk.X, padx=24, pady=(16, 0))

        ctk.CTkLabel(
            zone_hdr, text="ZONES",
            font=ctk.CTkFont(size=10, weight="bold"),
            text_color=_DIM,
        ).pack(side=tk.LEFT, anchor=tk.W)

        ctk.CTkButton(
            zone_hdr, text="Select All", width=100,
            fg_color=_RAISED, hover_color=_BORDER, text_color=_TEXT,
            font=ctk.CTkFont(size=12), corner_radius=8,
            command=lambda: self._select_all(device),
        ).pack(side=tk.RIGHT)

        # ── Divider ──────────────────────────────────────────────────────
        ctk.CTkFrame(scroll, height=1, fg_color=_BORDER).pack(
            fill=tk.X, padx=24, pady=(8, 0))

        # ── Zone card grid ────────────────────────────────────────────────
        grid = ctk.CTkFrame(scroll, fg_color="transparent")
        grid.pack(fill=tk.X, padx=16, pady=(8, 20))

        for col in range(3):
            grid.columnconfigure(col, weight=1)

        for i, z in enumerate(device.zones):
            card = self._zone_card(grid, device, z)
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

        base   = self.engine.base[device.id][zone.key]
        swatch = ctk.CTkFrame(card, width=80, height=28,
                               corner_radius=6, fg_color=base.to_hex())
        swatch.pack(padx=14, pady=(0, 10), anchor=tk.W)
        swatch.pack_propagate(False)

        enabled = tk.BooleanVar(value=self.engine.enabled[device.id][zone.key])
        ctk.CTkCheckBox(
            card, text="Enabled", variable=enabled,
            font=ctk.CTkFont(size=12), text_color=_TEXT,
            fg_color=_ACCENT, hover_color=_ACCH,
            border_color=_BORDER, checkmark_color="#FFFFFF",
            command=lambda: self._set_enabled(device, zone.key, enabled.get()),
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

    def _apply_color(self, device, color: RGB) -> None:
        """Called by the inline picker on every colour change.

        Swatches update now; the hardware gets one batched write for all selected
        zones per coalescing window, always ending with the latest color.
        """
        changed: dict[str, RGB] = {}
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w and w["selected"].get():
                w["swatch"].configure(fg_color=color.to_hex())
                changed[z.key] = color
        self._writes.update(device.id, changed)

    def _set_enabled(self, device, zone_key: str, on: bool) -> None:
        self._writes.flush_now()  # keep write order: pending colors land first
        self.engine.set_zone_enabled(device.id, zone_key, on)

    def _select_all(self, device) -> None:
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w:
                w["selected"].set(True)

    def _on_mode(self) -> None:
        mode, speed = self.mode_var.get(), int(self.speed_var.get())
        # The slider fires on every pixel of a drag; only a real change reaches the
        # engine. A mode change restarts it and rewrites the rig; a static speed-only
        # change only records the speed (see Engine.set_mode).
        if (mode, speed) == (self.engine.mode, self.engine.speed):
            return
        self._writes.flush_now()
        self.engine.set_mode(mode, speed)

    def _save_preset(self) -> None:
        typed = simpledialog.askstring("Save preset", "Preset name:", parent=self.root)
        if not typed or not typed.strip():
            return
        typed = typed.strip()
        # Decide the written name first, so every dialog names the file actually saved.
        plan = presets_mod.plan_save(typed)
        renamed = f'"{typed}" will be saved as "{plan.final}".' if plan.renamed else ""
        if plan.replaces:
            replace = f'A preset named "{plan.final}" already exists. Replace it?'
            if not messagebox.askyesno(
                "Replace preset", f"{renamed}\n\n{replace}" if renamed else replace,
                parent=self.root,
            ):
                return
        elif renamed and not messagebox.askokcancel("Save preset", renamed, parent=self.root):
            return
        self._writes.flush_now()  # the snapshot must include the latest picker color
        try:
            name = presets_mod.save(self.engine.snapshot_preset(plan.final))
        except OSError:
            messagebox.showerror("Save preset", "The preset could not be saved.", parent=self.root)
            return
        vals = presets_mod.list_presets()
        self.preset_combo.configure(values=vals if vals else [""])
        self.preset_combo.set(name)
        self.scheduler.preset_saved(name)
        if self.on_presets_changed:
            self.on_presets_changed()

    def _load_preset(self) -> None:
        name = self.preset_combo.get()
        if name and not self.apply_preset(name, manual=True):
            messagebox.showerror("Load preset", "The preset could not be loaded.", parent=self.root)

    def apply_preset(self, name: str, *, manual: bool = False) -> bool:
        preset = presets_mod.load(name)
        if preset is None:
            return False
        # Stale picker colors queued before this load must not overwrite the preset.
        self._writes.discard()
        self.engine.apply_preset(preset)
        if manual:
            self.scheduler.manual_override()
            try:
                presets_mod.save_last_preset(name)
            except OSError:
                log.warning("Could not remember the last loaded preset.", exc_info=True)
        self.preset_combo.set(name)
        self.mode_var.set(self.engine.mode)
        self.speed_var.set(self.engine.speed)
        if self._active_device:
            device = self._active_device
            for zone in device.zones:
                widgets = self._zone_widgets[(device.id, zone.key)]
                widgets["enabled"].set(self.engine.enabled[device.id][zone.key])
                widgets["swatch"].configure(fg_color=self.engine.base[device.id][zone.key].to_hex())
            if self._color_picker and device.zones:
                self._color_picker.set_color(self.engine.base[device.id][device.zones[0].key])
        return True

    def _edit_schedule(self) -> None:
        schedule = self.scheduler.schedule
        names = presets_mod.list_presets()
        dialog = ctk.CTkToplevel(self.root, fg_color=_SURFACE)
        dialog.title("Profile schedule")
        dialog.transient(self.root)
        dialog.resizable(False, False)

        enabled = ctk.CTkCheckBox(
            dialog, text="Switch profiles every day", fg_color=_ACCENT, hover_color=_ACCH,
        )
        enabled.grid(row=0, column=0, columnspan=3, sticky="w", padx=20, pady=(18, 12))
        if schedule.enabled:
            enabled.select()

        ctk.CTkLabel(dialog, text="Profile").grid(row=1, column=1, sticky="w", padx=(12, 8))
        ctk.CTkLabel(dialog, text="Time (24-hour)").grid(
            row=1, column=2, sticky="w", padx=(0, 20),
        )

        fields = []
        for row, label, name, when in (
            (2, "Night", schedule.night_preset, schedule.night_time),
            (3, "Morning", schedule.morning_preset, schedule.morning_time),
        ):
            ctk.CTkLabel(dialog, text=label).grid(row=row, column=0, sticky="w", padx=(20, 0))
            profile = ctk.CTkComboBox(
                dialog, values=names or [""], state="readonly", width=165, border_color=_BORDER,
                button_color=_ACCENT, button_hover_color=_ACCH,
            )
            profile.set(name)
            profile.grid(row=row, column=1, padx=(12, 8), pady=4)
            clock = ctk.CTkEntry(dialog, width=110, border_color=_BORDER)
            clock.insert(0, when.strftime("%H:%M"))
            clock.grid(row=row, column=2, padx=(0, 20), pady=4)
            fields.append((profile, clock))

        status = ctk.CTkLabel(dialog, text="", text_color="#FCA5A5", wraplength=344)
        status.grid(row=4, column=0, columnspan=3, sticky="w", padx=20, pady=(2, 0))
        if schedule.enabled and any(
            name not in names for name in (schedule.night_preset, schedule.morning_preset)
        ):
            status.configure(text="Choose a saved profile for each switch.")

        def save_schedule() -> None:
            (night_profile, night_clock), (morning_profile, morning_clock) = fields
            try:
                updated = DailySchedule(
                    bool(enabled.get()),
                    parse_time(night_clock.get()), night_profile.get(),
                    parse_time(morning_clock.get()), morning_profile.get(),
                )
                if updated.enabled and any(presets_mod.load(name) is None for name in (
                    updated.night_preset, updated.morning_preset,
                )):
                    raise ValueError("Choose a saved, readable profile for each switch.")
                settings = presets_mod.load_settings()
                settings["schedule"] = updated.to_settings()
                presets_mod.save_settings(settings)
            except ValueError as exc:
                status.configure(text=str(exc))
                return
            except OSError:
                status.configure(text="The schedule could not be saved.")
                return
            self.scheduler.update(updated)
            dialog.destroy()

        actions = ctk.CTkFrame(dialog, fg_color="transparent")
        actions.grid(row=5, column=0, columnspan=3, sticky="e", padx=20, pady=(8, 16))
        ctk.CTkButton(
            actions, text="Cancel", width=76, fg_color=_RAISED, hover_color=_BORDER,
            command=dialog.destroy,
        ).pack(side=tk.LEFT, padx=(0, 8))
        ctk.CTkButton(
            actions, text="Save schedule", width=114, fg_color=_ACCENT, hover_color=_ACCH,
            command=save_schedule,
        ).pack(side=tk.LEFT)
        dialog.bind("<Escape>", lambda _event: dialog.destroy())
        dialog.bind("<Return>", lambda _event: save_schedule())
        dialog.wait_visibility()
        dialog.grab_set()
        fields[0][1].focus_set()

    def _poll_failures(self) -> None:
        """Mirror the engine's per-device write outcome into the sidebar status line."""
        failed = self.engine.failures()
        names = [d.name for d in self.engine.devices if d.id in failed]
        names += sorted(i for i in failed if i not in {d.id for d in self.engine.devices})
        text = f"Write failed: {', '.join(names)}" if names else ""
        if text != self._status_text:
            self._status_text = text
            self._status.configure(text=text)
        self._status_job = self.root.after(_FAILURE_POLL_MS, self._poll_failures)

    def _on_window_close(self) -> None:
        if self.on_close:
            self.on_close()
        else:
            self.quit()

    # ── Window control ────────────────────────────────────────────────────────

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide(self) -> None:
        self._writes.flush_now()
        self.root.withdraw()

    def run(self) -> None:
        self.root.mainloop()

    def quit(self) -> None:
        self._writes.flush_now()  # also cancels its timer before the root goes away
        if self._status_job is not None:
            self.root.after_cancel(self._status_job)
            self._status_job = None
        self.root.quit()
        self.root.destroy()
