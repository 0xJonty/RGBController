# rgbctl — lightweight Windows RGB controller

A minimal, OpenRGB-inspired RGB controller for Windows 11. Built to control one specific
rig with the smallest footprint and least input lag possible:

| Device | Transport | Admin |
|---|---|---|
| ASRock X870 Pro RS mobo + Thermalright AIO ARGB | USB HID (Polychrome, VID `26CE`) | no |
| ADATA XPG Lancer Blade DDR5 RAM | SMBus via PawnIO (AMD PIIX4) | **yes** |
| ASRock RX 9070 XT GPU | AMD GPU I2C via ADL | no (needs Adrenalin) |

The GPU is not supported by OpenRGB; its protocol comes from SignalRGB's `ASRock GPU.js`
(OpenRGB MR #5225), driven here over AMD's ADL I2C.

## Design

- **Python + Tkinter + pystray** — tiny bundle, no extra runtime.
- **One backend interface** (`core/device.py`): every device is a `Device` with `Zone`s
  and a single `apply()`. The UI, presets, and the one effect engine never special-case
  hardware — adding a device is one backend class.
- **One effect engine** (`core/engine.py`): static mode writes once and idles at 0% CPU
  (key for the always-on case); animated modes run a single 30 Hz loop for all devices.
- **One-shot + tray hybrid**: `--apply-quit` applies the boot preset and exits (near-zero
  idle RAM); launch the full app only to change settings.

## Run

```bash
pip install -r requirements.txt
python main.pyw                # full window (tray-resident)
python main.pyw --minimized    # start hidden in tray
python main.pyw --apply-quit   # apply startup preset, exit (boot path)

RGBCTL_MOCK=1 python main.pyw  # dev mode with simulated devices (any OS)
```

RAM control additionally needs PawnIO + `SmbusPIIX4.bin` — see [modules/README.md](modules/README.md).

## Build a Windows exe

```bash
python build.py     # PyInstaller --onedir bundle in dist/rgbctl/
```

## Security

This app does kernel-level SMBus I/O and raw GPU I2C; mistakes can corrupt hardware.
The controls below are documented at each call site. See the plan for full rationale.

1. **PawnIO**: use the official *signed* edition. The app refuses to load
   `SmbusPIIX4.bin` unless it matches a pinned SHA-256 (`*.bin.sha256`). Fail closed.
2. **SMBus write allowlist (brick prevention)**: DDR5 SPD lives at `0x50–0x57` on the
   same bus; a stray write can permanently corrupt RAM. `hw/pawnio_smbus.py` rejects
   every write outside `0x70–0x77`, enforced at the lowest method — no caller bypass.
   Verified by `tests/test_smbus_guard.py`.
3. **Least privilege**: USB and GPU need no admin; only RAM SMBus does. The app runs
   unelevated and elevates only for RAM.
4. **Autostart**: a plain non-admin Startup shortcut (`--apply-quit`). No auto-elevated
   scheduled task (Defender flags that; it's an escalation vector).
5. **GPU ADL**: validate ASRock subvendor `0x1849` and probe `0x36` before any write;
   retry-then-skip on ADL bad reads.
6. **Presets**: JSON only (never `pickle`), schema-validated and value-clamped on load.
7. **Save-to-Hardware**: writes DRAM NVRAM flash (finite endurance); explicit action only.
8. **Supply chain**: deps and the PawnIO module are version-pinned with verified hashes.

## Hardware-validation TODO

Protocol constants ported from OpenRGB/frugalRGB/SignalRGB; confirm on the live rig:
- GPU: I2C line + 7-bit→8-bit address convention (`0x36`→`0x6C`) in `hw/adl_i2c.py`.
- Polychrome USB: zone-config parse offsets for the X870 revision.
- ENE DDR5: ADATA XPG register map vs. the AUDA default; use `--diagnostics` style dumps
  if colors look wrong.

## Layout

```
rgbctl/
  core/    device, color+effects, engine, registry, presets
  backends/ polychrome_usb, asrock_gpu_adl, ene_dram_smbus, mock
  hw/      pawnio_smbus (SMBus trust boundary), adl_i2c (GPU)
  ui/      app (window), tray
  main.py  entrypoint (--apply-quit / --minimized / gui)
modules/   SmbusPIIX4.bin + pinned hash (not committed)
tests/     test_smbus_guard.py (security gate)
```
