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
python main.pyw --apply-quit      # apply startup preset and exit (boot path)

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
- **No auto-elevated autostart**: `autostart.py` writes a plain non-admin Startup shortcut
  only — an elevated no-UAC scheduled task is a Defender-flagged escalation vector.
- GPU writes validate ASRock subvendor `0x1849` before issuing; Save-to-Hardware (NVRAM
  flash) is explicit-action only, never during normal color changes.

## GPU RGB — current status (live-tested, transport working, protocol not yet working)

### Transport: SOLVED

**Use ADL (`atiadlxx.dll`) raw I2C.** ADLX and PawnIO were both tested and rejected.

- **ADLX (`amdadlx64.dll`) — does NOT work**: `IADLXI2C::IsSupported` returns `supported=0`
  on all 4 OEM lines for address `0x6C`. ADLX OEM lines are display engine I2C (DDC/EDID)
  only; they refuse writes to non-display devices. `Write` returns `rc=3` (ADLX_FAIL).
- **PawnIO GPU SMBus — N/A**: OpenRGB's PawnIO module only handles system SMBus (PIIX4/i801),
  not GPU SMBus. No GPU SMBus PawnIO module exists.
- **ADL (`atiadlxx.dll`) — WORKS**: `ADL2_Display_WriteAndReadI2C` succeeds. Critical fix:
  use `ADL2_Adapter_Primary_Get` for the adapter index (`5` on this rig), NOT the
  enumeration index (`0`). OpenRGB MR #2917 confirmed ADL raw I2C works on RDNA4.
  `hw/adl_i2c.py` caches `self._primary` during `open()`.

The 0x14 init responses are non-null (hardware is responding to I2C):
```
0x14/0x02 resp: 17005b0a0000000000000000
0x14/0x01 resp: 09005c0a0000000000000000
```

Color writes (`0x10` command) return `ok` for all 3 zones (argb/top/fan). LEDs do not
change — ADL accepts the packets but something in the protocol is wrong.

### Protocol: NOT WORKING — next session picks up here

**Source confirmed**: `ASRock GPU.js` is at  
`C:\Users\jonty\AppData\Local\VortxEngine\app-2.5.54\Signal-x64\Plugins\AsRock\ASRock GPU.js`  
Read it directly — on local Windows FS accessible from WSL.

**Fixes applied this session** (test on Windows):
- Speed byte changed from 1–10 to **26** (SignalRGB hardcodes 0x1A for direct mode)
- Added **20ms inter-zone delay** (mirrors `device.pause(20)` in SignalRGB Render)
- Init logging now shows `channel_bits` from bytes[4..5] of 0x14 responses

**Key protocol facts confirmed from actual source**:
- Color packet exact: `[0x10, 0x00, channelIdx, 1, R, G, B, 128, 255, 0, 26]` (11 bytes)
- Init order: WriteReadBlock(0x14, 0x02) then WriteReadBlock(0x14, 0x01)
- Channel detection: `resp[4] | (resp[5] << 8)` from 0x14/0x01 response = channelBits
- Channel IDs confirmed from source channelNames array: 3=ARGB Header, 6=Top Side, 7=Fan
- No commit/apply packet after color writes
- No keepalive required per SignalRGB source

**Open issue — 0x14 response reports no active channels**:
- Our 0x14/0x01 response: `09005c0a0000000000000000`
- resp[4]|resp[5]<<8 = 0 → channelBits=0 → no active channels
- Possible causes: GPU not in PC-control mode; ADL read getting wrong bytes;
  or real data is at bytes[2..3] (0x5c|(0x0a<<8)=0x0a5c has bits 3,6 set = ARGB+Top)

**Diagnostic script**: `tests/gpu_diagnostic.py` — run on Windows, brute-forces all
channels 0–10 and OEM lines 1–3 with 1s pause per channel so you can watch LEDs.

**Next steps**:
1. Run `tests/gpu_diagnostic.py` on Windows — watch for LED response on any channel.
2. If ch 3/6/7 on OEM1 respond → speed=26 and delay were the fix; done.
3. If different channel → update CHANNELS dict in asrock_gpu_adl.py.
4. If different OEM line → update ADL_DL_I2C_LINE_OEM in hw/adl_i2c.py.
5. If nothing → investigate whether Adrenalin must be stopped; try combined write+read
   single ADL call (iAction=0x03); try iOffset=0x14 on read.

### What not to retry

- ADLX: confirmed dead end, don't revisit.
- `ADL2_Adapter_Primary_Get` fallback to `_primary=0`: confirmed wrong — primary is 5.
- `pci_config_read` / MMIO BAR approach for PawnIO: unnecessary, ADL works.

## Hardware-validation TODOs

- Polychrome zone-config parse offsets (not yet confirmed on X870 Pro RS revision).
- ADATA ENE register map vs. AUDA default in `ene_dram_smbus.py`.

`modules/SmbusPIIX4.bin` + its hash are machine/release-specific and gitignored — see
`modules/README.md` for the PawnIO setup the user must do once.
