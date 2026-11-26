# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`rgbctl` — a minimal OpenRGB-style RGB controller. Developed in WSL Ubuntu, **runs on
Windows 11**. Targets one specific rig: ASRock X870 Pro RS mobo + Thermalright AIO (USB
HID), ADATA XPG DDR5 RAM (SMBus via PawnIO), ASRock RX 9070 XT GPU (AMD ADL I2C). The GPU
is unsupported by OpenRGB — its protocol comes from SignalRGB's `ASRock GPU.js` (OpenRGB
MR #5225).

## Commands

```bash
pip install -r requirements.txt

RGBCTL_MOCK=1 python main.pyw     # dev mode, simulated devices — works on Linux/WSL
python main.pyw                   # full window (real hardware, Windows)
python main.pyw --minimized       # start hidden in tray
python main.pyw --apply-quit      # apply the configured startup preset once

python build.py                   # PyInstaller --onedir bundle -> dist/rgbctl/ (Windows)
```

Tests (security gate — verifies the SMBus write allowlist):
```bash
python -m pytest tests/test_smbus_guard.py -q          # needs: pip install pytest
python -m pytest tests/test_smbus_guard.py::test_spd_addresses_blocked -q   # single test
```
pytest is not installed in the dev env by default. The guard can also be exercised
directly via `PawnIOSMBus._guard_write(addr)` if pytest is unavailable.

## Architecture

The whole design exists to keep device-specific code isolated behind one interface so the
UI, presets, and effect engine never branch on hardware. Read these together:

- **`core/device.py`** — the contract. `Backend.detect() -> [Device]`; `Device` has
  `id/name/bus/zones/calibration` + `apply(zone_colors, mode, speed)`. `BaseDevice`
  implements calibration and delegates the wire write to subclass `_write()`. Adding
  hardware = one new `Backend`/`BaseDevice` subclass; nothing else changes.
- **`core/registry.py`** — `detect()` instantiates every backend and wraps each
  `detect()` so a missing DLL / no admin / absent device contributes **zero** devices
  instead of raising. This graceful-degrade is why the app launches anywhere (and why all
  backends import cleanly on Linux despite Windows-only DLLs — the DLL touch is inside
  `detect()`/`open()`, never at import).
- **`core/engine.py`** — the single effect engine. `static` mode writes once and idles at
  0% CPU; animated modes run one 30 Hz background thread that computes each zone's frame
  via `core/color.py` and calls every device's `apply()`. Backends contain **no** effect
  logic. `engine.base`/`engine.enabled` are the source of truth for per-zone state.
- **`core/color.py`** — `RGB` (clamped on construction), `Calibration`, and
  `effect_frame()` (pure function: mode + elapsed time + base color -> tick color).
- **`core/presets.py`** — JSON only, never pickle. `Preset.from_json` validates and
  clamps every field on load (untrusted-input boundary). Stored under `%APPDATA%/rgbctl`.

Backends (`backends/`) each port a real protocol — see the module docstring for the wire
format and its source (OpenRGB / frugalRGB / SignalRGB MR #5225):
- `polychrome_usb.py` (HID VID `0x26CE`) · `asrock_gpu_adl.py` (ADL I2C) ·
  `ene_dram_smbus.py` (PawnIO SMBus) · `mock.py` (gated on `RGBCTL_MOCK=1`).

Transports (`hw/`): `pawnio_smbus.py` (kernel SMBus) and `adl_i2c.py` (GPU I2C ctypes).

UI (`ui/`): `app.py` Tkinter window (device list left, zone cards right); `tray.py`
pystray icon in a daemon thread (Tkinter owns the main thread, so tray actions marshal
back via `root.after`). Both pystray and hidapi are optional — absence degrades, not crashes.

## Security — do not weaken these

This app does kernel SMBus I/O and raw GPU I2C; mistakes can permanently corrupt hardware.
Controls are documented at each call site. The critical invariants:

- **SMBus write allowlist** (`hw/pawnio_smbus.py`): `_guard_write` rejects every write
  outside `0x70–0x77`. DDR5 SPD EEPROM at `0x50–0x57` shares the bus — a stray write can
  brick RAM and prevent boot. The guard is the lowest method so no caller bypasses it.
  `tests/test_smbus_guard.py` is the gate; never loosen it without that test passing.
- **Fail-closed module load**: `SmbusPIIX4.bin` only loads if its `*.bin.sha256` sidecar
  matches. Missing/mismatched hash → refuse (RAM control disabled, app still runs).
- **Elevated sign-in** uses the per-user interactive task registered by administrator-approved
  setup. The task targets the protected bundle under Program Files. The frozen build loads
  its PawnIO module and hash from the bundle.
- GPU writes validate ASRock subvendor `0x1849` before issuing; Save-to-Hardware (NVRAM
  flash) is explicit-action only, never during normal color changes.

## GPU RGB — SOLVED

**Transport + protocol both working.** Two zones confirmed live on hardware.

### What works

- **Transport**: ADL (`atiadlxx.dll`) raw I2C via `ADL2_Display_WriteAndReadI2C`.
  - Primary adapter index = **5** (from `ADL2_Adapter_Primary_Get`), not enum index 0.
  - OEM line 1 (`ADL_DL_I2C_LINE_OEM = 1`). OEM2 fails (rc=-1). OEM3 works but irrelevant.
  - 8-bit address `0x6C` (7-bit `0x36`).
- **Protocol**: derived from `ASRock GPU.js` in SignalRGB (VortxEngine):
  - Init: write `[0x14, 0x00, 0x02]` then `[0x14, 0x00, 0x01]`, read 12 bytes each (responses ok, channel_bits always 0 but irrelevant — hardcode channels).
  - Color packet (12 bytes): `[0x10, 0x00, channel, 1, R, G, B, 128, 255, 0, 26, 0x00]`
    - Speed byte = **26** (0x1A) hardcoded for direct/static mode.
    - 12th byte = 0x00 — SignalRGB passes `iDataSize=12` with 11-byte data.
  - **20ms delay between zone writes** (mirrors `device.pause(20)` in SignalRGB Render).
  - No commit/apply packet. No keepalive required.
- **Active channels** (RX 9070 XT Steel Legend): Top Side = 6, Fan = 7.
  - ARGB Header (ch3) absent — no physical header on this card.
  - channel_bits from 0x14 response = 0 on this rig; channels hardcoded in `CHANNELS` dict.
- **Root cause of "LEDs not changing"**: SignalRGB (VortxEngine.exe) was running in
  background with its own render loop overwriting writes. Must be closed before rgbctl runs.

### What not to retry

- ADLX (`amdadlx64.dll`): `IADLXI2C::IsSupported` returns false on all OEM lines for 0x6C — display-only I2C.
- `ADL2_Adapter_Primary_Get` fallback to 0: confirmed wrong — primary is 5.
- PawnIO GPU SMBus: doesn't exist (PawnIO only handles system SMBus PIIX4/i801).
- OpenRGB MR #5225: 404 on GitLab — doesn't exist.

## Polychrome USB — SOLVED

**Zone detection + color byte ordering both working on X870 Pro RS.**

### Zone filtering

- `_DISCONNECTED_ZONES = {0x02, 0x07}` — ARGB Header 1 and Audio/ARGB Header 3 physically
  unplugged on this rig. Hardware cannot detect open connectors; excluded at probe time.
- Connected zones: PCB (0x06), ARGB Header 2 (0x03), PCH (0x04), IO Cover (0x05), RGB
  headers (0x00, 0x01). AIO pump/head is plugged into ARGB Header 2.

### Color byte ordering

Firmware `RGSWAP_CFG` register (0x04) returns `rgswap_byte = 0` for all zones on the
X870 Pro RS — it is not a reliable per-zone signal and must not be used for ordering.

Correct approach is zone-type-based, hardcoded in `_GRB_ZONES = {0x02, 0x03, 0x07}`:
- **ARGB header zones** (0x02, 0x03, 0x07) → WS2812/SK6812 strips → GRB wire order →
  `buf[5]=G, buf[6]=R, buf[7]=B`
- **All other zones** (PCB, PCH, IO Cover, RGB headers) → standard RGB →
  `buf[5]=R, buf[6]=G, buf[7]=B`

### What not to retry

- Dynamic `(rgswap_byte >> zid) & 1` bitmask: firmware returns 0 for every zone on this
  board — breaks ARGB header color writes.
- `RGSWAP_CFG` write-back: still performed (matches OpenRGB) but value is read-only noise.

## Startup behaviour

- The tray app tries the current scheduled preset, then startup_preset, then last_preset.
  Without an available preset, no hardware write occurs.
- `core/schedule.py` resolves the latest daily switch in local time. The default schedule is
  RGB-OFF at 00:45 and RGB-ON at 08:30. The Tk main loop polls while in the tray.
- The window and tray persist manual preset loads to `settings.json` as `last_preset`.
- `instance.py` prevents concurrent Windows launches from reaching hardware detection and
  lets a second interactive launch request the running window.
- Default console output: `Starting...` then `Ready` only. `-v`/`--verbose` flag enables
  `logging.INFO` for device detection + color-change output.

## Hardware-validation TODOs

- Polychrome zone-config parse offsets (not yet confirmed on X870 Pro RS revision).
- ADATA ENE register map vs. AUDA default in `ene_dram_smbus.py`.

`modules/SmbusPIIX4.bin` + its hash are machine/release-specific and gitignored — see
`modules/README.md` for the PawnIO setup the user must do once.
