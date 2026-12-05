from __future__ import annotations

from pathlib import Path
from typing import Any
import re
import os
import yaml


class ConfigError(ValueError):
    pass


def slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_").lower()
    if not value:
        raise ConfigError("Device name must contain letters or numbers")
    return value


def load_config(path: str | Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML: {exc}") from exc

    if not isinstance(data, dict):
        raise ConfigError("Configuration root must be a YAML mapping")
    mqtt_cfg = data.get("mqtt", {})
    if not isinstance(mqtt_cfg, dict) or not mqtt_cfg.get("host"):
        raise ConfigError("mqtt.host is required")
    mqtt_cfg.setdefault("port", 1883)
    mqtt_cfg.setdefault("base_topic", "tuya")
    mqtt_cfg.setdefault("client_id", "tuya-mqtt")
    mqtt_cfg.setdefault("keepalive", 60)
    mqtt_cfg.setdefault("qos", 1)
    mqtt_cfg.setdefault("retain", True)
    # Per-alias topics (<device>/state/<alias>) repeat what is in the state JSON.
    mqtt_cfg.setdefault("publish_individual_topics", False)
    mqtt_cfg.setdefault("poll_interval", 10)
    mqtt_cfg.setdefault("connect_timeout", 10)
    # Environment variables take precedence over YAML so credentials can stay out of config.yml.
    for key, env_name, cast in (
        ("host", "MQTT_HOST", str), ("port", "MQTT_PORT", int),
        ("username", "MQTT_USERNAME", str), ("password", "MQTT_PASSWORD", str),
        ("base_topic", "MQTT_BASE_TOPIC", str), ("client_id", "MQTT_CLIENT_ID", str),
    ):
        if os.getenv(env_name) is not None:
            mqtt_cfg[key] = cast(os.environ[env_name])
    mqtt_cfg.setdefault("username", "")
    mqtt_cfg.setdefault("password", "")
    if not 0 <= int(mqtt_cfg["qos"]) <= 2:
        raise ConfigError("mqtt.qos must be 0, 1, or 2")

    devices = data.get("devices", [])
    if not isinstance(devices, list):
        raise ConfigError("devices must be a YAML list")
    seen: set[str] = set()
    for device in devices:
        if not isinstance(device, dict):
            raise ConfigError("Each device must be a YAML mapping")
        for key in ("name", "id", "address", "local_key"):
            if not device.get(key):
                raise ConfigError(f"Each device requires {key}")
        device["topic_name"] = slug(str(device["name"]))
        if device["topic_name"] in seen:
            raise ConfigError(f"Duplicate device topic name: {device['topic_name']}")
        seen.add(device["topic_name"])
        device.setdefault("version", 3.3)
        device.setdefault("poll_interval", mqtt_cfg["poll_interval"])
        device.setdefault("timeout", 5)
        device.setdefault("datapoints", {})
        if not isinstance(device["datapoints"], dict):
            raise ConfigError(f"datapoints for {device['name']} must be a mapping")
        for alias, spec in device["datapoints"].items():
            if not isinstance(spec, dict) or "id" not in spec:
                raise ConfigError(f"datapoints.{alias} for {device['name']} requires an id")
            spec.setdefault("type", "raw")
            # `divisor` is a clearer alias for scale; both mean raw / divisor.
            if "scale" not in spec and "divisor" in spec:
                spec["scale"] = spec["divisor"]
            spec.setdefault("scale", 1)
            try:
                if float(spec["scale"]) == 0:
                    raise ValueError
            except (TypeError, ValueError):
                raise ConfigError(f"datapoints.{alias}.scale/divisor for {device['name']} must be a non-zero number")
    # Debug logging of every MQTT publish/command. `debug: true` in YAML or TUYA_DEBUG=true.
    debug = data.get("debug", False)
    if os.getenv("TUYA_DEBUG") is not None:
        debug = os.environ["TUYA_DEBUG"]
    data["debug"] = str(debug).strip().lower() in {"1", "true", "yes", "on"}
    data["mqtt"] = mqtt_cfg
    data["devices"] = devices
    return data
