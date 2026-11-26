# rgbctl — lightweight Windows RGB controller

A minimal, OpenRGB-inspired RGB controller for Windows 11. Built to control one specific
rig with the smallest footprint and least input lag possible:

| Device | Transport | Admin required |
|---|---|---|
| ASRock X870 Pro RS mobo + Thermalright AIO ARGB | USB HID (Polychrome, VID `26CE`) | no |
| ADATA XPG Lancer Blade DDR5 RAM | SMBus via PawnIO (AMD PIIX4) | **yes** |
| ASRock RX 9070 XT GPU | AMD GPU I2C via ADL (`atiadlxx.dll`) | no (needs Adrenalin) |

The GPU is not supported by OpenRGB. Protocol is derived from SignalRGB's `ASRock GPU.js`,
driven here over AMD's ADL I2C interface.

---

## Design

- **Python + CustomTkinter + pystray** — modern dark-mode UI, tiny bundle, no extra runtime.
- **One backend interface** (`core/device.py`): every device is a `Device` with `Zone`s,
  a single `apply()` (which may be given a subset of zones) and `close()`. A failed write
  raises `DeviceWriteError` naming the zones that failed. The UI, presets, and effect
  engine never special-case hardware — adding a device is one backend class. Each
  backend owns the transport it opens; `registry.detect()` returns an `Inventory` of
  devices plus the backends that own them, and the engine closes both on shutdown. A
  missing DLL, driver, admin right or device adds no devices; it does not stop the app.
- **One effect engine** (`core/engine.py`): static mode writes only the zones that
  changed and idles at 0% CPU (key for the always-on case); animated modes run a single
  30 Hz loop for all devices, scheduled on elapsed time. Effects the hardware renders
  itself (Polychrome breathing/strobe/cycle/rainbow) are sent once per change, not every
  frame. Write failures are tracked per device and shown in the window's status line.
- **Tray app + one-shot**: the sign-in task keeps the tray app running. It applies the
  daily schedule and idles at 0% CPU in static mode. `--apply-quit` applies the
  configured startup preset once and exits, for use without the tray.

---

## Windows — first-time setup

### 1. Prerequisites

- **Python 3.12 x64** — [python.org](https://www.python.org/downloads/). During install
  tick *"Add python.exe to PATH"*. 3.12 is the tested version: numpy 2.5.5 needs 3.12 or
  newer, and some older pins (e.g. Pillow 10.4.0) may have no wheels for newer Pythons.
  **Release builds need CPython 3.12 x64** (the tested bundle target). `build.py` refuses
  anything else unless you pass `--allow-unpinned`, and the manifest then records
  `pins-verified: NO (--allow-unpinned)`.
- **AMD Adrenalin** — required for GPU ADL I2C (`atiadlxx.dll`). Install via AMD's site or
  auto-install driver package.
- **Close SignalRGB** before running rgbctl — if it is open its own render loop overwrites
  every write to the GPU and colors will not change.

### 2. Clone and install deps

```powershell
git clone <repo-url> rgbctl
cd rgbctl
pip install -r requirements.txt
```

### 3. PawnIO (RAM RGB only — optional)

DDR5 RGB needs kernel-level SMBus access through PawnIO. Skip this block if you don't
need RAM control — the app runs fine without it.

1. Install **PawnIO** (official, signed edition): [pawnio.eu](https://pawnio.eu/) →
   Download → run `PawnIO_setup.exe`.
2. Download **`SmbusPIIX4.bin`** from
   [PawnIO.Modules releases](https://github.com/namazso/PawnIO.Modules/releases).
3. Place `SmbusPIIX4.bin` in the `modules/` folder inside the repo.
4. Pin its hash (required — the app refuses to load an unsigned/unverified module):

   ```powershell
   # run from the repo root in PowerShell:
   (Get-FileHash modules\SmbusPIIX4.bin -Algorithm SHA256).Hash.ToLower() `
     | Out-File -Encoding ascii -NoNewline modules\SmbusPIIX4.bin.sha256
   ```

   The sidecar must be plain ASCII hex with no byte-order mark. The snippet writes that.
   Plain `>` redirection or `-Encoding utf8` in Windows PowerShell 5.1 adds a BOM, and
   the app refuses the module. Empty sidecars are refused too. See
   [`modules/README.md`](modules/README.md).

RAM control also needs an elevated process (kernel port I/O). From source, run from an
administrator terminal. The packaged build asks for elevation itself.

### 4. Run

```powershell
python main.pyw                # full window (tray-resident)
python main.pyw --minimized    # start hidden in tray
python main.pyw --apply-quit   # apply the configured startup preset once (exit codes below)
python main.pyw -v             # verbose: device detection + colour-change output
```

Without `-v`, the window and tray modes print `Starting...` then `Ready`, plus any
WARNING or ERROR log lines (for example a refused PawnIO module). `--apply-quit` prints
only warnings and errors. It reads `startup_preset` from
`%APPDATA%\rgbctl\settings.json`, for example `{"startup_preset": "RGB-ON"}`. The window
has no setting for it yet, so edit the file.

> **Dev / cross-platform:** `RGBCTL_MOCK=1 python main.pyw` runs with simulated devices
> on any OS (WSL, Linux, macOS) — no hardware or Windows DLLs required. From source (not
> the packaged build), `RGBCTL_MODULE_DIR=<dir>` loads `SmbusPIIX4.bin` and its sidecar
> from another folder.

---

## Build a Windows exe

Produces a `--onedir` bundle in `dist/rgbctl/` via PyInstaller. Build with Windows
**CPython 3.12 x64** from a local Windows drive, in a fresh venv:

```powershell
py -3.12 -m venv .venv
.venv\Scripts\activate
pip install -r requirements-build.txt
python build.py [--allow-unpinned]
```

`requirements-build.txt` includes `requirements.txt` (the app's direct dependencies) and
pins the PyInstaller toolchain plus the transitive dependencies that ship in the bundle.
Before building, `build.py` checks that the interpreter is CPython 3.12 win-amd64 and
that every installed package matches its `==` pin, and aborts otherwise
(`--allow-unpinned` builds anyway). Installed packages that no file pins produce a
warning. It also verifies `SmbusPIIX4.bin` against its pinned SHA-256 — a tampered
module aborts the build rather than shipping in a release, and so does a sidecar that is
not a plain-ASCII hex SHA-256 (the app would refuse the module). The whole `modules/`
folder is bundled, so a `.bin` without its `.sha256` still ships, with a warning; the app
refuses to load it. Each successful build writes `dist/rgbctl/BUILD-MANIFEST.txt`: the
interpreter, `pins-verified: yes` / `partial` (pins matched but some installed packages
are unpinned) / `NO (--allow-unpinned)`, the module status (`verified sha256 <hash>`,
`bundled UNVERIFIED (no .sha256; refused at runtime)` or `not bundled`) and every
installed distribution.

Both module files are gitignored. A checkout with the `.bin` but no sidecar builds
`bundled UNVERIFIED`, and one with neither builds `not bundled`. Either way the
installed app has no RAM control. Pin the hash (*3. PawnIO* above) before building.
Check the `SmbusPIIX4.bin:` line in `BUILD-MANIFEST.txt` reads `verified sha256 …`
before you install.

### Install

`build.py` copies `scripts\Install RGBController.cmd` and `.ps1` into `dist\`. Quit any
running RGBController from the tray, then open `dist\Install RGBController.cmd` and
approve the administrator prompt under your own Windows account. The `.cmd` runs the
`.ps1` (`-ExecutionPolicy RemoteSigned`). Setup then:

1. Relaunches itself elevated through UAC. It refuses to continue when the approving
   account is not the one that will sign in and run RGBController.
2. Checks that `dist\rgbctl\rgbctl.exe` and `_internal\` exist and that no `rgbctl`
   process runs in your session.
3. Copies the bundle into a new folder with a locked-down ACL (Administrators and SYSTEM
   full control, Users read and execute). It then swaps that folder in as
   `C:\Program Files\RGBController`. The previous install is restored if the copy, the
   swap or the task registration fails.
4. Registers the per-user sign-in task `RGBController-<user SID>`. The task runs
   `rgbctl.exe --minimized` interactively at the highest run level, with no time limit,
   and also on battery.
5. Removes the old Startup-folder `rgbctl.lnk` and adds a Start menu shortcut.
6. Starts the task, so the elevated tray app runs immediately.

Windows starts the app again at your next sign-in. You can disable `RGBController-<user
SID>` in Task Scheduler. The installed app loads its PawnIO module and sidecar from
`C:\Program Files\RGBController\_internal\modules\`, and ignores `RGBCTL_MODULE_DIR`.

---

## UI

The interface uses **CustomTkinter** for a native dark-mode look on Windows 11.

- **Sidebar** has the device list, preset picker, schedule, mode selector, and speed slider.
- **Device panel**: inline HSV colour picker (wheel + brightness bar) embedded directly
  above the zone grid — no separate dialog. Drag the wheel to pick hue/saturation; drag
  the brightness bar to adjust value.
- **Zone cards**: each card shows the zone name, current colour swatch, an *Enabled*
  checkbox (affects engine output) and a *Selected* checkbox (targets colour picker).
  *Select All* button top-right of the zone grid.
- **Colour picker**: applies to every *selected* zone as you drag. Swatches update
  immediately; hardware writes are coalesced to one batched write per device every 40 ms,
  always ending on the latest colour.
- **Saving a preset**: names are reduced to letters, digits, spaces, `-` and `_` and
  capped at 64 characters. Trailing dots and spaces are dropped, and Windows device names
  such as `CON` or `COM1` get a trailing `_`. When the saved name differs from what you
  typed, or replaces an existing preset (matched case-insensitively, as Windows does), a
  dialog shows the exact name that will be written. A clash keeps the existing file's
  spelling.
- **Status line** (bottom of the sidebar): shows `Write failed: <device>` while a device's
  latest write failed, and clears when writes recover.
- **Tray icon**: minimise-to-tray on window close. The menu has *Open* (the default
  action), a *Load preset* submenu and *Quit*. The submenu is re-read from disk every
  time the menu is built and refreshed after a save, so new presets appear without a
  restart. It is hidden while no preset exists. The same icon is used for the tray,
  taskbar and title bar. If pystray is missing, the app runs as a plain window with no
  tray icon, and closing the window quits. Pillow is required because the colour picker
  needs it.

---

## Startup behaviour

On launch the tray app applies the active scheduled profile if it is available. Otherwise
it tries `startup_preset` and then `last_preset`. With no available profile, no lighting
state is written and the current hardware state holds. Detection itself sends only:
Polychrome READ_HEADER requests, ENE register-pointer writes (cmd `0x00`) and `0x81`
reads at `0x70–0x77` (a slot counts only with a printable ENE name of 4+ bytes), and,
only after the primary ADL adapter is verified as the exact supported card
(`VEN_1002 DEV_7550 SUBSYS_54031849`), the GPU `0x14` init queries. The Polychrome RGSWAP
write-back and the RAM effect setup happen on the first apply; the write-back is skipped
when the probe got no valid reply.

`--apply-quit` applies just the configured startup preset as a single static frame. It
writes only the zones the preset lists on each detected device; every other zone keeps
its current state, and a device with none of its zones in the preset is left alone. It
exits with:

| Code | Meaning |
|---|---|
| 0 | every detected device the preset names was written (named devices that were not detected are ignored; only the zones the preset lists are written), or no startup preset is configured (nothing is touched) |
| 1 | could not start (session guard or elevated relaunch failed) |
| 2 | the preset reached no device (it lists no zone of any detected device, or every write failed) |
| 3 | the startup preset is missing or unreadable |
| 4 | partial: some devices were written, at least one failed |
| 5 | another instance (e.g. the tray app) owns the hardware; nothing was applied |

When the packaged build relaunches itself elevated (`runas`), the launcher cannot see
the elevated child's exit code: it returns only whether the relaunch started (0 or 1).
To read the real code, quit the tray app first (or you get 5) and use an elevated
PowerShell:

```powershell
python main.pyw --apply-quit; $LASTEXITCODE                      # from source
$p = Start-Process "C:\Program Files\RGBController\rgbctl.exe" `
       -ArgumentList '--apply-quit' -Wait -PassThru; $p.ExitCode  # installed (windowed exe)
```

Choose **Schedule…** beside **Presets** to edit the schedule. The defaults are **RGB-OFF at
12:45 AM** and **RGB-ON at 8:30 AM**, using Windows local time. Save the named presets or
pick existing ones. The tray app catches up on a missed switch when the PC wakes. Manually
loading a preset holds until the next switch.

Opening the app again brings the existing window forward. Starting a fresh bundled
instance from the Start menu requests administrator approval for RAM control.

---

## Security

This app does kernel-level SMBus I/O and raw GPU I2C; mistakes can corrupt hardware.
Controls are documented at each call site.

1. **PawnIO / signed module**: the app refuses to load `SmbusPIIX4.bin` unless a
   matching `*.bin.sha256` sidecar is present. A missing, empty or mismatched hash fails
   closed: RAM control is disabled and the app still runs. A sidecar saved with a BOM also
   fails, because the BOM stays in the hash field. `build.py` is stricter and aborts on a
   malformed or BOM sidecar instead of shipping a module the app would refuse.
2. **SMBus write allowlist (brick prevention)**: DDR5 SPD EEPROM lives at `0x50–0x57`
   on the same bus — a stray write can permanently corrupt RAM and prevent boot.
   `hw/pawnio_smbus.py` rejects every write outside `0x70–0x77`. Besides the public
   write methods, `PawnIOSMBus._xfer` — the only routine that reaches the driver —
   checks the raw address before any masking or driver call, so no caller can bypass
   it. Verified by `tests/test_smbus_guard.py`.
3. **Least privilege**: USB HID and GPU I2C need no admin; only RAM SMBus does. The
   packaged app still runs elevated as a whole: the sign-in task uses the highest run
   level, and a non-elevated launch of the packaged exe relaunches through UAC. The HID
   and ADL code therefore runs with admin rights too.
4. **Autostart** uses a per-user interactive sign-in task registered by administrator-approved
   setup. The task runs the protected Program Files copy. The packaged PawnIO module and
   hash live in the same protected install.
5. **GPU validation**: no GPU I2C at all (not even the init queries) until the primary
   ADL adapter is verified as the exact supported card,
   `PCI\VEN_1002&DEV_7550&SUBSYS_54031849`. The ASRock subvendor `0x1849` alone is not
   enough: the board's Ryzen iGPU reports it too (`DEV_164E&SUBSYS_364E1849`). The
   primary-adapter lookup has no fallback index.
6. **NVRAM flash**: the RAM controller's save-to-hardware write (`0x80A0 = 0x02`) exists
   only as `ENEDRAMDevice.save_to_hardware()`. No colour change, preset or schedule calls
   it, and the UI does not offer it yet.
7. **Presets**: JSON only (never `pickle`), schema-validated and value-clamped on load.
   The `enabled` flag honours only booleans, integers (0 = off) and `"true"`/`"false"`
   (any case, spaces ignored). Any other value falls back to enabled.
8. **Supply chain**: runtime deps are pinned in `requirements.txt`; the build toolchain
   and transitive bundle dependencies in `requirements-build.txt`. `build.py` refuses an
   environment that does not match and records what it built from.

Run the tests (no hardware needed; install pytest first). `tests/test_smbus_guard.py`
is the security gate:

```bash
RGBCTL_MOCK=1 python -m pytest -q             # whole hardware-free suite
python -m pytest tests/test_smbus_guard.py -q  # SMBus allowlist only
```

In WSL, cap memory and time (a runaway test once OOM-crashed WSL):

```bash
(ulimit -v 3000000; RGBCTL_MOCK=1 timeout 90 uv run --offline --no-project --with pytest python -m pytest -q -p no:cacheprovider)
```

---

## Hardware notes

> Live lighting has not been re-validated since the `fix/review-findings` changes. On
> the rig, only the GPU identify run (zero I2C, VERIFIED on adapter 7) has been
> repeated. "Working" below describes the last live test before those changes.

### GPU (RX 9070 XT Steel Legend) — working

- Transport: ADL I2C via `ADL2_Display_WriteAndReadI2C`, OEM line 1, address `0x6C`.
- Target is the index `ADL2_Adapter_Primary_Get` returns (5 when validated, 7 after a later
  restart) and only after its card matches `VEN_1002 DEV_7550 SUBSYS_54031849` — never enum
  index 0, which is the board's Ryzen iGPU.
  The transport refuses all I2C until that adapter's card identity is verified.
  ADL lists 10 indices on this rig:

  | ADL indices | PCI | Card | PNP identity |
  |---|---|---|---|
  | 0–4 | 115:0.0 | Ryzen iGPU | `PCI\VEN_1002&DEV_164E&SUBSYS_364E1849` |
  | 5–9 | 3:0.0 | RX 9070 XT Steel Legend | `PCI\VEN_1002&DEV_7550&SUBSYS_54031849` |

  `python tests\gpu_diagnostic.py` prints this table, the primary index and a
  `VERIFIED` / `NOT VERIFIED` verdict without any I2C. Active tests need
  `--test init` or `--test colors`, a verified card, and typing `YES`.
- Active zones: Top Side (channel 6), Fan (channel 7). No physical ARGB header on this card.
- Protocol: init sequence + 12-byte colour packet per zone, 20 ms between zones. The
  20 ms gap also holds from the last packet of one write to the first packet of the
  next, so animation never packs packets closer. A failed init query is logged and
  detection continues.
- **SignalRGB must be closed** — its render loop overwrites every write.

### Polychrome USB (X870 Pro RS) — working

- Disconnected zones excluded at probe: `0x02` (ARGB Header 1), `0x07` (Audio/ARGB Header 3).
  If the zone probe fails, the fallback set is `0x00` (RGB Header 1) and `0x03` (ARGB
  Header 2, the AIO).
- ARGB header zones (0x03) use GRB wire order; all other zones use RGB. `RGSWAP_CFG`
  register returns 0 for all zones on this board and is not used for ordering decisions.
  Its write-back (as OpenRGB does) is deferred to the first apply, and skipped when the
  probe got no valid RGSWAP reply.
- Breathing, strobe, cycle and rainbow are the board's own hardware effects: each is
  sent once per change and then runs without USB traffic. Zones are whole-colour.
  Per-LED direct streaming (the `0xE3`/`0xE4` path) is not implemented.

### RAM (ADATA XPG Lancer Blade DDR5) — working (needs PawnIO)

- SMBus via PawnIO AMD PIIX4. Write allowlist enforced: `0x70–0x77` only.
- A slot counts as a DIMM only when its name register (`0x1000`) holds at least 4
  printable ASCII bytes, e.g. `AUDA0-E6K5-0101`. Up to 16 bytes are read. With `-v`,
  each DIMM logs `ENE DDR5 RGB at 0x7N: '<name>' (<n> LEDs)`. A skipped slot that
  answered logs the reason.
- The effect-mode setup (effect mode, STATIC, speed, direction) is written on the first
  apply, not at detection. A partial setup is retried on the next apply.
- Colour registers are written R, B, G, then the apply register. All DIMMs share one
  PawnIO handle.

---

## Layout

```
rgbctl/
  core/      device, color+effects, engine, registry, presets, schedule (daily preset switches)
  backends/  polychrome_usb, asrock_gpu_adl, ene_dram_smbus, mock
  hw/        pawnio_smbus (SMBus trust boundary), adl_i2c (GPU), adlx_i2c (rejected, unused)
  ui/        app (window), tray, color_picker, coalesce (picker-drag write batching)
  instance.py  Windows single-instance guard + show-window signal
  main.py    entrypoint (--apply-quit / --minimized / gui)
modules/     SmbusPIIX4.bin + pinned hash (gitignored — set up manually)
scripts/     Install RGBController.cmd/.ps1 (copied into dist\ by build.py)
tests/       hardware-free pytest suite; test_smbus_guard.py is the security gate.
             gpu_diagnostic.py is a manual Windows script (real I/O), not a test.
build.py     PyInstaller build with pin verification + BUILD-MANIFEST.txt
main.pyw     windowed launcher: every `python main.pyw …` command and PyInstaller's entry script
requirements.txt        runtime direct dependencies (exact pins)
requirements-build.txt  -r requirements.txt + PyInstaller toolchain + transitive pins
```
