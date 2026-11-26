"""Build a Windows --onedir bundle with PyInstaller.

--onedir starts faster than --onefile (no per-launch unpack). Bundles the modules/
directory (PawnIO .bin + pinned hash) and stages the installer beside the bundle.

SECURITY: this script verifies the bundled SmbusPIIX4.bin against its
pinned SHA-256 sidecar before building, so a tampered module can't ship in a release.
A .bin without a sidecar still ships (modules/ is bundled whole) but the app refuses to
load it; the manifest records it as UNVERIFIED rather than as absent.

REPRODUCIBILITY: before building it checks that the interpreter is the tested target
(CPython 3.12, win-amd64) and that every installed package matches its `==` pin in
requirements-build.txt (following `-r` includes). Installed distributions that no file
pins are listed as a warning (they may be bundled, but nothing records their version).
After a successful build it writes dist/rgbctl/BUILD-MANIFEST.txt with the verification
outcome and every installed distribution, so each bundle records the exact set it was
built from.

Run on Windows:  pip install -r requirements-build.txt
                 python build.py [--allow-unpinned]
"""

from __future__ import annotations

import argparse
import codecs
import hashlib
import importlib.metadata
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODULE = ROOT / "modules" / "SmbusPIIX4.bin"
MODULE_SHA = MODULE.parent / "SmbusPIIX4.bin.sha256"
BUILD_REQUIREMENTS = ROOT / "requirements-build.txt"
BUNDLE = ROOT / "dist" / "rgbctl"
MANIFEST = BUNDLE / "BUILD-MANIFEST.txt"
# BUILD-MANIFEST.txt module statuses besides "verified sha256 <hash>". modules/ is
# bundled whole, so a .bin without its sidecar ships but the app refuses to load it.
MODULE_NOT_BUNDLED = "not bundled"
MODULE_UNVERIFIED = "bundled UNVERIFIED (no .sha256; refused at runtime)"

# The working bundle ships python312.dll and *.cp312-win_amd64.pyd extensions.
TARGET_PYTHON = (3, 12)
TARGET_PLATFORM = "win-amd64"

_COMMENT = re.compile(r"(^|\s)#.*$")
_REQUIREMENT = re.compile(
    r"^(?P<name>[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*"
    r"(?:\[[^\]]*\])?\s*"            # extras do not change which version is installed
    r"(?P<spec>[^;]*?)\s*"
    r"(?:;\s*(?P<marker>.+?))?\s*$"
)
_EXACT = re.compile(r"^==\s*(?P<version>[^\s,=*!<>~]+)$")
_HEX_SHA256 = re.compile(r"[0-9a-fA-F]{64}")

# pip's auto_decode: a BOM selects the codec. UTF-32 is tested before UTF-16 because the
# UTF-32-LE BOM begins with the UTF-16-LE one.
_BOMS = (
    (codecs.BOM_UTF32_LE, "utf-32-le"),
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_CODING = re.compile(rb"coding[:=]\s*([-\w.]+)")  # PEP 263 cookie, as pip honours it

# Installed to build the environment, never imported by the app or by PyInstaller.
_INSTALLER_TOOLS = frozenset({"pip"})


@dataclass(frozen=True)
class Requirement:
    name: str              # PEP 503 normalized
    version: str | None    # the exact `==` pin, or None when not pinned exactly
    marker: str | None
    origin: str            # "file:line" for error messages


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def read_requirements_text(path: Path) -> str:
    """Decode a requirements file the way pip does: BOM, then a PEP 263 coding line in
    the first two lines, else UTF-8. Undecodable files abort the build cleanly."""
    try:
        data = path.read_bytes()
    except OSError as e:
        raise SystemExit(f"ABORT: cannot read {path}: {e.strerror or e}") from None
    encoding = "utf-8"
    for bom, name in _BOMS:
        if data.startswith(bom):
            data, encoding = data[len(bom):], name
            break
    else:
        for line in data.split(b"\n")[:2]:
            cookie = _CODING.search(line) if line.startswith(b"#") else None
            if cookie:
                encoding = cookie.group(1).decode("ascii")
                break
    try:
        text = data.decode(encoding)
        if "\0" in text:
            # NUL is valid UTF-8, so BOM-less UTF-16 would otherwise "parse" as garbage.
            raise ValueError("contains NUL characters (UTF-16/32 without a BOM?)")
    except (ValueError, LookupError) as e:  # UnicodeDecodeError is a ValueError
        raise SystemExit(f"ABORT: {path}: cannot decode as {encoding}: {e}. Save it as "
                         "UTF-8 (pip also accepts a UTF-16/32 BOM).") from None
    return text


def _logical_lines(text: str) -> Iterable[tuple[int, str]]:
    """Yield (first line number, line) with comments removed and `\\` joins applied."""
    buf, start = "", 0
    for number, raw in enumerate(text.splitlines(), 1):
        line = _COMMENT.sub("", raw).rstrip()
        if not buf:
            start = number
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        if buf.strip():
            yield start, buf.strip()
        buf = ""
    if buf.strip():
        yield start, buf.strip()


def parse_requirements(path: Path, _seen: frozenset[Path] = frozenset()) -> list[Requirement]:
    """Parse a pip requirements file, following `-r`/`--requirement` includes."""
    path = path.resolve()
    if path in _seen:
        raise ValueError(f"{path}: recursive -r include")
    seen = _seen | {path}
    found: list[Requirement] = []
    for number, line in _logical_lines(read_requirements_text(path)):
        origin = f"{path.name}:{number}"
        include = re.match(r"^(?:-r|--requirement)(?:\s*=\s*|\s+|(?=\S))(?P<file>\S+)$", line)
        if include:
            found += parse_requirements(path.parent / include["file"], seen)
            continue
        if line.startswith("-"):
            continue  # other pip options (index URLs, constraints) pin nothing
        match = _REQUIREMENT.match(line)
        if not match:
            raise ValueError(f"{origin}: cannot parse requirement {line!r}")
        exact = _EXACT.match(match["spec"].replace(" ", ""))
        found.append(Requirement(
            normalize(match["name"]),
            exact["version"] if exact else None,
            match["marker"],
            origin,
        ))
    return found


def _marker_applies(marker: str) -> bool:
    # `packaging` is pinned in requirements-build.txt (PyInstaller needs it too), so it is
    # present wherever a build can run.
    # Without it, check the pin anyway: a false failure is overridable, a skip is not.
    try:
        from packaging.markers import Marker
    except ImportError:
        return True
    try:
        return Marker(marker).evaluate()
    except Exception:
        return True


def _installed_version(name: str) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def find_mismatches(
    requirements: Iterable[Requirement],
    installed: Callable[[str], str | None] | None = None,
    marker_applies: Callable[[str], bool] | None = None,
) -> list[str]:
    """Describe every requirement the environment does not satisfy exactly."""
    installed = installed or _installed_version
    marker_applies = marker_applies or _marker_applies
    problems: list[str] = []
    for req in requirements:
        if req.marker and not marker_applies(req.marker):
            continue
        have = installed(req.name)
        if req.version is None:
            problems.append(f"{req.name}: not pinned with == ({req.origin})")
        elif have is None:
            problems.append(f"{req.name}: pinned {req.version}, not installed ({req.origin})")
        elif have != req.version:
            problems.append(f"{req.name}: pinned {req.version}, installed {have} ({req.origin})")
    return problems


def check_interpreter(
    implementation: str = sys.implementation.name,
    version: tuple[int, ...] = tuple(sys.version_info[:2]),
    plat: str = sysconfig.get_platform(),
) -> list[str]:
    problems = []
    if implementation != "cpython":
        problems.append(f"interpreter: {implementation}, expected cpython")
    if tuple(version[:2]) != TARGET_PYTHON:
        got, want = ".".join(map(str, version[:2])), ".".join(map(str, TARGET_PYTHON))
        problems.append(f"python: {got}, expected {want}")
    if plat != TARGET_PLATFORM:
        problems.append(f"platform: {plat}, expected {TARGET_PLATFORM} (64-bit)")
    return problems


def _distributions() -> dict[str, str]:
    """Normalized name -> `Name==version` for every distribution on sys.path."""
    found: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            # First on sys.path wins, matching what PyInstaller's imports resolve to.
            found.setdefault(normalize(name), f"{name}=={dist.version}")
    return found


def installed_distributions() -> list[str]:
    """Sorted `name==version` for every distribution visible to this interpreter."""
    return sorted(_distributions().values(), key=str.lower)


def find_unpinned(
    requirements: Iterable[Requirement], installed: dict[str, str] | None = None,
) -> list[str]:
    """Installed distributions (`Name==version`) that no requirements file names.

    The pin gate only checks what the files list, so a transitive dependency that is
    installed but unlisted would otherwise ship unrecorded. pip itself is excluded: it
    builds the environment and is never imported by the app or PyInstaller.
    """
    if installed is None:
        installed = _distributions()
    named = {r.name for r in requirements}
    return sorted((spec for key, spec in installed.items()
                   if key not in named and key not in _INSTALLER_TOOLS), key=str.lower)


def pins_status(pins_verified: bool, unpinned: Iterable[str] = ()) -> str:
    """The manifest's verdict. "yes" only when every pin matched AND nothing installed
    is left unpinned; an overridden mismatch is never reported as verified."""
    unpinned = list(unpinned)
    if not pins_verified:
        return "NO (--allow-unpinned)"
    if unpinned:
        return (f"partial (every == pin matched; {len(unpinned)} installed "
                "distribution(s) not pinned, listed below)")
    return "yes"


def manifest_text(pins_verified: bool, module_status: str,
                  unpinned: Iterable[str] = ()) -> str:
    """`module_status` is what `_verify_module()` returned for SmbusPIIX4.bin."""
    unpinned = list(unpinned)
    lines = [
        "# rgbctl build manifest: the environment this bundle was built from.",
        f"python: {platform.python_implementation()} {platform.python_version()}"
        f" ({sysconfig.get_platform()}, {platform.architecture()[0]})",
        f"python-build: {sys.version}",
        f"os: {platform.platform()}",
        f"pins-verified: {pins_status(pins_verified, unpinned)}",
        f"SmbusPIIX4.bin: {module_status}",
    ]
    if unpinned:
        lines += ["", "# installed but not pinned in requirements-build.txt", *unpinned]
    lines += ["", "# installed distributions", *installed_distributions()]
    return "\n".join(lines) + "\n"


def read_module_hash(path: Path) -> tuple[str, str | None]:
    """(lower-case SHA-256, BOM codec or None) from a .sha256 sidecar's first field.

    Read as bytes so the build machine's locale cannot change the result. A UTF-8/16/32
    BOM is stripped so the pinned value can still be compared (a re-saved sidecar is
    not reported as a tampered module); the caller then rejects the BOM. The app reads
    the sidecar with `Path.read_text()` (the locale's default codec), which keeps a BOM
    in the first field (or fails to decode it), so the hash never matches and the
    module is refused (fail-closed).
    """
    try:
        data = path.read_bytes()
    except OSError as e:
        raise SystemExit(f"ABORT: cannot read {path}: {e.strerror or e}") from None
    encoding = None
    for bom, name in _BOMS:
        if data.startswith(bom):
            data, encoding = data[len(bom):], name
            break
    try:
        fields = data.decode(encoding or "ascii").split()
    except UnicodeDecodeError:
        fields = []
    if not fields or not _HEX_SHA256.fullmatch(fields[0]):
        raise SystemExit(f"ABORT: {path.name} is not a hex SHA-256 (save it as ASCII)")
    return fields[0].lower(), encoding


def _verify_module() -> str:
    """Check SmbusPIIX4.bin against its sidecar; return its BUILD-MANIFEST.txt status.
    Aborts on a hash mismatch or an unusable sidecar."""
    if not MODULE.exists():
        print("WARNING: modules/SmbusPIIX4.bin is missing; RAM (SMBus) control will be "
              "disabled at runtime until it is added.")
        return MODULE_NOT_BUNDLED
    if not MODULE_SHA.exists():
        print("WARNING: modules/SmbusPIIX4.bin has no .sha256 sidecar. It is bundled, but "
              "the app refuses to load it, so RAM (SMBus) control stays disabled until "
              "its hash is pinned (see modules/README.md).")
        return MODULE_UNVERIFIED
    expected, bom = read_module_hash(MODULE_SHA)
    try:
        actual = hashlib.sha256(MODULE.read_bytes()).hexdigest()
    except OSError as e:
        raise SystemExit(f"ABORT: cannot read {MODULE}: {e.strerror or e}") from None
    if actual != expected:
        raise SystemExit(f"ABORT: SmbusPIIX4.bin hash mismatch (expected {expected}, "
                         f"got {actual}). Refusing to build a tampered bundle.")
    if bom is not None:
        raise SystemExit(
            f"ABORT: SmbusPIIX4.bin matches its pinned hash, but {MODULE_SHA.name} is "
            f"saved as {bom.upper()} with a byte-order mark. The app reads it as ASCII "
            "and would refuse to load the module. Save it as ASCII (see modules/README.md).")
    print("SmbusPIIX4.bin hash OK")
    return f"verified sha256 {actual}"


def _verify_environment(allow_unpinned: bool) -> tuple[bool, list[str]]:
    """(pins matched, installed-but-unpinned distributions); aborts on a mismatch
    unless overridden. Unpinned extras only warn: they are recorded in the manifest."""
    try:
        requirements = parse_requirements(BUILD_REQUIREMENTS)
    except ValueError as e:
        raise SystemExit(f"ABORT: {e}") from None
    unpinned = find_unpinned(requirements)
    if unpinned:
        print("WARNING: installed but not pinned in requirements-build.txt (recorded in "
              "BUILD-MANIFEST.txt; pin them for a reproducible bundle):\n  "
              + "\n  ".join(unpinned))
    problems = check_interpreter() + find_mismatches(requirements)
    if not problems:
        print("Build environment matches requirements-build.txt")
        return True, unpinned
    report = "\n  ".join(problems)
    if not allow_unpinned:
        raise SystemExit(
            "ABORT: the build environment does not match the tested dependency set:\n  "
            f"{report}\nInstall it with `pip install -r requirements-build.txt` in a "
            "CPython 3.12 x64 venv, or pass --allow-unpinned to build anyway.")
    print(f"WARNING: building with an unpinned environment (--allow-unpinned):\n  {report}")
    return False, unpinned


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-unpinned", action="store_true",
                        help="build even if the interpreter or packages differ from the pins")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        raise SystemExit("Run build.py with Windows Python.")
    pins_verified, unpinned = _verify_environment(args.allow_unpinned)
    module_status = _verify_module()
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--name", "rgbctl",
        "--windowed",                 # no console (.pyw equivalent)
        "--onedir",
        "--add-data", f"{ROOT / 'modules'};modules",
        # Backend modules are imported via __import__(f"rgbctl.backends.{name}", ...)
        # in registry.py — PyInstaller can't see dynamic strings, so list them explicitly.
        "--hidden-import", "rgbctl.backends.polychrome_usb",
        "--hidden-import", "rgbctl.backends.asrock_gpu_adl",
        "--hidden-import", "rgbctl.backends.ene_dram_smbus",
        "--hidden-import", "rgbctl.backends.mock",
        # hidapi is imported as "hid" at runtime inside polychrome_usb.detect().
        "--hidden-import", "hid",
        # pystray on Windows needs its win32 backend.
        "--hidden-import", "pystray._win32",
        # CustomTkinter loads theme JSON files at runtime; --collect-all bundles them.
        "--collect-all", "customtkinter",
        str(ROOT / "main.pyw"),
    ]
    print(" ".join(cmd))
    result = subprocess.call(cmd, cwd=ROOT)
    if result == 0:
        MANIFEST.write_text(manifest_text(pins_verified, module_status, unpinned),
                            encoding="utf-8")
        print(f"Wrote {MANIFEST.relative_to(ROOT)}")
        for name in ("Install RGBController.cmd", "Install RGBController.ps1"):
            shutil.copyfile(ROOT / "scripts" / name, ROOT / "dist" / name)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
