"""Main window — OpenRGB-inspired layout: device list on the left, zone cards on the right.

Tkinter (stdlib) keeps the bundle tiny. Layout:
  +------------------+-----------------------------------+
  | Devices          | <Device name>  [bus]              |
  |  > Mobo (USB)    |  +-----------+  +-----------+      |
  |  > RAM  (SMBus)  |  | Logo  [x] |  | AIO   [x] |      |
  |  > GPU  (I2C)    |  | [color]   |  | [color]   |      |
  +------------------+-----------------------------------+
  | Mode (all devices): [static v]  Speed: [---]         |
  +-------------------------------------------------------+
Color edits route through the Engine so static changes apply instantly and animated
modes restart cleanly.
"""

from __future__ import annotations

import tkinter as tk
from tkinter import colorchooser, simpledialog, ttk

from ..core import presets as presets_mod
from ..core.color import MODES, RGB
from ..core.engine import Engine


class App:
    def __init__(self, engine: Engine, start_minimized: bool = False, on_close=None):
        self.engine = engine
        self.on_close = on_close
        self.root = tk.Tk()
        self.root.title("rgbctl")
        self.root.geometry("760x480")
        self.root.minsize(640, 400)
        self._zone_widgets: dict[tuple[str, str], dict] = {}
        self._build()
        if engine.devices:
            self._select_device(engine.devices[0])
        if start_minimized:
            self.root.withdraw()

    # --- layout ---

    def _build(self) -> None:
        # bottom: global mode + speed bar (affects all devices)
        gbar = ttk.Frame(self.root, padding=(8, 4))
        gbar.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Label(gbar, text="Mode (all devices):").pack(side=tk.LEFT)
        self.mode_var = tk.StringVar(value=self.engine.mode)
        mode_cb = ttk.Combobox(gbar, values=list(MODES), textvariable=self.mode_var,
                               state="readonly", width=12)
        mode_cb.pack(side=tk.LEFT, padx=4)
        mode_cb.bind("<<ComboboxSelected>>", lambda e: self._on_mode())
        ttk.Label(gbar, text="Speed:").pack(side=tk.LEFT, padx=(12, 2))
        self.speed_var = tk.IntVar(value=self.engine.speed)
        ttk.Scale(gbar, from_=1, to=10, variable=self.speed_var, orient=tk.HORIZONTAL,
                  length=120, command=lambda e: self._on_mode()).pack(side=tk.LEFT)

        # left: device list
        left = ttk.Frame(self.root, padding=8)
        left.pack(side=tk.LEFT, fill=tk.Y)
        ttk.Label(left, text="Devices", font=("", 11, "bold")).pack(anchor=tk.W)
        self.dev_list = tk.Listbox(left, width=26, activestyle="none", exportselection=False)
        self.dev_list.pack(fill=tk.Y, expand=True, pady=4)
        for d in self.engine.devices:
            self.dev_list.insert(tk.END, f"  {d.name}  [{d.bus}]")
        if not self.engine.devices:
            self.dev_list.insert(tk.END, "  (no devices detected)")
        self.dev_list.bind("<<ListboxSelect>>", self._on_select)

        # preset bar
        pbar = ttk.Frame(left)
        pbar.pack(fill=tk.X, pady=4)
        ttk.Button(pbar, text="Save preset", command=self._save_preset).pack(side=tk.LEFT)
        self.preset_combo = ttk.Combobox(left, values=presets_mod.list_presets(), state="readonly")
        self.preset_combo.pack(fill=tk.X, pady=2)
        ttk.Button(left, text="Load preset", command=self._load_preset).pack(fill=tk.X)

        # right: detail pane
        self.right = ttk.Frame(self.root, padding=12)
        self.right.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close)

    def _select_device(self, device) -> None:
        idx = self.engine.devices.index(device)
        self.dev_list.selection_clear(0, tk.END)
        self.dev_list.selection_set(idx)
        self._render_device(device)

    def _on_select(self, _evt) -> None:
        sel = self.dev_list.curselection()
        if not sel or not self.engine.devices:
            return
        self._render_device(self.engine.devices[sel[0]])

    def _render_device(self, device) -> None:
        for w in self.right.winfo_children():
            w.destroy()
        self._zone_widgets.clear()

        hdr = ttk.Frame(self.right)
        hdr.pack(fill=tk.X)
        ttk.Label(hdr, text=device.name, font=("", 13, "bold")).pack(side=tk.LEFT, anchor=tk.W)
        ttk.Label(hdr, text=f"  [{device.bus}]", foreground="#888").pack(side=tk.LEFT, anchor=tk.W)

        action_bar = ttk.Frame(self.right)
        action_bar.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(action_bar, text="Select All",
                   command=lambda: self._select_all(device)).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(action_bar, text="Pick Color",
                   command=lambda: self._pick_color(device)).pack(side=tk.LEFT)

        # zone cards grid
        grid = ttk.Frame(self.right)
        grid.pack(fill=tk.BOTH, expand=True, pady=8)
        for i, z in enumerate(device.zones):
            self._zone_card(grid, device, z, i)

    def _zone_card(self, parent, device, zone, i) -> None:
        card = ttk.LabelFrame(parent, text=zone.name, padding=8)
        card.grid(row=i // 3, column=i % 3, padx=6, pady=6, sticky="nsew")

        base = self.engine.base[device.id][zone.key]
        swatch = tk.Label(card, width=10, height=2, bg=base.to_hex(), relief="sunken")
        swatch.pack(pady=2)

        enabled = tk.BooleanVar(value=self.engine.enabled[device.id][zone.key])
        ttk.Checkbutton(card, text="Enabled", variable=enabled,
                        command=lambda: self.engine.set_zone_enabled(
                            device.id, zone.key, enabled.get())).pack(anchor=tk.W)

        selected = tk.BooleanVar(value=True)
        ttk.Checkbutton(card, text="Selected", variable=selected).pack(anchor=tk.W)

        if zone.led_count > 1:
            ttk.Label(card, text=f"{zone.led_count} LEDs", foreground="#888").pack(anchor=tk.W)

        self._zone_widgets[(device.id, zone.key)] = {
            "swatch": swatch, "enabled": enabled, "selected": selected,
        }

    # --- actions ---

    def _select_all(self, device) -> None:
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w:
                w["selected"].set(True)

    def _pick_color(self, device) -> None:
        rgb, hexv = colorchooser.askcolor(parent=self.root)
        if rgb is None:
            return
        color = RGB(round(rgb[0]), round(rgb[1]), round(rgb[2]))
        for z in device.zones:
            w = self._zone_widgets.get((device.id, z.key))
            if w and w["selected"].get():
                w["swatch"].configure(bg=color.to_hex())
                self.engine.set_zone_color(device.id, z.key, color)

    def _on_mode(self) -> None:
        self.engine.set_mode(self.mode_var.get(), self.speed_var.get())

    def _save_preset(self) -> None:
        name = simpledialog.askstring("Save preset", "Preset name:", parent=self.root)
        if not name:
            return
        presets_mod.save(self.engine.snapshot_preset(name))
        self.preset_combo.configure(values=presets_mod.list_presets())

    def _load_preset(self) -> None:
        name = self.preset_combo.get()
        if not name:
            return
        p = presets_mod.load(name)
        if p:
            self.engine.apply_preset(p)
            presets_mod.save_last_preset(name)
            sel = self.dev_list.curselection()
            if sel:
                self._render_device(self.engine.devices[sel[0]])

    def _on_window_close(self) -> None:
        # Close-to-tray: hide rather than quit if a tray owner is present.
        if self.on_close:
            self.on_close()
        else:
            self.quit()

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
