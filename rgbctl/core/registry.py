"""Device discovery — iterate every backend, return only what is present.

Backends are imported lazily and their `detect()` is wrapped so a broken/absent
backend (missing DLL, no admin, unplugged device) degrades gracefully: it logs and
contributes zero devices instead of taking the whole app down. This is what lets the
app launch on any machine, with or without each piece of hardware.
"""

from __future__ import annotations

import logging
import os

from .device import Device

log = logging.getLogger("rgbctl.registry")


def _backends():
    """Instantiate all backends. Import errors (e.g. hidapi missing) are non-fatal."""
    backends = []

    from ..backends.mock import MockBackend
    backends.append(MockBackend())
    if os.environ.get("RGBCTL_MOCK") == "1":
        return backends

    for modname, clsname in (
        ("polychrome_usb", "PolychromeUSBBackend"),
        ("asrock_gpu_adl", "ASRockGPUBackend"),
        ("ene_dram_smbus", "ENEDRAMBackend"),
    ):
        try:
            mod = __import__(f"rgbctl.backends.{modname}", fromlist=[clsname])
            backends.append(getattr(mod, clsname)())
        except Exception as e:  # missing optional dep / import-time failure
            log.warning("backend %s unavailable: %s", modname, e)
    return backends


def detect() -> list[Device]:
    devices: list[Device] = []
    for b in _backends():
        try:
            found = b.detect()
        except Exception as e:
            log.warning("backend %s detect() failed: %s", b.name, e)
            continue
        for d in found:
            log.info("detected %s on %s (%d zones)", d.name, d.bus, len(d.zones))
            devices.append(d)
    return devices
