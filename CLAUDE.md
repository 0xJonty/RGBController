# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

`rgbctl` — a minimal OpenRGB-style RGB controller. Developed in WSL Ubuntu, **runs on
Windows 11**. Targets one specific rig: ASRock X870 Pro RS mobo + Thermalright AIO (USB
HID), ADATA XPG DDR5 RAM (SMBus via PawnIO), ASRock RX 9070 XT GPU (AMD ADL I2C). The GPU
is unsupported by OpenRGB — its protocol comes from SignalRGB's `ASRock GPU.js`.

## Commands

```bash
pip install -r requirements.txt

RGBCTL_MOCK=1 python main.pyw     # dev mode, simulated devices — works on Linux/WSL
python main.pyw                   # full window (real hardware, Windows)
python main.pyw --minimized       # start hidden in tray
python main.pyw --apply-quit      # apply the configured startup preset once (exit codes below)
python main.pyw -v                # any mode + INFO logging (detection, colour writes)
```
`startup_preset` has no UI: set it in `%APPDATA%/rgbctl/settings.json`. `--apply-quit`
applies it, and the tray app falls back to it (then `last_preset`) when no scheduled
preset applies.
`RGBCTL_MODULE_DIR=<dir>` points a source run (never the frozen build) at another folder
holding `SmbusPIIX4.bin` + its sidecar. RAM (PawnIO) needs an elevated process.

Release build (Windows, in a fresh **CPython 3.12 x64** venv):
```bash
pip install -r requirements-build.txt   # runtime pins (-r requirements.txt) + toolchain + transitive pins
python build.py [--allow-unpinned]      # PyInstaller --onedir bundle -> dist/rgbctl/
```
`build.py` aborts unless the interpreter is CPython 3.12 win-amd64 and every `==` pin in
`requirements-build.txt` (following `-r`) matches what is installed; `--allow-unpinned`
overrides. Installed distributions that no file pins only warn (pip excluded). It
verifies `SmbusPIIX4.bin` against its sidecar hash. The sidecar is read as bytes and its
first field must be 64 hex digits. A mismatch, a malformed or empty sidecar, or a BOM
aborts. The BOM aborts even when the hash matches, because the app's plain-text read
would keep it in the hash field and refuse the module. The build then writes
`dist/rgbctl/BUILD-MANIFEST.txt` (interpreter,
`pins-verified: yes | partial | NO`, `SmbusPIIX4.bin: verified sha256 <hash> | bundled
UNVERIFIED (no .sha256; refused at runtime) | not bundled`, unpinned extras, every
installed distribution). `modules/` is bundled whole, so a `.bin` without its sidecar
still ships. Both module files are gitignored: a checkout with only the `.bin` builds
`bundled UNVERIFIED` (no RAM control) until the sidecar is re-pinned.
`requirements.txt` holds direct deps only; transitive ones are pinned in
`requirements-build.txt`.

Install (Windows): `build.py` copies `scripts/Install RGBController.{cmd,ps1}` into
`dist/`. The `.cmd` runs the `.ps1` with `-ExecutionPolicy RemoteSigned`. The `.ps1`
self-elevates through UAC (`Start-Process -Verb RunAs`, passing the caller's SID) and
refuses when the approving account is a different user. It also refuses when
`dist/rgbctl/rgbctl.exe` or `_internal/` is missing, or when `rgbctl` is running in the
session. It copies the bundle into a fresh directory under Program Files with a
protected ACL (SYSTEM/Administrators full, Users read+execute, Owner Rights RX) and
swaps it in as `C:\Program Files\RGBController`, restoring the previous install if the
copy, swap or task registration fails. It registers the logon task
`RGBController-<SID>` (`rgbctl.exe --minimized`, Interactive, RunLevel Highest, no time
limit, IgnoreNew, runs on battery), deletes the legacy Startup `rgbctl.lnk`, creates the
Start menu `RGBController.lnk` and starts the task.

Tests — the whole suite is hardware-free (fakes for ADL, PawnIO, HID, pystray, Tk; no
real DLL or device is touched). pytest is not installed in the dev env by default:
```bash
RGBCTL_MOCK=1 python -m pytest -q                                              # needs: pip install pytest
RGBCTL_MOCK=1 uv run --offline --no-project --with pytest python -m pytest -q  # same, no venv
python -m pytest tests/test_smbus_guard.py -q        # security gate: SMBus write allowlist
python -m pytest tests/test_smbus_guard.py::test_spd_addresses_blocked -q      # single test
```
In WSL, run it memory-capped and time-limited — a runaway test (a zero-progress wait loop
on a fake clock) once OOM-crashed WSL:
```bash
(ulimit -v 3000000; RGBCTL_MOCK=1 timeout 90 uv run --offline --no-project --with pytest python -m pytest -q -p no:cacheprovider)
```
Baseline on Linux/WSL (2026-11-27): 401 passed, 1 skipped (`tests/test_windows_instance.py`
needs Windows session objects). On Windows that test runs and
`tests/test_main.py::test_main_returns_apply_quit_code` is skipped instead. Fake clocks start at 0.0 and every wait loop must make
positive progress per pass.
`tests/gpu_diagnostic.py` is not a pytest file: run directly on Windows it does real ADL
I/O (identify-only by default; active tests need `--test`, a verified card and `YES`).

## Architecture

The whole design exists to keep device-specific code isolated behind one interface so the
UI, presets, and effect engine never branch on hardware. Read these together:

- **`core/device.py`** — the contract. `Backend.detect() -> [Device]` (should not raise;
  `registry.detect()` catches any `Exception`, and a backend that fails part-way closes
  its own transport before re-raising) and `Backend.close()` (idempotent, safe after a
  failed/partial detect). `Device` has `id/name/bus/zones/calibration/native_modes` +
  `apply(zone_colors, mode, speed)` + `close()`. `zone_colors` may be a **subset** of
  the zones — write only those (keys the device does not own are skipped, not failed).
  A backend makes a best-effort pass over every requested zone, then raises
  `DeviceWriteError(message, failed_zones=frozenset())` naming the zone keys that failed
  (empty = unknown: the engine treats every attempted zone as failed). `native_modes` =
  animated modes the hardware renders itself. `BaseDevice` implements calibration and
  delegates the wire write to subclass `_write()`. Adding hardware = one new
  `Backend`/`BaseDevice` subclass; nothing else changes.
- **Transport ownership**: a Backend owns the transport it opens (ADL context, PawnIO
  handle), and its devices borrow it (two DIMMs share one PawnIO handle; the GPU and ENE
  device `close()` are no-ops). Polychrome is the exception: the backend hands its HID
  handle to its one device, whose idempotent `close()` releases it, and the backend's
  `close()` closes that device too. Shutdown closes every device first, then each
  backend exactly once.
- **`core/registry.py`** — `detect() -> Inventory(devices, backends)`. It instantiates
  every backend and wraps each `detect()` so a missing DLL / no admin / absent device
  contributes **zero** devices instead of raising. The Inventory keeps only backends that
  produced a device; one that found nothing or raised part-way is closed immediately.
  This graceful-degrade is why the app launches anywhere (and why all backends import
  cleanly on Linux despite Windows-only DLLs — the DLL touch is inside
  `detect()`/`open()`, never at import).
- **`core/engine.py`** — the single effect engine. `main._open_engine(select)` runs
  `registry.detect()` and builds `Engine(devices, owner=_Owner(idle, inventory))`: the
  GUI drives every detected device (`idle` is empty); `--apply-quit` drives only the
  devices with at least one zone the preset lists, and the other detected devices are
  `idle` (never written). `engine.close()` stops the loop and closes the engine's
  devices, then the owner closes the idle devices and the Inventory once (each kept
  backend exactly once). Writes are incremental: a per-device record of what last reached
  the hardware means a static change sends only the changed zones of the changed device,
  and an in-sync device gets no transaction (`start`/`set_mode`/`apply_preset` force a
  full write; a static speed-only `set_mode` writes nothing). A forced write limited to
  some zones (`apply_once(zones=...)`, or `apply_preset(preset, listed_zones_only=True)`,
  static only) sends and records only those zones; the device's other zones become
  unknown, so the next incremental write resends them. Animated modes run one 30 Hz
  thread scheduled on elapsed time (device write time is absorbed, missed frames dropped,
  never burst); a device whose `native_modes` contains the mode gets its base colors once
  per state change, every other device a software frame from `core/color.py` per tick.
  Failures are per device: `engine.failures()` holds each failing device's latest
  message. A generation counter, bumped by every change to the requested state, limits
  the log to one WARNING and one recovery INFO per device per generation, so a flaky
  device in an animation cannot flood it. In static mode `apply_once()` /
  `apply_preset()` return dev id -> error (`None` = written). When a `DeviceWriteError`
  names attempted zones, only those are forgotten and resent; any other failure forgets
  every attempted zone. Lock order is `_write_lock` (serialises every device write, Tk
  vs animation thread) then `_lock` (requested state). Backends contain **no**
  effect logic. `engine.base`/`engine.enabled` are the source of truth for per-zone state.
- **`core/color.py`** — `RGB` (clamped on construction), `Calibration`, and
  `effect_frame()` (pure function: mode + elapsed time + base color -> tick color).
- **`core/presets.py`** — JSON only, never pickle. `Preset.from_json` validates and
  clamps every field on load (untrusted-input boundary; `enabled` honours only bools,
  ints (0 = off) and "true"/"false" (any case, stripped); anything else -> enabled). Stored under `%APPDATA%/rgbctl` (`presets/*.json`,
  `settings.json`; written atomically via temp file + replace). `safe_name()` is the file
  stem a save writes: alphanumerics, space, `-`, `_`; 64-char cap; trailing dots/spaces
  dropped; Windows device names (`CON`, `COM1`, `LPT¹`, …) get a `_` suffix; empty ->
  `unnamed`. `plan_save(typed)` decides the final name (the existing spelling on
  a case-insensitive clash), whether it replaces a preset and whether it was renamed, so
  the save dialog always names the file actually written.

Backends (`backends/`) each port a real protocol — see the module docstring for the wire
format and its source (OpenRGB / frugalRGB / SignalRGB's `ASRock GPU.js`):
- `polychrome_usb.py` (HID VID `0x26CE`) · `asrock_gpu_adl.py` (ADL I2C) ·
  `ene_dram_smbus.py` (PawnIO SMBus) · `mock.py` (gated on `RGBCTL_MOCK=1`).

Transports (`hw/`): `pawnio_smbus.py` (kernel SMBus) and `adl_i2c.py` (GPU I2C ctypes).
`adlx_i2c.py` is the rejected ADLX path (see GPU "What not to retry"); nothing imports it.

UI (`ui/`): `app.py` CustomTkinter window (device list left, zone cards right). Picker
drags go through `coalesce.py` (Tk-free): latest colour per zone, one batched
`engine.set_zone_colors` per device per 40 ms window; it is flushed before a mode,
enable or device change, a save, hide and quit, and discarded before a preset load. A
sidebar status label polls `engine.failures()` every 500 ms and shows "Write failed:
<devices>" (never a dialog: the scheduler runs unattended). `tray.py` pystray icon in a
daemon thread (Tkinter owns the main thread, so tray actions marshal back via
`root.after`); its "Load preset" submenu is rebuilt from disk on every menu build, and
`Tray` sets `app.on_presets_changed = tray.refresh` so a save calls `update_menu()`
(a refresh failure is logged, never fails the save). Both pystray and hidapi are
optional — absence degrades, not crashes.

## Security — do not weaken these

This app does kernel SMBus I/O and raw GPU I2C; mistakes can permanently corrupt hardware.
Controls are documented at each call site. The critical invariants:

- **SMBus write allowlist** (`hw/pawnio_smbus.py`): every write outside `0x70–0x77` is
  rejected. DDR5 SPD EEPROM at `0x50–0x57` shares the bus — a stray write can brick RAM
  and prevent boot. The public write methods call `_guard_write`, and `PawnIOSMBus._xfer`
  (the one routine that reaches the driver) re-checks the **raw** address itself before
  any masking or driver call, so no caller, internal or not, bypasses it. Unknown
  `read_write` values count as writes; out-of-range addresses (a masked `0x150` would
  alias SPD) never reach the driver, even for reads. `tests/test_smbus_guard.py` is the
  gate; never loosen it without that test passing.
- **Fail-closed module load**: `SmbusPIIX4.bin` only loads if its `*.bin.sha256` sidecar
  matches. Missing/mismatched hash → refuse (RAM control disabled, app still runs).
  Runtime (`_load_verified_module`) reads the sidecar as text and compares its first
  whitespace field, lower-cased. An empty or whitespace-only sidecar is refused with
  "is empty" (it used to raise `IndexError`). A BOM stays glued to that field, so it is
  refused as a mismatch. Build time is stricter (see Commands): `build.py` aborts on a
  malformed, empty or BOM sidecar rather than ship a module the app would refuse. On a
  failed `pawnio_load` (status, SEH `OSError`, `MemoryError`, `KeyboardInterrupt`),
  `open()` closes the live handle before returning or raising. It never closes the
  out-param of a failed `pawnio_open`.
- **Elevated sign-in** uses the per-user interactive task registered by administrator-approved
  setup. The task targets the protected bundle under Program Files. The frozen build loads
  its PawnIO module and hash from the bundle (`_internal/modules/`) and ignores
  `RGBCTL_MODULE_DIR`. `atiadlxx.dll` and `PawnIOLib.dll` load with
  `LOAD_LIBRARY_SEARCH_SYSTEM32` (PawnIO also from its Program Files paths), never the
  current directory.
- **GPU target identity**: no I2C (not even the init queries) until the primary ADL adapter
  is verified as the exact supported card, `PCI\VEN_1002&DEV_7550&SUBSYS_54031849`
  (`SUPPORTED_CARDS` in `backends/asrock_gpu_adl.py`), across every ADL index at its PCI
  location. Subvendor alone is not enough: the board's Ryzen iGPU also reports ASRock
  `0x1849` (`DEV_164E&SUBSYS_364E1849`). PNP strings are decoded ASCII with replacement
  (never `errors="ignore"`, which could turn a garbled `SUBSYS_` into the supported one)
  and parsed at exact width; any malformed or conflicting sibling index refuses. Adding a
  card to `SUPPORTED_CARDS` needs live channel validation on that card first.
- **NVRAM flash**: only the ENE RAM has a save-to-flash write (`0x80A0 = 0x02`,
  `ENEDRAMDevice.save_to_hardware()`). Nothing calls it: no colour change, preset,
  schedule or UI action. Keep it explicit-action only; flash endurance is finite.

## GPU RGB — SOLVED

**Transport + protocol both working.** Two zones confirmed live on hardware (before the
`fix/review-findings` changes; see Hardware-validation TODOs).

### What works

- **Transport**: ADL (`atiadlxx.dll`) raw I2C via `ADL2_Display_WriteAndReadI2C`.
  - Target = the index `ADL2_Adapter_Primary_Get` returns, never enum index 0. It is not
    fixed: 5 when the protocol was validated, 7 on 2026-11-26 after a restart. A failed
    lookup disables GPU I2C (no fallback index). ADL enumeration on the rig (captured
    2026-11-26/27, identify mode, zero I2C):

    | ADL indices | PCI | Card | PNP |
    |---|---|---|---|
    | 0–4 | 115:0.0 | Ryzen iGPU | `PCI\VEN_1002&DEV_164E&SUBSYS_364E1849` |
    | 5–9 | 3:0.0 | RX 9070 XT Steel Legend | `PCI\VEN_1002&DEV_7550&SUBSYS_54031849` |

    Index 0 is the iGPU, which also carries subvendor 0x1849. One card = several indices
    at one PCI location, so `correlate_primary()` (pure, no I/O) compares `location`,
    never `index`. `python tests/gpu_diagnostic.py` (identify, zero I2C) prints this
    table and `VERIFIED: primary adapter 7 is a supported card … (PCI 3:0.0)`; `-v` in
    the app logs `ASRock GPU … on primary ADL adapter 7`. The diagnostic exits 0 when
    verified, 2 when not, 1 when ADL is unavailable or the YES prompt is declined.
  - `ADL.write()`/`read()` refuse without touching the DLL until `select_target()` has
    verified the primary adapter's card identity (see Security). Every DLL call is
    serialised on one `RLock` (the SDK says ADL is not thread-safe).
  - ADL allocator lifetime: every block ADL requests through `ADL_MAIN_MALLOC_CALLBACK`
    (and the callback thunk itself) is held by a per-context `_ADLAllocator`, because ADL
    never frees them and native code may still use them. They are released only after
    `ADL2_Main_Control_Destroy` returns `ADL_OK`; after a failed destroy they are kept for
    the life of the process. Never hand ADL a temporary ctypes buffer.
  - OEM line 1 (`ADL_DL_I2C_LINE_OEM = 1`). OEM2 fails (rc=-1). OEM3 works but irrelevant.
  - 8-bit address `0x6C` (7-bit `0x36`).
- **Protocol**: derived from `ASRock GPU.js` in SignalRGB (VortxEngine):
  - Init: write `[0x14, 0x00, 0x02]` then `[0x14, 0x00, 0x01]`, read 12 bytes each (responses ok, channel_bits always 0 but irrelevant — hardcode channels).
  - Color packet (12 bytes): `[0x10, 0x00, channel, 1, R, G, B, 128, 255, 0, 26, 0x00]`
    - Speed byte = **26** (0x1A) hardcoded for direct/static mode.
    - 12th byte = 0x00 — SignalRGB passes `iDataSize=12` with 11-byte data.
  - **20ms delay between zone writes** (mirrors `device.pause(20)` in SignalRGB Render).
    `_wait_for_gap()` also floors the gap between the last packet of one `apply()` and
    the first of the next, measured with `time.perf_counter()`. Before Python 3.13,
    `time.monotonic()` on Windows has ~15.6 ms ticks, too coarse for 20 ms. Two zones
    therefore take at least 40 ms per GPU apply in steady animation. `_tick()` writes
    every device in turn on the one animation thread, so every software-animated device
    runs at about 25 frames/s at most, below `FRAME_HZ` = 30. The engine drops frames
    and never bursts.
  - No commit/apply packet. No keepalive required.
  - Init responses are informational: a failed `0x14` write/read is logged and
    detection continues (the known-good behaviour). A failed colour write is logged at
    DEBUG and raised as `DeviceWriteError` naming the failed zones, after the other
    zone is still attempted.
- **Active channels** (RX 9070 XT Steel Legend): Top Side = 6, Fan = 7.
  - ARGB Header (ch3) absent — no physical header on this card.
  - channel_bits from 0x14 response = 0 on this rig; channels hardcoded in `CHANNELS` dict.
- **Root cause of "LEDs not changing"**: SignalRGB (VortxEngine.exe) was running in
  background with its own render loop overwriting writes. Must be closed before rgbctl runs.

### What not to retry

- ADLX (`amdadlx64.dll`): `IADLXI2C::IsSupported` returns false on all OEM lines for 0x6C — display-only I2C.
- `ADL2_Adapter_Primary_Get` fallback to 0: confirmed wrong — index 0 is the iGPU.
- PawnIO GPU SMBus: doesn't exist (PawnIO only handles system SMBus PIIX4/i801).
- OpenRGB MR #5225: 404 on GitLab — doesn't exist.

## Polychrome USB — SOLVED

**Zone detection + color byte ordering both working on X870 Pro RS.**

### Zone filtering

- `_DISCONNECTED_ZONES = {0x02, 0x07}` — ARGB Header 1 and Audio/ARGB Header 3 physically
  unplugged on this rig. Hardware cannot detect open connectors; excluded at probe time.
- Connected zones: PCB (0x06), ARGB Header 2 (0x03), PCH (0x04), IO Cover (0x05), RGB
  headers (0x00, 0x01). AIO pump/head is plugged into ARGB Header 2.
- If the zone probe fails (a short LEDCOUNT reply, or any exception during the three
  READ_HEADER reads) or leaves no zone after filtering, the fallback zone set is
  `{0x00, 0x03}` (`_FALLBACK_ZONES`: common zones minus the disconnected ones).
- `native_modes` = breathing/strobe/cycle/rainbow: the board animates them itself, so the
  engine sends each hardware effect once per state change, not every frame.
- HID interface choice: every VID `0x26CE` interface (any PID; retried with PID `0x01A2`
  for hidapi builds that ignore 0), preferring `usage_page & 0xFF00 == 0xFF00`. The
  backend hands the open handle to the device, which closes it exactly once.
- Writes are best effort per zone: an exception or negative HID write count marks only
  that zone in `DeviceWriteError.failed_zones`; unknown zone keys are skipped, not failed.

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
  It is deferred to the first apply (once per device) and skipped when the probe got no
  valid RGSWAP reply — never a substituted 0.

## ENE DDR5 RAM — working (needs PawnIO + admin)

- Controllers at `0x70–0x77` (slot = addr − 0x70), the exact SMBus write allowlist. ENE
  access: word-write the byte-swapped 16-bit register pointer to cmd `0x00`, then read
  the byte at `0x81` or write it at `0x01`.
- **Name rule** (`_device_name`): read `REG_DEVICE_NAME` (`0x1000`) byte by byte, up to
  16 bytes, stopping at the first byte outside `0x20–0x7E`. A slot counts only with at
  least 4 printable bytes (e.g. `AUDA0-E6K5-0101`). A NACK on the first byte means an
  empty slot. A failure mid-name or a short name skips the slot, logged at INFO when the
  slot answered. A single non-0x00/0xFF byte is no longer enough. `-v` logs
  `ENE DDR5 RGB at 0x7N: '<name>' (<n> LEDs)` per DIMM.
- LED count from `REG_CONFIG_TABLE + 2` (`0x1C02`); outside 1–64 or unreadable → 8 with
  a WARNING.
- **Deferred effect setup**: construction does no SMBus traffic. The first `apply()`
  writes `_EFFECT_SETUP` (DIRECT_SELECT = effect mode `0x00`, MODE = STATIC `0x01`,
  SPEED `0x04`, DIRECTION `0x00`; frugalRGB: direct mode does not work on ADATA XPG).
  `_configured` is set only after all four land, so a partial setup is retried.
- Colour: per LED, `0x8160 + 3*i` gets R, B, G (not R, G, B), then `0x80A0 = 0x01`
  (apply). Any register failure raises `DeviceWriteError(failed_zones={"leds"})`.
- Every DIMM borrows the backend's single `PawnIOSMBus`; `ENEDRAMDevice.close()` is a
  no-op and `ENEDRAMBackend.close()` closes the handle once. A detect that finds no DIMM,
  or raises, closes the handle before returning.

## Startup behaviour

- The tray app tries the current scheduled preset, then startup_preset, then last_preset.
  Without an available preset, no lighting state is written. Detection only sends
  Polychrome READ_HEADER requests, ENE register-pointer writes (cmd `0x00`) and `0x81`
  reads at `0x70–0x77` (a slot needs a printable ENE name of 4+ bytes), and, only after
  the primary ADL adapter is verified as the exact supported card (`VEN_1002 DEV_7550
  SUBSYS_54031849`), the GPU `0x14` init queries. The Polychrome RGSWAP write-back and
  ENE effect setup happen on the first apply; the write-back is skipped without a valid
  probe reply.
- `--apply-quit` applies `startup_preset` (set by hand in `settings.json`; no UI) once
  as a static frame (the preset's mode is overridden to static). It writes only the zone
  keys the preset lists for each detected device (`apply_preset(...,
  listed_zones_only=True)`): unlisted zones keep their current hardware state, and a
  detected device with none of its zones listed is not driven or counted. It exits with:
  `0` every detected device the preset names was written (named devices that were not
  detected are ignored; only the zones the preset lists are written), or no startup
  preset configured (nothing is touched; detection does not run); `1` could not start
  (session guard or elevated relaunch failed); `2` the preset reached no device (it lists
  no zone of any detected device, or every write failed); `3` preset missing/unreadable;
  `4` partial (some devices failed); `5` another instance (e.g. the tray) owns the
  hardware, nothing applied. The frozen build's elevated `runas` relaunch cannot report
  the child's code: the launcher returns only whether the relaunch started (0/1).
- `core/schedule.py` resolves the latest daily switch in local time. The default schedule is
  RGB-OFF at 00:45 and RGB-ON at 08:30. The Tk main loop polls while in the tray.
- The window and tray persist manual preset loads to `settings.json` as `last_preset`.
- `instance.py` prevents concurrent Windows launches from reaching hardware detection and
  lets a second interactive launch request the running window.
- Default console output (window/tray modes): `Starting...` then `Ready`, plus any
  WARNING/ERROR log record (the default level is WARNING, `main.py` `main()`; e.g. the
  missing-sidecar ERROR from `pawnio_smbus.py`). `--apply-quit` prints no banner.
  `-v`/`--verbose` enables `logging.INFO` for device detection + color-change output.

## Hardware-validation TODOs

- Polychrome zone-config parse offsets (not yet confirmed on X870 Pro RS revision).
- ADATA ENE register map vs. AUDA default in `ene_dram_smbus.py`.
- **Live lighting after the `fix/review-findings` changes is not yet validated.** Only
  the GPU identify run (zero I2C, VERIFIED on adapter 7) has been done on the rig. Not
  yet checked live: GPU colours, ENE name rule + deferred setup, Polychrome deferred
  RGSWAP and native effects, and `--apply-quit` exit codes. The checklist is in
  `docs/review.md` → "Live validation checklist" (`docs/` is gitignored, local only).

`modules/SmbusPIIX4.bin` + its hash are machine/release-specific and gitignored — see
`modules/README.md` for the PawnIO setup the user must do once.
