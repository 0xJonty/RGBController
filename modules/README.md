# PawnIO modules

RAM (DDR5) RGB control needs kernel-level SMBus access through **PawnIO**.

## Setup (one time)

1. Install **PawnIO** (use the official, *signed* edition):
   https://pawnio.eu/  → Download → run `PawnIO_setup.exe`.
2. Download **`SmbusPIIX4.bin`** (AMD FCH SMBus) from the PawnIO.Modules releases:
   https://github.com/namazso/PawnIO.Modules/releases
3. Put `SmbusPIIX4.bin` in **this folder**.
4. Pin its hash so the app will load it (fail-closed security check):

   ```powershell
   # from the repo root, in PowerShell:
   (Get-FileHash modules\SmbusPIIX4.bin -Algorithm SHA256).Hash.ToLower() `
     | Out-File -Encoding ascii -NoNewline modules\SmbusPIIX4.bin.sha256
   ```

Without these files the app still runs — it just skips RAM control and logs a notice.

> Security: the app refuses to load the module unless `SmbusPIIX4.bin.sha256` exists and
> matches the file's SHA-256. This prevents a swapped/tampered kernel module from loading.
> Only generate the sidecar from a module you downloaded from the official release above.
