"""Live state shared between the bridge and the setup UI (they run in one process).

The bridge writes the latest raw datapoints and health of each device here; the
setup UI reads them to show live values and status. Nothing here is persisted.
"""
from __future__ import annotations

import threading
from typing import Any

_lock = threading.RLock()
_devices: dict[str, dict[str, Any]] = {}
_bridge: Any = None


def update(name: str, **fields: Any) -> None:
    with _lock:
        _devices.setdefault(name, {}).update(fields)


def snapshot(name: str) -> dict[str, Any]:
    with _lock:
        return dict(_devices.get(name, {}))


def forget(name: str) -> None:
    with _lock:
        _devices.pop(name, None)


def set_bridge(bridge: Any) -> None:
    global _bridge
    with _lock:
        _bridge = bridge


def clear_device_topics(name: str, aliases: list[str] | None = None) -> bool:
    """Ask the running bridge to clear a device's retained MQTT topics."""
    with _lock:
        bridge = _bridge
    if bridge is None:
        return False
    bridge.clear_topics(name, aliases or [])
    return True
