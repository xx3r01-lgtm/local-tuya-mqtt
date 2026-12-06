"""Single entry point: runs the MQTT bridge and (optionally) the setup web UI.

The setup UI writes config.yml; this process notices the change and restarts
the bridge in-process, so no second container or manual restart is needed.
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from pathlib import Path

from .bridge import TuyaMqttBridge
from .config import ConfigError, config_signature, load_config

LOG = logging.getLogger("tuya_mqtt")


def _mtime(path: Path):
    """Changes when config.yml or any per-device file changes."""
    return config_signature(path)


def _start_setup_ui() -> None:
    import uvicorn
    from .setup import app

    server = uvicorn.Server(uvicorn.Config(
        app, host=os.getenv("SETUP_HOST", "0.0.0.0"),
        port=int(os.getenv("SETUP_PORT", "8000")), log_level="info"))
    server.install_signal_handlers = lambda: None  # main thread owns signals
    threading.Thread(target=server.run, name="setup-ui", daemon=True).start()
    LOG.info("Setup UI listening on port %s", os.getenv("SETUP_PORT", "8000"))


def _run_bridge(bridge: TuyaMqttBridge) -> None:
    try:
        bridge.run()
    except Exception:
        LOG.exception("Bridge stopped unexpectedly")


def main() -> None:
    parser = argparse.ArgumentParser(description="Tuya Wi-Fi to MQTT bridge with setup UI")
    parser.add_argument("-c", "--config", default="/app/config/config.yml")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    path = Path(args.config)
    if args.check_config:
        print(f"Configuration OK: {len(load_config(path)['devices'])} device(s)")
        return

    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())

    if os.getenv("SETUP_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}:
        _start_setup_ui()

    bridge: TuyaMqttBridge | None = None
    thread: threading.Thread | None = None
    loaded_mtime = None
    warned = False
    try:
        while not stop.is_set():
            current = _mtime(path)
            changed = current != loaded_mtime
            died = thread is not None and not thread.is_alive()
            if bridge and (changed or died):
                bridge.stop()
                thread.join(timeout=15)
                bridge = thread = None
                if died and not changed:
                    stop.wait(5)  # back off before retrying after a crash
                    continue
            if bridge is None and current is not None:
                try:
                    bridge = TuyaMqttBridge(str(path))
                except ConfigError as exc:
                    if not warned:
                        LOG.error("Invalid configuration, waiting for a fix: %s", exc)
                        warned = True
                    loaded_mtime = current
                    bridge = None
                else:
                    warned = False
                    loaded_mtime = current
                    thread = threading.Thread(target=_run_bridge, args=(bridge,), name="bridge")
                    thread.start()
                    LOG.info("Bridge started from %s", path)
            elif bridge is None and not warned:
                LOG.info("No %s yet; use the setup UI to create it", path)
                warned = True
            stop.wait(2)
    finally:
        if bridge:
            bridge.stop()
            thread.join(timeout=15)


if __name__ == "__main__":
    main()
