"""Preset persistence — JSON only, schema-validated, clamped.

SECURITY: presets may be shared between users. We use JSON (never pickle) and
validate/clamp every field on load so a malicious or corrupt preset cannot inject
code or push out-of-range values toward hardware.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .color import MODES, RGB

CONFIG_DIR = Path(os.environ.get("APPDATA", Path.home())) / "rgbctl"
PRESET_DIR = CONFIG_DIR / "presets"
SETTINGS_FILE = CONFIG_DIR / "settings.json"

MAX_NAME = 64
# Windows maps these stems to devices even with an extension ("CON.json"): saving a
# preset under one would open the device, not a file. Superscript digits count too.
_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"{p}{d}" for p in ("COM", "LPT") for d in "0123456789\u00b9\u00b2\u00b3"}
)


@dataclass
class ZoneState:
    color: RGB = field(default_factory=lambda: RGB(255, 255, 255))
    enabled: bool = True


@dataclass
class Preset:
    name: str
    mode: str = "static"
    speed: int = 5
    # device id -> {zone key -> ZoneState}
    zones: dict[str, dict[str, ZoneState]] = field(default_factory=dict)

    def to_json(self) -> dict:
        return {
            "name": self.name,
            "mode": self.mode,
            "speed": self.speed,
            "zones": {
                dev: {z: {"color": st.color.to_hex(), "enabled": st.enabled}
                      for z, st in zmap.items()}
                for dev, zmap in self.zones.items()
            },
        }

    @staticmethod
    def from_json(data: dict) -> "Preset":
        # Validate + clamp every field. Unknown keys ignored; bad values coerced.
        name = str(data.get("name", "unnamed"))[:64]
        mode = data.get("mode", "static")
        if mode not in MODES:
            mode = "static"
        try:
            speed = int(data.get("speed", 5))
        except (TypeError, ValueError, OverflowError):
            speed = 5
        speed = max(1, min(10, speed))

        zones: dict[str, dict[str, ZoneState]] = {}
        raw_zones = data.get("zones", {})
        if isinstance(raw_zones, dict):
            for dev, zmap in raw_zones.items():
                if not isinstance(zmap, dict):
                    continue
                out: dict[str, ZoneState] = {}
                for zkey, st in zmap.items():
                    if not isinstance(st, dict):
                        continue
                    try:
                        color = RGB.from_hex(str(st.get("color", "#ffffff")))
                    except (ValueError, IndexError):
                        color = RGB(255, 255, 255)
                    out[str(zkey)] = ZoneState(color, _parse_enabled(st.get("enabled", True)))
                zones[str(dev)] = out
        return Preset(name=name, mode=mode, speed=speed, zones=zones)


def _parse_enabled(value: object) -> bool:
    # bool("false") is True, so a hand-edited preset could silently enable a zone.
    # Accept only unambiguous spellings; anything else falls back to the default.
    if isinstance(value, bool):  # before int: bool is an int subclass
        return value
    if isinstance(value, int):
        return value != 0  # 0 -> False; 1 (and any other int) -> True
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("true", "false"):
            return text == "true"
    return True


def _ensure_dirs() -> None:
    PRESET_DIR.mkdir(parents=True, exist_ok=True)


def list_presets() -> list[str]:
    if not PRESET_DIR.exists():
        return []
    return sorted(p.stem for p in PRESET_DIR.glob("*.json"))


def _write_json(path: Path, data: dict) -> None:
    handle = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, delete=False,
    )
    temp = Path(handle.name)
    try:
        with handle:
            json.dump(data, handle, indent=2)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def safe_name(name: str) -> str:
    """The file stem `save(name)` writes: filtered, capped, never a Windows device name."""
    safe = "".join(c for c in str(name) if c.isalnum() or c in " -_").strip()
    safe = safe[:MAX_NAME].rstrip(" .")  # Windows drops trailing dots/spaces silently
    if not safe:
        return "unnamed"
    if safe.upper() in _RESERVED:
        safe += "_"
    return safe


def find_existing(name: str) -> str | None:
    """The saved preset that saving `name` would replace, if any.

    Case-insensitive because the Windows file system is: "Night" and "night" are one
    file there, so a save under either name replaces the other.
    """
    target = safe_name(name).upper()
    return next((n for n in list_presets() if n.upper() == target), None)


@dataclass(frozen=True)
class SavePlan:
    """What saving a typed name will do, decided before anything is written.

    `final` is the exact file stem `save()` will write: the existing preset's spelling
    on a case-insensitive clash, else `safe_name(typed)`. `replaces` is True when that
    overwrites a saved preset; `renamed` when `final` differs from the stripped input,
    so the user must be shown the name that is actually used.
    """

    final: str
    replaces: bool
    renamed: bool


def plan_save(typed: str) -> SavePlan:
    typed = str(typed).strip()
    safe = safe_name(typed)
    existing = find_existing(safe)
    # Keep the existing file's spelling: on Windows "night" overwrites "Night.json"
    # anyway, and schedule entries refer to the preset by that name.
    final = existing if existing is not None else safe
    return SavePlan(final=final, replaces=existing is not None, renamed=final != typed)


def save(preset: Preset) -> str:
    """Write the preset under `safe_name(preset.name)` and return that final name."""
    _ensure_dirs()
    safe = safe_name(preset.name)
    data = preset.to_json()
    data["name"] = safe  # the stored name always matches the file it lives in
    _write_json(PRESET_DIR / f"{safe}.json", data)
    return safe


def _preset_path(name: str) -> Path | None:
    if not isinstance(name, str) or not name or any(c in name for c in "\\/:\0"):
        return None
    return PRESET_DIR / f"{name}.json"


def load(name: str) -> Preset | None:
    path = _preset_path(name)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return Preset.from_json(data) if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def delete(name: str) -> None:
    path = _preset_path(name)
    if path is not None:
        path.unlink(missing_ok=True)


# --- app settings (startup preset, window prefs) ---

def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(settings: dict) -> None:
    _ensure_dirs()
    _write_json(SETTINGS_FILE, settings)


def save_last_preset(name: str) -> None:
    s = load_settings()
    s["last_preset"] = name
    save_settings(s)


def load_last_preset() -> str | None:
    return load_settings().get("last_preset")
