"""Device discovery — iterate every backend, return only what is present.

Backends are imported lazily and their `detect()` is wrapped so a broken/absent
backend (missing DLL, no admin, unplugged device) degrades gracefully: it logs and
contributes zero devices instead of taking the whole app down. This is what lets the
app launch on any machine, with or without each piece of hardware.

Ownership: `detect()` returns an `Inventory` that keeps every backend which produced a
device, because that backend owns the transport its devices borrow (ADL context,
PawnIO handle). A backend that found nothing, or raised part-way through, is closed
immediately so a transport it opened before failing is not leaked.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field

from .device import Backend, Device

log = logging.getLogger("rgbctl.registry")


@dataclass
class Inventory:
    """Detected devices plus the backends that own their transports.

    `close()` releases each kept backend once. Close the devices first (the engine
    does) — they borrow those transports.
    """

    devices: list[Device]
    backends: list[Backend]
    _closed: bool = field(default=False, init=False, repr=False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for b in self.backends:
            _close_backend(b)


def _close_backend(b: Backend) -> None:
    close = getattr(b, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception as e:
        log.warning("backend %s close() failed: %s", getattr(b, "name", b), e)


def _backends() -> list[Backend]:
    """Instantiate all backends. Import errors (e.g. hidapi missing) are non-fatal."""
    backends: list[Backend] = []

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


def detect() -> Inventory:
    inventory = Inventory([], [])
    try:
        for b in _backends():
            try:
                found = list(b.detect())
            except Exception as e:
                log.warning("backend %s detect() failed: %s", b.name, e)
                found = []
            if not found:
                # Nothing to own the transport through shutdown: release it now.
                _close_backend(b)
                continue
            inventory.backends.append(b)
            for d in found:
                log.info("detected %s on %s (%d zones)", d.name, d.bus, len(d.zones))
                inventory.devices.append(d)
    except BaseException:
        inventory.close()
        raise
    return inventory
