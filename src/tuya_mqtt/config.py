from __future__ import annotations

from pathlib import Path
from typing import Any
import argparse
import copy
import ipaddress
import logging
import os
import re
import sys
import yaml

from . import definitions

LOG = logging.getLogger("tuya_mqtt")


class ConfigError(ValueError):
    pass


def slug(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_").lower()
    if not value:
        raise ConfigError("Device name must contain letters or numbers")
    return value


# Connection details stay in config.yml. Everything else about a device (datapoints,
# definition, enabled, poll_interval, ...) lives in its own file in the devices folder.
CORE_KEYS = ("name", "id", "address", "local_key", "version", "product_id")


def devices_dir(config_path: str | Path) -> Path:
    """Folder with the per-device files: TUYA_DEVICES_DIR, else `devices/` beside config.yml."""
    override = os.getenv("TUYA_DEVICES_DIR")
    return Path(override) if override else Path(config_path).parent / "devices"


def _device_file_paths(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    return sorted(set(folder.glob("*.yml")) | set(folder.glob("*.yaml")))


def load_device_files(folder: Path) -> dict[str, tuple[Path, dict]]:
    """Per-device files by device id. A file is matched on its `id:`, not its file name."""
    found: dict[str, tuple[Path, dict]] = {}
    for path in _device_file_paths(folder):
        try:
            content = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except OSError as exc:
            raise ConfigError(f"Cannot read device file {path}: {exc}") from exc
        except yaml.YAMLError as exc:
            raise ConfigError(f"Invalid YAML in device file {path}: {exc}") from exc
        if not isinstance(content, dict) or content.get("id") in (None, ""):
            LOG.warning("Ignoring %s: a device file needs an `id:` that matches a device in config.yml", path.name)
            continue
        key = str(content["id"])
        if key in found:
            LOG.warning("%s and %s both describe device %s; using %s", found[key][0].name, path.name, key, found[key][0].name)
            continue
        found[key] = (path, content)
    return found


def merge_device_files(data: Any, config_path: str | Path) -> Any:
    """Add each device's own file settings to its entry (the file wins, except for the core keys)."""
    if not isinstance(data, dict) or not isinstance(data.get("devices"), list):
        return data
    files = load_device_files(devices_dir(config_path))
    for item in data["devices"]:
        if isinstance(item, dict) and str(item.get("id", "")) in files:
            for key, value in files[str(item["id"])][1].items():
                if key not in CORE_KEYS:
                    item[key] = value
    return data


def read_combined(path: str | Path, missing_ok: bool = False) -> dict[str, Any]:
    """config.yml with every device's own file merged in, as one mapping."""
    path = Path(path)
    if missing_ok and not path.exists():
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML: {exc}") from exc
    return merge_device_files(data, path)


def load_config(path: str | Path) -> dict[str, Any]:
    return parse_config(read_combined(path))


def config_signature(path: str | Path):
    """Changes whenever config.yml or any device file changes (None while config.yml is missing)."""
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    parts = [("config", stat.st_mtime_ns, stat.st_size)]
    for item in _device_file_paths(devices_dir(path)):
        try:
            st = item.stat()
        except OSError:
            continue
        parts.append((item.name, st.st_mtime_ns, st.st_size))
    return tuple(parts)


def split_config(data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, dict]]:
    """Split a combined configuration into config.yml content and per-device settings by id."""
    main: dict[str, Any] = {}
    extras: dict[str, dict] = {}
    for key, value in data.items():
        if key != "devices":
            main[key] = value
            continue
        devices = []
        for item in value or []:
            if not isinstance(item, dict):
                devices.append(item)
                continue
            core = {k: item[k] for k in CORE_KEYS if item.get(k) not in (None, "")}
            devices.append(core)
            rest = {k: v for k, v in item.items() if k not in CORE_KEYS}
            if rest and "id" in core:
                extras[str(core["id"])] = rest
        main["devices"] = devices
    return main, extras


def _atomic_write(path: Path, text: str, mode: int, backup: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if backup and path.exists():
        saved = path.with_name(path.name + ".bak")
        saved.write_bytes(path.read_bytes())
        os.chmod(saved, mode)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.chmod(temp, mode)
    temp.replace(path)


def device_file_path(config_path: str | Path, item: dict, existing: dict | None = None) -> Path:
    """The file holding a device's settings: its current one, or the name a new one would get."""
    folder = devices_dir(config_path)
    existing = load_device_files(folder) if existing is None else existing
    key = str(item.get("id", ""))
    if key in existing:
        return existing[key][0]
    base = slug(str(item.get("name") or "device"))
    target = folder / f"{base}.yml"
    # Never overwrite a file that belongs to another device.
    return target if not target.exists() else folder / f"{base}-{re.sub(r'[^A-Za-z0-9]', '', key)[:8] or 'device'}.yml"


def retire_device_file(config_path: str | Path, device_id: str) -> Path | None:
    """Rename a device's file to <name>.bak so it stops applying but is not lost."""
    found = load_device_files(devices_dir(config_path)).get(str(device_id))
    if not found:
        return None
    target = found[0].with_name(found[0].name + ".bak")
    found[0].replace(target)
    return target


def write_config(path: str | Path, data: dict[str, Any]) -> None:
    """Write a combined configuration as config.yml plus one settings file per device.

    The previous config.yml and any replaced device file are kept as .bak copies.
    """
    path = Path(path)
    main, extras = split_config(data)
    folder = devices_dir(path)
    existing = load_device_files(folder)
    for item in main.get("devices", []):
        if not isinstance(item, dict) or "id" not in item:
            continue
        key = str(item["id"])
        if key in extras:
            target = device_file_path(path, item, existing)
            body = (f"# Settings for {item.get('name')}. Connection details are in config.yml.\n"
                    + yaml.safe_dump({"id": key, **extras[key]}, sort_keys=False, allow_unicode=True))
            _atomic_write(target, body, 0o644)
        elif key in existing:
            existing[key][0].replace(existing[key][0].with_name(existing[key][0].name + ".bak"))
    _atomic_write(path, yaml.safe_dump(main, sort_keys=False, allow_unicode=True), 0o600)


def parse_config(data: Any) -> dict[str, Any]:
    """Validate and complete a configuration mapping (also used to check edits before saving)."""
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
    # A device is only marked offline after this many failed polls in a row.
    mqtt_cfg.setdefault("offline_after_failures", 3)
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
        key = device["local_key"]
        if isinstance(key, int) and not isinstance(key, bool):
            # An unquoted all-digit key is read as a number. A plain whole number converts back exactly, so it
            # keeps working, but a warning at start-up asks for quotes (leading zeros or underscores would be lost).
            device["local_key"], device["local_key_unquoted"] = str(key), True
        elif not isinstance(key, str):
            raise ConfigError(
                f"local_key for {device['name']} must be text. Put it in quotes (local_key: \"...\") so that yes/no/true/null, "
                f"decimals, and characters such as . # : are kept exactly as written.")
        device["topic_name"] = slug(str(device["name"]))
        if device["topic_name"] in seen:
            raise ConfigError(f"Duplicate device topic name: {device['topic_name']}")
        seen.add(device["topic_name"])
        device.setdefault("version", 3.3)
        device.setdefault("poll_interval", mqtt_cfg["poll_interval"])
        device.setdefault("timeout", 5)
        device["enabled"] = str(device.get("enabled", True)).strip().lower() not in {"false", "0", "no", "off"}
        device.setdefault("offline_after_failures", mqtt_cfg["offline_after_failures"])
        try:
            device["offline_after_failures"] = max(1, int(device["offline_after_failures"]))
        except (TypeError, ValueError):
            raise ConfigError(f"offline_after_failures for {device['name']} must be a whole number")
        device.setdefault("datapoints", {})
        if not isinstance(device["datapoints"], dict):
            raise ConfigError(f"datapoints for {device['name']} must be a mapping")
        # Datapoints come from a tuya-local definition when the device has none of its own
        # (matched on product_id / product_key), or when `definition:` names a file explicitly.
        # Datapoints written in config.yml are merged on top, per alias, and always win.
        explicit = device.get("definition")
        if explicit is not None or not device["datapoints"]:
            found = definitions.resolve(device)
            if found:
                device["datapoints"] = {**found["datapoints"], **device["datapoints"]}
                device["definition_file"] = found["file"]
            elif explicit and str(explicit).strip().lower() not in definitions.DISABLE_WORDS:
                LOG.warning("%s: definition '%s' was not found in %s (download definitions first)",
                            device["name"], explicit, definitions.definitions_dir())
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
    for device in devices:
        device["force_dps"] = sorted({str(spec["id"]) for spec in device["datapoints"].values()
                                      if spec.get("force")}, key=lambda i: (len(i), i))
    # Debug logging of every MQTT publish/command. `debug: true` in YAML or TUYA_DEBUG=true.
    debug = data.get("debug", False)
    if os.getenv("TUYA_DEBUG") is not None:
        debug = os.environ["TUYA_DEBUG"]
    data["debug"] = str(debug).strip().lower() in {"1", "true", "yes", "on"}
    data["mqtt"] = mqtt_cfg
    data["devices"] = devices
    return data


LOCAL_KEY_LENGTH = 16
PROTOCOL_VERSIONS = ("3.1", "3.2", "3.3", "3.4", "3.5")
_DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{4,64}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")


def local_key_warnings(devices: list[dict]) -> list[str]:
    """Messages about keys that look damaged: written without quotes, or not the usual length."""
    messages = []
    for d in devices:
        if d.get("local_key_unquoted"):
            messages.append(f"local_key for {d['name']} was written without quotes and read as a number. Put it in quotes "
                            f"in the YAML so no digits are lost (for example leading zeros).")
        if len(d["local_key"]) != LOCAL_KEY_LENGTH:
            messages.append(f"local_key for {d['name']} has {len(d['local_key'])} characters; Tuya local keys normally have "
                            f"{LOCAL_KEY_LENGTH}. If it contains a space, # or :, check that it is in quotes and was not cut short.")
    return messages


def clean_local_key(raw: Any) -> tuple[str, list[str]]:
    """Check a typed or pasted local key. Any printable character is accepted, including . # : $ and so on.

    Only whitespace around the key is removed (paste artefacts). Invisible or non-keyboard characters are
    refused, because they guarantee a failed connection and are almost always a copy-and-paste accident.
    """
    if not isinstance(raw, str):
        raise ConfigError("The local key must be text")
    key = raw.strip()
    if not key:
        raise ConfigError("Enter the local key")
    for position, char in enumerate(key, 1):
        code = ord(char)
        if code < 0x20 or code > 0x7E:
            what = "a line break or control character" if code < 0x20 or code == 0x7F else f"the character U+{code:04X}"
            raise ConfigError(f"The local key contains {what} at position {position}. Tuya local keys use plain keyboard "
                              f"characters; this is usually a copy-and-paste accident, so copy the key again")
    warnings = []
    if len(key) != LOCAL_KEY_LENGTH:
        warnings.append(f"This local key has {len(key)} characters; Tuya local keys normally have {LOCAL_KEY_LENGTH}. "
                        f"Check that nothing was cut off.")
    return key, warnings


def validate_manual_device(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Validate the fields of the add-a-device form. Returns the connection details and any warnings."""
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ConfigError("Enter a name for the device")
    slug(name)  # raises when the name has no letters or numbers
    device_id = str(raw.get("id") or "").strip()
    if not _DEVICE_ID_RE.match(device_id):
        raise ConfigError("The device ID must be 4 to 64 characters: letters, numbers and . _ : - only, with no spaces")
    address = str(raw.get("address") or "").strip()
    try:
        address = str(ipaddress.ip_address(address))
    except ValueError:
        # A host name never ends in an all-digit label, so this also catches mistyped addresses like 999.1.1.1.
        if not _HOST_RE.match(address) or address.rsplit(".", 1)[-1].isdigit():
            raise ConfigError("Enter the device's IP address (for example 192.168.1.50) or a host name") from None
    key, warnings = clean_local_key(raw.get("local_key"))
    version = str(raw.get("version") or "3.3").strip()
    if version not in PROTOCOL_VERSIONS:
        raise ConfigError(f"The protocol version must be one of {', '.join(PROTOCOL_VERSIONS)}")
    product_id = str(raw.get("product_id") or "").strip()
    if product_id and (len(product_id) > 64 or any(c.isspace() for c in product_id)):
        raise ConfigError("The product ID cannot contain spaces and must be at most 64 characters")
    clean: dict[str, Any] = {"name": name, "id": device_id, "address": address, "local_key": key,
                             "version": float(version)}
    if product_id:
        clean["product_id"] = product_id
    return clean, warnings


ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]+$")
DP_TYPES = ("bool", "int", "float", "str", "raw")


def datapoints_to_rows(datapoints: dict[str, dict]) -> list[dict]:
    """Datapoints as flat editor rows. Settings the editor cannot show are kept in `extra`."""
    rows = []
    for alias, spec in datapoints.items():
        divisor = spec.get("divisor", spec.get("scale", 1))
        rows.append({
            "alias": alias, "id": str(spec["id"]), "type": spec.get("type", "raw"),
            "divisor": "" if divisor in (None, 1, 1.0) else divisor,
            "unit": spec.get("unit", ""), "readonly": bool(spec.get("readonly")),
            "extra": {k: spec[k] for k in ("values", "commands", "force") if k in spec},
        })
    return rows


def rows_to_datapoints(rows: list[dict]) -> dict[str, dict]:
    """Validate editor rows and turn them into the `datapoints:` mapping."""
    out: dict[str, dict] = {}
    for number, row in enumerate(rows, 1):
        if not isinstance(row, dict):
            raise ConfigError(f"Row {number} is not valid")
        alias = str(row.get("alias") or "").strip()
        dp = str(row.get("id") or "").strip()
        if not alias or not dp:
            raise ConfigError(f"Row {number}: both an alias and a datapoint id are required")
        if not ALIAS_RE.match(alias):
            raise ConfigError(f"Row {number}: alias '{alias}' may only contain letters, numbers, _ and -")
        if alias in out:
            raise ConfigError(f"The alias '{alias}' is used more than once")
        if not dp.isdigit():
            raise ConfigError(f"Row {number} ({alias}): the datapoint id must be a number")
        kind = str(row.get("type") or "raw")
        if kind not in DP_TYPES:
            raise ConfigError(f"Row {number} ({alias}): type must be one of {', '.join(DP_TYPES)}")
        spec: dict[str, Any] = {"id": dp, "type": kind}
        divisor = row.get("divisor")
        if divisor not in (None, ""):
            try:
                number_value = float(divisor)
            except (TypeError, ValueError):
                raise ConfigError(f"Row {number} ({alias}): divisor must be a number") from None
            if number_value == 0:
                raise ConfigError(f"Row {number} ({alias}): divisor cannot be zero")
            if number_value != 1:
                spec["divisor"] = int(number_value) if number_value == int(number_value) else number_value
        unit = str(row.get("unit") or "").strip()
        if unit:
            spec["unit"] = unit
        if row.get("readonly"):
            spec["readonly"] = True
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        for key in ("values", "commands"):
            if isinstance(extra.get(key), dict) and extra[key]:
                spec[key] = extra[key]
        if extra.get("force"):
            spec["force"] = True
        out[alias] = spec
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tuya-mqtt configuration tools")
    sub = parser.add_subparsers(dest="command", required=True)
    split = sub.add_parser("split", help="move each device's datapoints and options out of config.yml into devices/<name>.yml")
    split.add_argument("-c", "--config", default=os.getenv("TUYA_CONFIG", "/app/config/config.yml"))
    args = parser.parse_args(argv)
    try:
        data = read_combined(args.config)
        parse_config(copy.deepcopy(data))
        write_config(args.config, data)
    except (ConfigError, OSError) as exc:
        print(f"Nothing was changed: {exc}", file=sys.stderr)
        return 1
    main_part, extras = split_config(data)
    print(f"{args.config} now holds only connection details for {len(main_part.get('devices', []))} device(s); "
          f"{len(extras)} device settings file(s) are in {devices_dir(args.config)}. "
          f"The previous config.yml was kept as config.yml.bak.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
