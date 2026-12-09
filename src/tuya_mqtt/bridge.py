from __future__ import annotations

import json
import logging
import queue
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any

import paho.mqtt.client as mqtt
import tinytuya

from . import definitions, runtime
from .config import load_config, local_key_warnings

LOG = logging.getLogger("tuya_mqtt")


def coerce(value: Any, kind: str, scale: float = 1, enum: dict | None = None) -> Any:
    if enum and str(value) in enum:
        return enum[str(value)]
    if kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return bool(value)
    if kind == "int":
        return int(float(value) / scale) if scale != 1 else int(value)
    if kind == "float":
        return float(value) / scale
    if kind == "str":
        return str(value)
    return value


def encode_command(value: Any, spec: dict | None) -> Any:
    if not spec:
        return value
    kind = spec.get("type", "raw")
    enum = spec.get("commands") or spec.get("enum")
    if enum:
        # The config maps human-readable command values to Tuya DP values.
        if str(value) in enum:
            return enum[str(value)]
    if kind == "bool":
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "on", "yes"}
        return bool(value)
    if kind == "int":
        return int(float(value) / float(spec.get("scale", 1)))
    if kind == "float":
        return int(float(value) / float(spec.get("scale", 1)))
    if kind == "str":
        return str(value)
    return value


class TuyaMqttBridge:
    def __init__(self, config_path: str):
        self.config = load_config(config_path)
        self.mqtt_cfg = self.config["mqtt"]
        self.devices = self.config["devices"]
        self.debug = bool(self.config.get("debug"))
        LOG.setLevel(logging.DEBUG if self.debug else logging.INFO)
        if self.debug:
            LOG.info("Debug logging enabled: MQTT publishes and value changes will be logged")
        self._last_values: dict[str, dict[str, Any]] = {}
        self._hinted: set[str] = set()
        self.active = [d for d in self.devices if d.get("enabled", True)]
        # Per-device health, used for availability and diagnostics.
        self._health: dict[str, dict[str, Any]] = {
            d["topic_name"]: {"failures": 0, "online": None, "last_error": None, "last_seen": None}
            for d in self.devices}
        self.commands: queue.Queue[tuple[str, str, Any]] = queue.Queue()
        self.stop_event = threading.Event()
        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=self.mqtt_cfg["client_id"],
        )
        if self.mqtt_cfg.get("username"):
            self.client.username_pw_set(self.mqtt_cfg["username"], self.mqtt_cfg.get("password"))
        if self.mqtt_cfg.get("tls", False):
            self.client.tls_set()
        self.client.will_set(
            f"{self.mqtt_cfg['base_topic']}/bridge/availability", "offline",
            qos=int(self.mqtt_cfg["qos"]), retain=True,
        )
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message
        self._tuya: dict[str, Any] = {}
        self._last_poll: dict[str, float] = {}

    def _topic(self, *parts: str) -> str:
        return "/".join([str(self.mqtt_cfg["base_topic"]).strip("/")] + [p.strip("/") for p in parts])

    def _publish(self, topic: str, payload: Any, retain: bool | None = None):
        if not isinstance(payload, str):
            payload = json.dumps(payload, separators=(",", ":"), default=str)
        retain = self.mqtt_cfg["retain"] if retain is None else retain
        if self.debug:
            LOG.debug("PUBLISH %s%s %s", topic, " (retain)" if retain else "", payload)
        return self.client.publish(topic, payload, qos=int(self.mqtt_cfg["qos"]), retain=retain)

    # ---- availability and diagnostics -------------------------------------------------

    def _publish_availability(self, cfg: dict):
        online = self._health[cfg["topic_name"]]["online"]
        return self._publish(self._topic(cfg["topic_name"], "availability"), "online" if online else "offline")

    def _publish_diagnostics(self, cfg: dict):
        h = self._health[cfg["topic_name"]]
        return self._publish(self._topic(cfg["topic_name"], "diagnostics"), {
            "online": h["online"], "last_seen": h["last_seen"], "failures": h["failures"],
            "last_error": h["last_error"], "address": cfg["address"], "version": cfg["version"],
            "definition": cfg.get("definition_file"), "enabled": cfg.get("enabled", True)})

    def _record_success(self, cfg: dict) -> None:
        h = self._health[cfg["topic_name"]]
        h["failures"], h["last_error"] = 0, None
        h["last_seen"] = datetime.now(timezone.utc).isoformat()
        changed = h["online"] is not True
        h["online"] = True
        if changed:
            LOG.info("%s is online", cfg["topic_name"])
            self._publish_availability(cfg)
            self._publish_diagnostics(cfg)
        runtime.update(cfg["topic_name"], online=True, failures=0, last_error=None, last_seen=h["last_seen"])

    def _record_failure(self, cfg: dict, error: Any) -> None:
        """Count a failed poll; mark the device offline only after several in a row."""
        h = self._health[cfg["topic_name"]]
        h["failures"] += 1
        h["last_error"] = str(error)[:200]
        if h["failures"] >= int(cfg.get("offline_after_failures", 3)) and h["online"] is not False:
            h["online"] = False
            LOG.warning("%s is offline after %d failed polls", cfg["topic_name"], h["failures"])
            self._publish_availability(cfg)
        self._publish_diagnostics(cfg)
        runtime.update(cfg["topic_name"], online=h["online"], failures=h["failures"], last_error=h["last_error"])

    def clear_topics(self, topic_name: str, aliases: list[str] | None = None) -> None:
        """Remove a device's retained messages from the broker (used when a device is removed)."""
        topics = [self._topic(topic_name, t) for t in ("state", "raw", "availability", "diagnostics")]
        topics += [self._topic(topic_name, "state", a) for a in aliases or []]
        for topic in topics:
            if self.debug:
                LOG.debug("CLEAR %s", topic)
            self.client.publish(topic, b"", qos=int(self.mqtt_cfg["qos"]), retain=True)

    def _on_connect(self, client, userdata, flags, reason_code, properties):
        if reason_code.is_failure:
            LOG.error("MQTT connection failed: %s", reason_code)
            return
        LOG.info("Connected to MQTT broker")
        client.subscribe(self._topic("+", "set"), qos=int(self.mqtt_cfg["qos"]))
        client.subscribe(self._topic("+", "set", "+"), qos=int(self.mqtt_cfg["qos"]))
        self._publish(self._topic("bridge", "availability"), "online", True)
        for cfg in self.active:  # a restarted broker may have lost the retained messages
            if self._health[cfg["topic_name"]]["online"] is not None:
                self._publish_availability(cfg)

    def _on_message(self, client, userdata, message):
        prefix = str(self.mqtt_cfg["base_topic"]).strip("/") + "/"
        relative = message.topic[len(prefix):] if message.topic.startswith(prefix) else ""
        parts = relative.split("/")
        if len(parts) < 2 or parts[1] != "set":
            return
        name = parts[0]
        try:
            raw = message.payload.decode("utf-8")
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            value = message.payload.decode("utf-8", errors="replace")
        if len(parts) >= 3 and parts[2]:
            value = {parts[2]: value}
        if not isinstance(value, dict):
            LOG.warning("Ignoring command for %s: expected a JSON object", name)
            return
        if self.debug:
            LOG.debug("RECEIVED %s %s", message.topic, value)
        self.commands.put((name, "", value))

    def _make_device(self, cfg: dict):
        device = tinytuya.OutletDevice(
            dev_id=cfg["id"], address=cfg["address"], local_key=cfg["local_key"],
            version=float(cfg["version"]),
        )
        device.set_socketTimeout(float(cfg.get("timeout", 5)))
        return device

    def _resolve_dp(self, cfg: dict, key: str) -> tuple[str, dict | None]:
        spec = cfg.get("datapoints", {}).get(key)
        if spec:
            return str(spec["id"]), spec
        # Permit raw DP IDs in commands, e.g. {"1": true}.
        if key.isdigit():
            return key, None
        raise KeyError(f"Unknown datapoint alias '{key}'")

    def _handle_commands(self):
        while True:
            try:
                name, _, values = self.commands.get_nowait()
            except queue.Empty:
                return
            cfg = next((d for d in self.devices if d["topic_name"] == name), None)
            if cfg is None:
                LOG.warning("Command received for unknown device %s", name)
                continue
            device = self._tuya.get(name)
            if device is None:
                LOG.warning("Device %s has not initialized", name)
                continue
            for key, value in values.items():
                try:
                    dp, spec = self._resolve_dp(cfg, str(key))
                    if spec and spec.get("readonly"):
                        LOG.warning("%s.%s is read-only; command ignored", name, key)
                        continue
                    result = device.set_value(int(dp), encode_command(value, spec))
                    LOG.info("Command %s.%s -> DP %s: %s", name, key, dp, result)
                except Exception:
                    LOG.exception("Failed command for %s.%s", name, key)

    def _hint_definitions(self, cfg: dict, status: dict) -> None:
        """Once per device: say which definition files could describe a device with no datapoints."""
        name = cfg["topic_name"]
        if cfg.get("datapoints") or name in self._hinted:
            return
        self._hinted.add(name)
        dps = status.get("dps") if isinstance(status.get("dps"), dict) else {}
        candidates = definitions.suggest(dps.keys())
        if candidates:
            LOG.info("%s has no datapoints configured. Possible definitions (add `definition: <file>` "
                     "to this device in config.yml to use one): %s", name,
                     "; ".join(f"{c['file']} ({c['matched']}/{c['total']} datapoints)" for c in candidates))
        else:
            LOG.info("%s has no datapoints configured and no definition matched. Download "
                     "definitions in the setup UI, or add `datapoints:` to config.yml.", name)

    def _publish_state(self, cfg: dict, status: dict):
        dps = status.get("dps", {}) if isinstance(status, dict) else {}
        if not isinstance(dps, dict):
            dps = {}
        values: dict[str, Any] = {}
        units: dict[str, str] = {}
        for alias, spec in cfg.get("datapoints", {}).items():
            if spec.get("unit"):
                units[alias] = str(spec["unit"])
            dp = str(spec["id"])
            if dp in dps:
                try:
                    values[alias] = coerce(dps[dp], spec.get("type", "raw"),
                                           float(spec.get("scale", 1)), spec.get("values"))
                except (TypeError, ValueError, ZeroDivisionError):
                    values[alias] = dps[dp]
        now = datetime.now(timezone.utc).isoformat()
        base = self._topic(cfg["topic_name"])
        if self.debug:
            previous = self._last_values.get(cfg["topic_name"])
            if previous is None:
                LOG.debug("%s first state: %s", cfg["topic_name"], values)
            else:
                changes = {k: f"{previous.get(k)} -> {v}" for k, v in values.items()
                           if previous.get(k) != v}
                LOG.debug("%s changed: %s", cfg["topic_name"], changes or "nothing")
            self._last_values[cfg["topic_name"]] = dict(values)
        # Converted data only: aliases, scaled values and units. Raw DPs are
        # published once, separately, on <device>/raw so nothing is duplicated.
        self._publish(f"{base}/state", {
            "device": cfg["name"],
            "values": values,
            "units": units,
            "updated_at": now,
        })
        self._publish(f"{base}/raw", {
            "device": cfg["name"],
            "dps": dps,
            "updated_at": now,
        })
        runtime.update(cfg["topic_name"], dps=dps, values=values, units=units, updated_at=now)
        if self.mqtt_cfg.get("publish_individual_topics", False):
            for alias, value in values.items():
                self._publish(f"{base}/state/{alias}", value)

    def run(self):
        host = self.mqtt_cfg["host"]
        port = int(self.mqtt_cfg["port"])
        self.client.connect(host, port, int(self.mqtt_cfg["keepalive"]))
        self.client.loop_start()
        runtime.set_bridge(self)
        for message in local_key_warnings(self.active):
            LOG.warning(message)
        LOG.info("tuya-mqtt started with %d Wi-Fi device(s) (%d disabled)", len(self.active),
                 len(self.devices) - len(self.active))
        for cfg in self.devices:
            if not cfg.get("enabled", True):
                self._health[cfg["topic_name"]]["online"] = False
                self._publish_availability(cfg)
                self._publish_diagnostics(cfg)
        for cfg in self.active:
            if cfg.get("definition_file"):
                LOG.info("%s: using definition %s (%d datapoints)", cfg["topic_name"],
                         cfg["definition_file"], len(cfg["datapoints"]))
        for cfg in self.active:
            name = cfg["topic_name"]
            try:
                self._tuya[name] = self._make_device(cfg)
            except Exception:
                LOG.exception("Could not initialize Tuya client for %s", name)
        try:
            while not self.stop_event.is_set():
                self._handle_commands()
                now = time.monotonic()
                for cfg in self.active:
                    name = cfg["topic_name"]
                    interval = max(2.0, float(cfg["poll_interval"]))
                    if now - self._last_poll.get(name, 0) < interval:
                        continue
                    self._last_poll[name] = now
                    device = self._tuya.get(name)
                    if device is None:
                        self._record_failure(cfg, "Tuya client could not be initialised")
                        continue
                    try:
                        if cfg.get("force_dps"):
                            # Some energy plugs only report these datapoints when asked.
                            try:
                                device.updatedps([int(i) for i in cfg["force_dps"]])
                            except Exception as exc:
                                LOG.debug("%s: updatedps failed: %s", name, exc)
                        status = device.status()
                        if not isinstance(status, dict) or status.get("Error"):
                            raise RuntimeError(str(status))
                        self._hint_definitions(cfg, status)
                        self._publish_state(cfg, status)
                        self._record_success(cfg)
                    except Exception as exc:
                        LOG.warning("Polling %s failed: %s", name, exc)
                        self._record_failure(cfg, exc)
                self.stop_event.wait(0.25)
        finally:
            pending = [self._publish(self._topic("bridge", "availability"), "offline", True)]
            for cfg in self.active:  # a stop or config reload must not leave devices looking online
                h = self._health[cfg["topic_name"]]
                h["online"] = False
                pending.append(self._publish_availability(cfg))
                pending.append(self._publish_diagnostics(cfg))
                runtime.update(cfg["topic_name"], online=False)
            for info in pending:
                try:
                    info.wait_for_publish(1.0)
                except Exception:
                    pass
            runtime.set_bridge(None)
            self.client.loop_stop()
            self.client.disconnect()

    def stop(self, *_):
        self.stop_event.set()


def main():
    import argparse
    parser = argparse.ArgumentParser(description="Tuya Wi-Fi to generic MQTT bridge")
    parser.add_argument("-c", "--config", default="/app/config/config.yml")
    parser.add_argument("--check-config", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.check_config:
        cfg = load_config(args.config)
        print(f"Configuration OK: {len(cfg['devices'])} device(s)")
        return
    bridge = TuyaMqttBridge(args.config)
    signal.signal(signal.SIGTERM, bridge.stop)
    signal.signal(signal.SIGINT, bridge.stop)
    bridge.run()


if __name__ == "__main__":
    main()
