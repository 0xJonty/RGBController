"""Preset persistence — JSON only, schema-validated, clamped.

SECURITY: presets may be shared between users. We use JSON (never pickle) and
validate/clamp every field on load so a malicious or corrupt preset cannot inject
code or push out-of-range values toward hardware. See plan §6.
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
                    out[str(zkey)] = ZoneState(color, bool(st.get("enabled", True)))
                zones[str(dev)] = out
        return Preset(name=name, mode=mode, speed=speed, zones=zones)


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


def save(preset: Preset) -> str:
    _ensure_dirs()
    safe = "".join(c for c in preset.name if c.isalnum() or c in " -_").strip() or "unnamed"
    _write_json(PRESET_DIR / f"{safe}.json", preset.to_json())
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
