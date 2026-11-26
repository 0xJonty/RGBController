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
RAM control also needs an elevated process; the packaged build requests it itself.

Both files are gitignored, so a fresh clone has neither. If an earlier build is
installed, its copies are in `C:\Program Files\RGBController\_internal\modules\`. Copying
the sidecar back is safe only when the `.bin` here is the same official file; `build.py`
aborts on any mismatch.

## Sidecar format

`SmbusPIIX4.bin.sha256` holds the module's SHA-256 as hex. Only the first
whitespace-separated field is used, so `sha256sum`-style `<hash>  SmbusPIIX4.bin` also
works, and case does not matter.

- **ASCII, no byte-order mark.** The snippet above writes plain ASCII. In Windows
  PowerShell 5.1, `>` redirection and `Out-File` with no `-Encoding` write UTF-16 LE
  with a BOM, and `-Encoding utf8` writes UTF-8 with a BOM. The app keeps a BOM
  as part of the hash and refuses the module.
- **Empty sidecar** (zero bytes or whitespace only): refused, logged as
  `pinned hash file … is empty`.
- **Mismatch**: if the file's SHA-256 differs from the sidecar, the app logs
  `SMBus module hash mismatch` and refuses to load the module. RAM control stays off;
  the rest of the app runs.
- **Missing sidecar** next to a present `.bin`: refused, logged as
  `no pinned hash`.

## Build check

`build.py` checks the module before every build and records the result as the
`SmbusPIIX4.bin:` line of `dist/rgbctl/BUILD-MANIFEST.txt`:

| Manifest status | Meaning |
|---|---|
| `verified sha256 <hash>` | `.bin` matches an ASCII sidecar; the installed app will load it |
| `bundled UNVERIFIED (no .sha256; refused at runtime)` | `.bin` present, no sidecar: it ships (the whole folder is bundled) but the app refuses it |
| `not bundled` | no `.bin`; RAM control is disabled in that build |

The build aborts instead of writing a manifest when the hash does not match (a tampered
module), when the sidecar's first field is not 64 hex digits (including an empty or
undecodable sidecar), or when the hash matches but the sidecar has a UTF-8/16/32 BOM.
Check for `verified sha256` before you install a build.

> Security: the app refuses to load the module unless `SmbusPIIX4.bin.sha256` exists and
> matches the file's SHA-256. This prevents a swapped/tampered kernel module from loading.
> Only generate the sidecar from a module you downloaded from the official release above.
