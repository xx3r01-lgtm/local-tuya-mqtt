from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import shutil
import threading
import time
from html import escape as _h
from urllib.parse import parse_qs
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel
import qrcode
from . import definitions, lan_discovery, runtime
from .config import (ConfigError, datapoints_to_rows, device_file_path, devices_dir, parse_config,
                     read_combined, retire_device_file, rows_to_datapoints, slug, validate_manual_device, write_config)
from tuya_sharing import LoginControl, Manager, SharingDeviceListener, SharingTokenListener

LOG = logging.getLogger("tuya_mqtt.setup")
CONFIG_PATH = Path(os.getenv("TUYA_CONFIG", "/app/config/config.yml"))
TUYA_CLIENT_ID = "HA_3y9q4ak7g4ephrvke"
TUYA_SCHEMA = "haauthorize"

app = FastAPI(title="tuya-mqtt setup", docs_url=None, redoc_url=None)


SESSION_COOKIE = "tuya_setup_session"
SESSION_TTL = 12 * 3600
_SESSION_SECRET = os.urandom(32)  # sessions end when the container restarts
_FAILED: dict[str, list[float]] = {}
MAX_FAILURES, FAILURE_WINDOW = 5, 300


def _auth_enabled() -> bool:
    return bool(os.getenv("SETUP_USERNAME") or os.getenv("SETUP_PASSWORD"))


def _make_token(expires: int | None = None) -> str:
    exp = str(int(expires if expires is not None else time.time() + SESSION_TTL))
    return f"{exp}.{hmac.new(_SESSION_SECRET, exp.encode(), hashlib.sha256).hexdigest()}"


def _token_valid(token: str | None) -> bool:
    try:
        exp, sig = (token or "").split(".", 1)
        good = hmac.new(_SESSION_SECRET, exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and int(exp) > time.time()
    except (ValueError, TypeError):
        return False


def _credentials_ok(username: str, password: str) -> bool:
    user_ok = secrets.compare_digest(username.encode(), os.getenv("SETUP_USERNAME", "").encode())
    pass_ok = secrets.compare_digest(password.encode(), os.getenv("SETUP_PASSWORD", "").encode())
    return user_ok and pass_ok


def _throttled(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _FAILED.get(ip, []) if now - t < FAILURE_WINDOW]
    _FAILED[ip] = recent
    return len(recent) >= MAX_FAILURES


@app.middleware("http")
async def require_login(request, call_next):
    if not _auth_enabled() or request.url.path in ("/login", "/logout"):
        return await call_next(request)
    if _token_valid(request.cookies.get(SESSION_COOKIE)):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": "Not logged in. Reload the page to sign in."}, status_code=401)
    return RedirectResponse("/login", status_code=303)


_lock = threading.RLock()
_state: dict[str, Any] = {"login": None, "devices": [], "scan": []}
AUTH_PATH = Path(os.getenv("TUYA_AUTH_FILE", "/data/tuya_auth.json"))


def _save_auth(auth: dict | None) -> None:
    """Persist the Tuya login (tokens) so the QR scan is only needed once."""
    try:
        if auth is None:
            AUTH_PATH.unlink(missing_ok=True)
            return
        AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp = AUTH_PATH.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(auth, handle)
        temp.replace(AUTH_PATH)
    except OSError as exc:
        LOG.warning("Could not store Tuya login in %s (you will need to scan the QR code again after a restart): %s", AUTH_PATH, exc)


def _load_auth() -> dict | None:
    try:
        data = json.loads(AUTH_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    needed = ("user_code", "terminal_id", "endpoint", "token_info")
    return data if isinstance(data, dict) and all(k in data for k in needed) else None


_state["auth"] = _load_auth()
if _state["auth"]:
    LOG.info("Loaded saved Tuya login from %s", AUTH_PATH)


def _annotate(devices: list[dict]) -> None:
    """Mark which account devices are already in config.yml (and under what name)."""
    try:
        configured = {str(i.get("id")): i for i in _read_existing().get("devices", []) if isinstance(i, dict)}
    except Exception:
        configured = {}
    for d in devices:
        entry = configured.get(str(d["id"]))
        d["configured"] = entry is not None
        d["config_name"] = (entry or {}).get("name") or d["name"]
        ids = [x for x in (d.get("product_id"), d.get("product_key")) if x]
        matched = definitions.find_files(ids) if ids else []
        d["definition"] = (entry or {}).get("definition") or (matched[0] if matched else "")


def _read_existing() -> dict:
    """config.yml with each device's own settings file merged in."""
    return read_combined(CONFIG_PATH, missing_ok=True)


class StartLogin(BaseModel):
    user_code: str
    app: str = "smartlife"  # smartlife or tuya


class ManualDevice(BaseModel):
    name: str = ""
    id: str = ""
    address: str = ""
    local_key: str = ""
    version: str = ""
    product_id: str = ""
    definition_url: str = ""


class SaveDevices(BaseModel):
    device_ids: list[str] = []
    versions: dict[str, float] = {}
    ips: dict[str, str] = {}
    definition_urls: dict[str, str] = {}
    manual: ManualDevice | None = None      # a device typed in by hand, saved together with the ticked ones
    replace_manual: bool = False            # confirmed: update the connection details of an existing device


class DeviceListener(SharingDeviceListener):
    def update_device(self, device, updated_status_properties=None):
        pass
    def add_device(self, device):
        pass
    def remove_device(self, device_id):
        pass


class TokenListener(SharingTokenListener):
    def update_token(self, token_info):
        LOG.info("Tuya sharing token refreshed")
        if isinstance(token_info, dict):
            with _lock:
                auth = _state.get("auth")
                if auth:
                    auth["token_info"] = dict(token_info)
                    _save_auth(auth)


def _qr_data(value: str) -> str:
    image = qrcode.make(value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


@app.get("/", response_class=HTMLResponse)
def index():
    logout = '<a class="logout" href="/logout">Log out</a>' if _auth_enabled() else ""
    return HTML.replace("<!--LOGOUT-->", logout)


def _login_page(error: str = "") -> str:
    return LOGIN_HTML.replace("<!--ERROR-->", f'<div class="err">{_h(error)}</div>' if error else "")


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if not _auth_enabled() or _token_valid(request.cookies.get(SESSION_COOKIE)):
        return RedirectResponse("/", status_code=303)
    return _login_page()


@app.post("/login")
async def login_submit(request: Request):
    if not _auth_enabled():
        return RedirectResponse("/", status_code=303)
    ip = request.client.host if request.client else "unknown"
    if _throttled(ip):
        return HTMLResponse(_login_page("Too many failed attempts. Try again in a few minutes."), status_code=429)
    form = parse_qs((await request.body()).decode("utf-8", errors="replace"))
    username = (form.get("username") or [""])[0]
    password = (form.get("password") or [""])[0]
    if not _credentials_ok(username, password):
        _FAILED.setdefault(ip, []).append(time.time())
        LOG.warning("Failed setup UI login from %s", ip)
        return HTMLResponse(_login_page("Incorrect username or password."), status_code=401)
    _FAILED.pop(ip, None)
    response = RedirectResponse("/", status_code=303)
    secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
    response.set_cookie(SESSION_COOKIE, _make_token(), max_age=SESSION_TTL, httponly=True,
                        samesite="strict", secure=secure)
    return response


@app.get("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@app.get("/api/status")
def status():
    with _lock:
        return {"authenticated": bool(_state.get("auth")), "devices": _state.get("devices", []),
                "config_path": str(CONFIG_PATH), "saved": CONFIG_PATH.exists()}


@app.post("/api/login/qr")
def login_qr(payload: StartLogin):
    """Create the same Tuya app QR-sharing login used by tuya-local."""
    user_code = payload.user_code.strip()
    if not user_code:
        raise HTTPException(400, "Tuya/Smart Life User Code is required")
    control = LoginControl()
    try:
        response = control.qr_code(TUYA_CLIENT_ID, TUYA_SCHEMA, user_code)
    except Exception as exc:
        LOG.exception("Tuya QR request failed")
        raise HTTPException(502, f"Could not request QR code: {exc}") from exc
    if not response or not response.get("success"):
        raise HTTPException(502, response.get("msg", "Tuya rejected QR login request") if response else "No response from Tuya")
    token = response.get("result", {}).get("qrcode")
    if not token:
        raise HTTPException(502, "Tuya did not return a QR token")
    qr_uri = f"{'smartlife' if payload.app == 'smartlife' else 'tuyaSmart'}--qrLogin?token={token}"
    with _lock:
        _state["login"] = {"control": control, "user_code": user_code, "token": token,
                            "qr_uri": qr_uri, "started": True}
        _state["auth"] = None
        _state["devices"] = []
    return {"qr": _qr_data(qr_uri), "instructions": "In the app, open Me/Profile → Scan (or + → Scan), scan this code and approve the login. Then press Check login."}


@app.post("/api/login/check")
def check_login():
    with _lock:
        login = _state.get("login")
    if not login:
        raise HTTPException(400, "Start QR login first")
    try:
        success, info = login["control"].login_result(login["token"], TUYA_CLIENT_ID, login["user_code"])
    except Exception as exc:
        LOG.exception("Tuya QR login check failed")
        raise HTTPException(502, f"Login check failed: {exc}") from exc
    if not success:
        return {"authenticated": False, "message": info.get("msg", "Not approved yet; scan and approve in the app.") if isinstance(info, dict) else "Not approved yet"}
    auth = {
        "user_code": login["user_code"], "terminal_id": info["terminal_id"],
        "endpoint": info["endpoint"],
        "token_info": {k: info[k] for k in ("t", "uid", "expire_time", "access_token", "refresh_token") if k in info},
    }
    with _lock:
        _state["auth"] = auth
        _save_auth(auth)
    return {"authenticated": True, "message": "Tuya account connected. Retrieve devices next."}


@app.get("/api/definitions/status")
def definitions_status():
    return definitions.status()


@app.post("/api/login/forget")
def forget_login():
    with _lock:
        _state["auth"] = None
        _state["login"] = None
        _state["devices"] = []
        _save_auth(None)
    return {"authenticated": False}


@app.post("/api/devices/refresh")
def refresh_devices():
    with _lock:
        auth = _state.get("auth")
    if not auth:
        raise HTTPException(401, "Complete QR login first")
    try:
        manager = Manager(TUYA_CLIENT_ID, auth["user_code"], auth["terminal_id"], auth["endpoint"], auth["token_info"], TokenListener())
        manager.add_device_listener(DeviceListener())
        manager.update_device_cache()
        devices = []
        for d in manager.device_map.values():
            devices.append({
                "id": d.id, "name": d.name, "local_key": getattr(d, "local_key", ""),
                "product_id": getattr(d, "product_id", ""), "product_name": getattr(d, "product_name", ""),
                "category": getattr(d, "category", ""), "ip": getattr(d, "ip", "") or "",
                "version": None, "online": bool(getattr(d, "online", False)),
                "support_local": bool(getattr(d, "support_local", False)),
                "node_id": getattr(d, "node_id", "") or "",
            })
        _annotate(devices)
        with _lock:
            _state["devices"] = devices
        return {"devices": devices, "count": len(devices)}
    except Exception as exc:
        LOG.exception("Could not retrieve Tuya devices")
        raise HTTPException(502, f"Could not retrieve devices: {exc}") from exc


_scan_lock = threading.Lock()


def _run_scan(seconds: float) -> list[dict]:
    """One LAN scan at a time: it binds the Tuya discovery ports."""
    if not _scan_lock.acquire(blocking=False):
        raise HTTPException(409, "A scan is already running; wait for it to finish")
    try:
        return lan_discovery.scan(max(2.0, min(float(seconds), 30.0)))
    except lan_discovery.LanDiscoveryError as exc:
        raise HTTPException(502, str(exc)) from exc
    except Exception as exc:
        LOG.exception("LAN discovery failed")
        raise HTTPException(502, f"LAN discovery failed: {exc}") from exc
    finally:
        _scan_lock.release()


def _apply_scan(found: list[dict]) -> None:
    """Fill in the IP address and protocol version of the devices from the Tuya account."""
    with _lock:
        _state["scan"] = found
        by_id = {x["id"]: x for x in found}
        devices = _state.get("devices", [])
        for d in devices:
            match = by_id.get(str(d["id"]))
            if match:
                d["ip"] = match.get("ip") or d.get("ip") or ""
                d["version"] = match.get("version") or d.get("version")
                if match.get("product_key") and not d.get("product_key"):
                    d["product_key"] = match["product_key"]
        _annotate(devices)


@app.post("/api/devices/scan")
def scan_lan():
    found = _run_scan(8)
    _apply_scan(found)
    return {"devices": _state.get("devices", []), "found": found}


def _manual_filled(manual) -> bool:
    """An open but untouched manual form is ignored; the version box alone does not count."""
    return manual is not None and any(str(getattr(manual, f, "") or "").strip()
                                      for f in ("name", "id", "address", "local_key", "product_id", "definition_url"))


@app.post("/api/config/save")
def save_config(payload: SaveDevices):
    # Everything is checked, and only the definition files you pointed at are downloaded, before anything is written.
    manual_clean, manual_warnings = None, []
    if _manual_filled(payload.manual):
        m = payload.manual
        try:
            manual_clean, manual_warnings = validate_manual_device({
                "name": m.name, "id": m.id, "address": m.address, "local_key": m.local_key,
                "version": m.version, "product_id": m.product_id})
        except ConfigError as exc:
            raise HTTPException(400, str(exc)) from exc
    with _lock:
        names = {d["id"]: d["name"] for d in _state.get("devices", [])}
    fetched: dict[str, dict] = {}
    urls = dict(payload.definition_urls)
    if manual_clean and payload.manual.definition_url.strip():
        names[manual_clean["id"]] = manual_clean["name"]
        urls[manual_clean["id"]] = payload.manual.definition_url
    for device_id, url in urls.items():
        if not str(url).strip():
            continue
        try:
            fetched[str(device_id)] = definitions.fetch_definition(str(url))
        except definitions.DefinitionError as exc:
            raise HTTPException(400, f"Definition address for {names.get(device_id, device_id)}: {exc}") from exc
    with _config_lock:
        return _save_config_locked(payload, fetched, manual_clean, manual_warnings)


def _save_config_locked(payload: SaveDevices, fetched: dict[str, dict], manual_clean=None, manual_warnings=None):
    notes: list[str] = []
    with _lock:
        devices = list(_state.get("devices", []))
    selected = set(payload.device_ids)
    chosen = [d for d in devices if d["id"] in selected]
    if not chosen and manual_clean is None:
        raise HTTPException(400, "Select at least one device, or fill in the manual device")
    # Preserve existing datapoint mappings when the wizard is used to update IPs
    # or protocol versions for devices that are already configured.
    try:
        existing_data = _read_existing()
        existing_by_id = {str(item.get("id")): item for item in existing_data.get("devices", [])
                          if isinstance(item, dict) and item.get("id")}
    except Exception as exc:
        raise HTTPException(400, f"Could not read existing config to preserve mappings: {exc}") from exc
    existing_devices = [i for i in existing_data.get("devices", []) if isinstance(i, dict)]
    updated: dict[str, dict] = {}
    for d in chosen:
        if not d.get("local_key"):
            raise HTTPException(400, f"No local key was returned for {d['name']}; cannot add this device")
        ip = (payload.ips.get(d["id"]) or d.get("ip") or "").strip()
        if not ip:
            raise HTTPException(400, f"No LAN IP set for {d['name']}; enter it in the IP field or run LAN discovery")
        version = d.get("version") or payload.versions.get(d["id"])
        if not version:
            raise HTTPException(400, f"Protocol version is unknown for {d['name']}; enter the version shown on the device label/app or run LAN discovery again")
        previous = existing_by_id.get(str(d["id"]))
        if previous:
            # Existing device: refresh connection details, keep name, datapoints and any other settings.
            entry = dict(previous)
            entry.update({"address": ip, "local_key": d["local_key"], "version": float(version)})
            if d.get("product_id"):
                entry.setdefault("product_id", d["product_id"])
        else:
            entry = {"name": str(d["name"]).strip(), "id": d["id"], "address": ip,
                     "local_key": d["local_key"], "version": float(version)}
            if d.get("product_id"):
                entry["product_id"] = d["product_id"]  # lets the bridge find the device definition
            entry.update({"poll_interval": 10, "datapoints": {}})
        if str(d["id"]) in fetched:
            entry["definition"] = fetched[str(d["id"])]["file"]
            if previous and previous.get("datapoints"):
                notes.append(f"{entry['name']} keeps the datapoints in its own settings file, which take priority over "
                             f"{entry['definition']}; use the datapoint editor and Reset to automatic to switch.")
        updated[str(d["id"])] = entry
    manual_info = None
    if manual_clean is not None:
        mid = manual_clean["id"]
        if mid in updated:
            raise HTTPException(400, "The manual device has the same ID as a device ticked in the table; untick it or clear the manual form")
        previous = existing_by_id.get(mid)
        if previous is not None and not payload.replace_manual:
            return {"saved": False, "exists": True, "name": previous.get("name")}   # nothing is written yet
        if previous is not None:
            # Same device again (for example after re-pairing changed its key): update only the connection details.
            entry = dict(previous)
            entry.update({k: manual_clean[k] for k in ("address", "local_key", "version")})
            if manual_clean.get("product_id"):
                entry["product_id"] = manual_clean["product_id"]
        else:
            topic = slug(manual_clean["name"])
            taken = {_topic_of(i) for i in existing_devices} | {_topic_of(e) for e in updated.values()}
            if topic in taken:
                raise HTTPException(400, f"Another device already uses the MQTT topic '{topic}'; choose a different name")
            entry = {**manual_clean, "poll_interval": 10, "datapoints": {}}
        if mid in fetched:
            entry["definition"] = fetched[mid]["file"]
            if previous and previous.get("datapoints"):
                notes.append(f"{entry['name']} keeps the datapoints in its own settings file, which take priority over "
                             f"{entry['definition']}; use the datapoint editor and Reset to automatic to switch.")
        updated[mid] = entry
        manual_info = {"name": entry["name"], "topic": _topic_of(entry), "exists": previous is not None,
                       "warnings": manual_warnings or [], "definition": entry.get("definition", "")}
    # Devices already in config.yml stay (in their original order); selected ones are updated or appended.
    output = [updated.pop(str(item.get("id")), item) for item in existing_devices]
    output.extend(updated.values())
    topics: set[str] = set()
    for item in output:
        try:
            topic = slug(str(item.get("name", "")))
        except ConfigError as exc:
            raise HTTPException(400, f"Invalid device name '{item.get('name')}': {exc}") from exc
        if topic in topics:
            raise HTTPException(400, f"Two devices would share the MQTT topic '{topic}'; names must be unique (edit config.yml to rename one)")
        topics.add(topic)
    selected_ids = {str(d["id"]) for d in chosen}
    mqtt_defaults = {"host": os.getenv("MQTT_HOST", "127.0.0.1"),
                     "port": int(os.getenv("MQTT_PORT", "1883")), "username": "", "password": "",
                     "base_topic": os.getenv("MQTT_BASE_TOPIC", "tuya"), "client_id": "tuya-mqtt",
                     "qos": 1, "retain": True}
    existing_mqtt = existing_data.get("mqtt") if isinstance(existing_data.get("mqtt"), dict) else {}
    # Keep any other settings already in the file (debug, publish_individual_topics, ...).
    config = {**{k: v for k, v in existing_data.items() if k not in ("mqtt", "devices")},
              "mqtt": {**mqtt_defaults, **existing_mqtt}, "devices": output}
    _write_config(config)
    with _lock:
        for d in _state.get("devices", []):
            if str(d["id"]) in selected_ids:
                saved = next(i for i in output if str(i.get("id")) == str(d["id"]))
                d["ip"], d["version"] = saved["address"], saved["version"]
        _annotate(_state.get("devices", []))
        devices_out = list(_state.get("devices", []))
    return {"saved": True, "path": str(CONFIG_PATH), "count": len(selected_ids) + (1 if manual_info else 0),
            "total": len(output), "devices": devices_out, "notes": notes, "manual": manual_info}


# ---- Configured devices: enable/disable, remove, datapoint editor ------------------------------

_config_lock = threading.RLock()


class DeviceRef(BaseModel):
    id: str


class EnabledRequest(BaseModel):
    id: str
    enabled: bool


class RowsRequest(BaseModel):
    id: str
    rows: list[dict] = []


class UseDefinition(BaseModel):
    id: str
    file: str


class FetchRequest(BaseModel):
    url: str


class PreviewRequest(BaseModel):
    file: str


def _write_config(data: dict) -> None:
    """Validate a candidate configuration, then write config.yml and the per-device files.

    config.yml keeps only each device's connection details; datapoints and options go to
    devices/<name>.yml. The previous config.yml and any replaced device file are kept as .bak.
    """
    try:
        parse_config(copy.deepcopy(data))
    except ConfigError as exc:
        raise HTTPException(400, f"The configuration would be invalid, nothing was saved: {exc}") from exc
    try:
        write_config(CONFIG_PATH, data)
    except ConfigError as exc:
        raise HTTPException(400, f"Nothing was saved: {exc}") from exc
    except OSError as exc:
        LOG.exception("Could not write %s", CONFIG_PATH)
        raise HTTPException(500, f"Cannot write {CONFIG_PATH} or {devices_dir(CONFIG_PATH)}: {exc}. The container runs as "
                                 f"UID {os.getuid()}:{os.getgid()}; make ./config writable by that user.") from exc


def _read_for_edit() -> dict:
    try:
        data = _read_existing()
    except Exception as exc:
        raise HTTPException(400, f"Could not read config.yml: {exc}") from exc
    if not isinstance(data.get("devices"), list):
        data["devices"] = []
    return data


def _find_device(data: dict, device_id: str) -> dict:
    for item in data["devices"]:
        if isinstance(item, dict) and str(item.get("id")) == str(device_id):
            return item
    raise HTTPException(404, "That device is not in config.yml")


def _topic_of(item: dict) -> str:
    try:
        return slug(str(item.get("name", "")))
    except ConfigError:
        return ""


def _parsed_devices(data: dict) -> dict[str, dict]:
    """Devices as the bridge will see them (definitions applied, defaults filled in)."""
    try:
        parsed = parse_config(copy.deepcopy(data))
    except ConfigError:
        return {}
    return {str(d["id"]): d for d in parsed["devices"]}


def _live_payload(live: dict) -> dict:
    return {"dps": live.get("dps") or {}, "online": live.get("online"), "updated_at": live.get("updated_at"),
            "failures": live.get("failures", 0), "last_error": live.get("last_error")}


@app.get("/api/configured")
def configured_devices():
    data = _read_for_edit()
    parsed = _parsed_devices(data)
    devices = []
    for item in data["devices"]:
        if not isinstance(item, dict):
            continue
        topic = _topic_of(item)
        live = runtime.snapshot(topic) if topic else {}
        p = parsed.get(str(item.get("id")), {})
        devices.append({
            "id": str(item.get("id")), "name": item.get("name"), "topic": topic,
            "address": item.get("address"), "version": item.get("version"),
            "enabled": p.get("enabled", True), "product_id": item.get("product_id", ""),
            "definition": item.get("definition") or p.get("definition_file") or "",
            "explicit": bool(item.get("datapoints")), "datapoints": len(p.get("datapoints", {})),
            "online": live.get("online"), "last_error": live.get("last_error"),
            "failures": live.get("failures", 0), "updated_at": live.get("updated_at"),
        })
    return {"devices": devices}


@app.post("/api/configured/enabled")
def configured_enabled(payload: EnabledRequest):
    with _config_lock:
        data = _read_for_edit()
        _find_device(data, payload.id)["enabled"] = bool(payload.enabled)
        _write_config(data)
    return {"id": payload.id, "enabled": bool(payload.enabled)}


@app.post("/api/configured/remove")
def configured_remove(payload: DeviceRef):
    with _config_lock:
        data = _read_for_edit()
        item = _find_device(data, payload.id)
        topic = _topic_of(item)
        aliases = list(_parsed_devices(data).get(str(payload.id), {}).get("datapoints", {}))
        data["devices"].remove(item)
        _write_config(data)
        try:
            retire_device_file(CONFIG_PATH, payload.id)  # kept as <name>.yml.bak, no longer applied
        except (ConfigError, OSError) as exc:
            LOG.warning("Could not set aside the settings file of %s: %s", payload.id, exc)
    # The config is saved first; only then are the retained messages cleared from the broker.
    cleared = bool(topic) and runtime.clear_device_topics(topic, aliases)
    if topic:
        runtime.forget(topic)
    return {"removed": True, "topics_cleared": cleared}


@app.post("/api/device/datapoints")
def device_datapoints(payload: DeviceRef):
    data = _read_for_edit()
    item = _find_device(data, payload.id)
    parsed = _parsed_devices(data).get(str(payload.id))
    if parsed is None:
        raise HTTPException(400, "config.yml is currently not valid; fix it before editing datapoints")
    live = _live_payload(runtime.snapshot(_topic_of(item)))
    return {
        "id": str(payload.id), "name": item.get("name"), "explicit": bool(item.get("datapoints")),
        "definition": item.get("definition") or parsed.get("definition_file") or "",
        "product_id": item.get("product_id", ""), "rows": datapoints_to_rows(parsed["datapoints"]),
        "file": f"{devices_dir(CONFIG_PATH).name}/{device_file_path(CONFIG_PATH, item).name}",
        "live": live, "files": definitions.list_files(),
        "suggestions": definitions.suggest(live["dps"].keys()) if live["dps"] else [],
    }


@app.post("/api/device/datapoints/save")
def device_datapoints_save(payload: RowsRequest):
    try:
        datapoints = rows_to_datapoints(payload.rows)
    except ConfigError as exc:
        raise HTTPException(400, str(exc)) from exc
    with _config_lock:
        data = _read_for_edit()
        _find_device(data, payload.id)["datapoints"] = datapoints
        _write_config(data)
    return {"saved": True, "count": len(datapoints)}


@app.post("/api/device/datapoints/reset")
def device_datapoints_reset(payload: DeviceRef):
    with _config_lock:
        data = _read_for_edit()
        _find_device(data, payload.id)["datapoints"] = {}
        _write_config(data)
    return {"reset": True}


@app.post("/api/device/definition/use")
def device_use_definition(payload: UseDefinition):
    if payload.file not in {f["file"] for f in definitions.list_files()}:
        raise HTTPException(400, "That definition file is not stored; fetch it first")
    with _config_lock:
        data = _read_for_edit()
        item = _find_device(data, payload.id)
        item["definition"], item["datapoints"] = payload.file, {}
        _write_config(data)
    return {"definition": payload.file}


@app.post("/api/definitions/fetch")
def definitions_fetch(payload: FetchRequest):
    try:
        info = definitions.fetch_definition(payload.url)
        flat = definitions.preview(info["file"])
    except definitions.DefinitionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {**info, "rows": datapoints_to_rows(flat["datapoints"])}


@app.post("/api/definitions/preview")
def definitions_preview(payload: PreviewRequest):
    try:
        flat = definitions.preview(payload.file)
    except definitions.DefinitionError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"file": flat["file"], "name": flat["name"], "rows": datapoints_to_rows(flat["datapoints"])}


@app.get("/api/live/{device_id}")
def live_values(device_id: str):
    item = _find_device(_read_for_edit(), device_id)
    return _live_payload(runtime.snapshot(_topic_of(item)))


LOGIN_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>tuya-mqtt login</title>
<style>:root{color-scheme:dark}body{font:16px system-ui;background:#0f1419;color:#e6e9ed;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}form{background:#1a2027;border:1px solid #2d3640;border-radius:14px;padding:28px;width:300px;box-shadow:0 2px 12px #00000066}h1{margin:0 0 4px;font-size:22px}p{color:#8b98a7;margin:0 0 18px}label{display:block;font-size:14px;margin:12px 0 4px}input,button{font:inherit;padding:11px;border:1px solid #3a4652;border-radius:8px;width:100%;box-sizing:border-box;background:#0f1419;color:#e6e9ed}button{background:#3b82f6;color:white;border:0;cursor:pointer;margin-top:18px}.err{background:#3b1a1a;color:#ffb4ab;border-radius:8px;padding:10px;margin-bottom:8px;font-size:14px}</style></head><body>
<form method="post" action="/login"><h1>tuya-mqtt setup<!--LOGOUT--></h1><p>Sign in to continue</p><!--ERROR--><label for="u">Username</label><input id="u" name="username" autocomplete="username" autofocus required><label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required><button type="submit">Sign in</button></form></body></html>'''


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>tuya-mqtt setup</title>
<style>:root{color-scheme:dark}body{font:16px system-ui;background:#0f1419;color:#e6e9ed;margin:0}.wrap{max-width:900px;margin:36px auto;padding:0 18px}.card{background:#1a2027;border:1px solid #2d3640;border-radius:14px;padding:22px;margin:16px 0;box-shadow:0 2px 12px #00000066}h1{margin-bottom:4px}.muted{color:#8b98a7}.row{display:flex;gap:12px;flex-wrap:wrap}input,select,button{font:inherit;padding:11px;border:1px solid #3a4652;border-radius:8px;background:#0f1419;color:#e6e9ed}input::placeholder{color:#6b7885}input{min-width:260px}input[type=checkbox]{min-width:0;width:18px;height:18px;padding:0}.device input[type=text],.device input[type=number]{padding:6px 8px;min-width:0}.device td,.device th{padding:8px 6px}.device td:nth-child(4){word-break:break-all;font-size:13px}.logout{float:right;font-size:14px;color:#6ea8fe;text-decoration:none}button{background:#3b82f6;color:white;border:0;cursor:pointer}button:disabled{opacity:.5}table{border-collapse:collapse;width:100%;margin-top:12px}td,th{text-align:left;border-bottom:1px solid #2d3640;padding:10px 6px;font-size:14px}#qr{max-width:250px;display:block;margin:12px 0;background:#fff;padding:8px;border-radius:8px}.hidden{display:none!important}.status{padding:10px;background:#16263d;color:#cfe0ff;border-radius:8px;margin-top:12px;white-space:pre-wrap}.device{overflow:auto}button.plain{background:#2d3640}.danger{background:#c2413b}.edtable{overflow:auto}.edtable input[type=text],.edtable select{padding:6px 8px;min-width:0}.edtable td,.edtable th{padding:6px 4px}.live{font-family:ui-monospace,monospace;font-size:13px}#editor{margin-top:18px;border-top:1px solid #2d3640;padding-top:6px}.formgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px}.formgrid label{display:flex;flex-direction:column;gap:4px;font-size:14px}.formgrid input,.formgrid select{min-width:0;width:100%;box-sizing:border-box}label.check{display:flex;align-items:center;gap:6px;font-size:14px}</style></head><body><main class="wrap"><h1>tuya-mqtt setup</h1><div class="muted">Connect your Tuya / Smart Life account, discover Wi-Fi devices and write config.yml.</div>
<section class="card"><h2>1. Connect Tuya account</h2><p class="muted">Find your User Code in the app under Me/Profile → Settings → Account and Security. No Tuya IoT developer project is required.</p><div class="row"><input id="user" placeholder="Tuya / Smart Life User Code"><select id="app"><option value="smartlife">Smart Life</option><option value="tuya">Tuya Smart</option></select><button onclick="startLogin()">Generate QR code</button></div><img id="qr" class="hidden"><p id="instructions" class="muted"></p><button id="check" class="hidden" onclick="checkLogin()">Check login approval</button> <button id="forget" class="hidden" onclick="forgetLogin()">Disconnect Tuya account</button><div id="loginstatus" class="status hidden"></div></section>
<section class="card"><h2>2. Retrieve devices, scan LAN or add manually</h2><p class="muted">After approving the QR login, retrieve account devices, then scan your LAN to match device IDs to IP addresses and protocol versions. For a device that is not in your Tuya account, use Add device manually.</p><div class="row"><button onclick="refreshDevices()">Retrieve Tuya devices</button><button onclick="scanLan()">Scan local network</button><button onclick="manualOpen()">Add device manually</button></div><div id="devstatus" class="status hidden"></div>
<div id="manualform" class="hidden" style="margin-top:16px">
<p class="muted">The local key can contain any keyboard characters, including . and symbols, and is stored exactly as typed; only spaces around it are removed. This device is added when you press Save configuration in section 3, together with any devices ticked below.</p>
<div class="formgrid">
<label>Name<input id="m_name" type="text" placeholder="office_plug" autocomplete="off"></label>
<label>Device ID<input id="m_id" type="text" autocomplete="off" spellcheck="false"></label>
<label>IP address<input id="m_addr" type="text" placeholder="192.168.1.50" autocomplete="off"></label>
<label><span>Local key <span id="m_keylen" class="muted"></span></span><input id="m_key" type="password" autocomplete="new-password" autocapitalize="off" autocorrect="off" spellcheck="false" oninput="keyHint()"></label>
<label>Protocol version<input id="m_ver" type="text" placeholder="3.3" autocomplete="off" inputmode="decimal"></label>
<label>Product ID (optional)<input id="m_pid" type="text" autocomplete="off" spellcheck="false"></label>
<label>Definition URL (optional)<input id="m_def" type="text" placeholder="GitHub address of a definition file" autocomplete="off"></label>
</div>
<div class="row" style="margin-top:12px;align-items:center"><label class="check"><input id="m_show" type="checkbox" onchange="showKey()"> Show key</label><button class="plain" onclick="manualCancel()">Cancel</button></div>
</div>
<div id="devicesview"><p class="muted">Optional: paste the GitHub address of a device's definition file (for example from the tuya-local project) into the Definition URL column. Only that one file is downloaded, when you save.</p><div id="devicearea" class="device"></div></div></section>
<section class="card"><h2>3. Save configuration</h2><p class="muted">Saves what is showing in section 2: the ticked devices, or the manual device form. Each needs a local key and LAN address. Credentials are written to config.yml with restrictive file permissions.</p><button onclick="saveConfig()">Save selected devices to config.yml</button><div id="savestatus" class="status hidden"></div></section>
<section class="card"><h2>4. Configured devices</h2><p class="muted">Devices saved in config.yml with live status from the bridge. Disable keeps a device in the file but stops polling it. Remove deletes it from config.yml, sets its settings file aside as a .bak copy, and clears its retained MQTT topics. config.yml keeps only connection details; each device's datapoints and options are in devices/&lt;name&gt;.yml. Datapoints opens the editor with live values.</p><div id="configured" class="device"></div><div id="cfgmsg" class="status hidden"></div><div id="editor" class="hidden"></div></section></main>
<script>let devices=[];async function api(path,body){let r=await fetch(path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});let t=await r.text(),j;try{j=JSON.parse(t)}catch(e){j=null}if(r.status===401){location.href='/login';return new Promise(()=>{})}if(!r.ok)throw Error((j&&j.detail)||`Server error ${r.status}: ${t.slice(0,200)||r.statusText} (see: docker compose logs tuya-mqtt)`);if(!j)throw Error('Server returned an unexpected non-JSON response');return j}function msg(id,s){let e=document.getElementById(id);e.textContent=s;e.classList.remove('hidden')}async function startLogin(){try{let x=await api('/api/login/qr',{user_code:document.getElementById('user').value,app:document.getElementById('app').value});let q=document.getElementById('qr');q.src=x.qr;q.classList.remove('hidden');document.getElementById('instructions').textContent=x.instructions;document.getElementById('check').classList.remove('hidden');msg('loginstatus','QR code ready. Scan and approve it in your Tuya app.')}catch(e){msg('loginstatus',e.message)}}async function checkLogin(){try{let x=await api('/api/login/check',{});msg('loginstatus',x.message);if(x.authenticated){document.getElementById('check').disabled=true;document.getElementById('forget').classList.remove('hidden')}}catch(e){msg('loginstatus',e.message)}}async function forgetLogin(){try{await api('/api/login/forget',{});devices=[];render();document.getElementById('forget').classList.add('hidden');document.getElementById('check').disabled=false;msg('loginstatus','Tuya account disconnected. Scan a new QR code to connect again.')}catch(e){msg('loginstatus',e.message)}}api('/api/status').then(x=>{if(x.authenticated){msg('loginstatus','Tuya account connected from a saved login. Retrieve devices; no QR scan needed.');document.getElementById('forget').classList.remove('hidden')}}).catch(()=>{});async function refreshDevices(){showView('devices');try{let x=await api('/api/devices/refresh',{});devices=x.devices;render();msg('devstatus',`Retrieved ${x.count} account devices.`)}catch(e){msg('devstatus',e.message)}}async function scanLan(){showView('devices');try{let x=await api('/api/devices/scan',{});devices=x.devices;render();msg('devstatus',x.found.length?`LAN scan found ${x.found.length} Tuya device(s).`:'LAN scan found 0 Tuya device(s). Check that the devices are powered on and on the same network as this container, and that the container uses the host network (network_mode: host) or a macvlan network: broadcasts do not reach a container on the default Docker bridge network.')}catch(e){msg('devstatus',e.message)}}function render(){let a=document.getElementById('devicearea');if(!devices.length){a.innerHTML='<p class="muted">No devices loaded yet.</p>';return}a.innerHTML='<table><thead><tr><th>Select</th><th>Name</th><th>Product</th><th>Device ID</th><th>LAN IP</th><th>Protocol version</th><th>Key</th><th>Local</th><th>Definition</th><th>Definition URL</th></tr></thead><tbody>'+devices.map(d=>`<tr><td><input type="checkbox" value="${esc(d.id)}" ${!d.configured&&d.local_key&&d.ip?'checked':''}></td><td>${esc(d.config_name||d.name)}${d.configured?' <small>✓ configured</small>':''}</td><td>${esc(d.product_name||'')}</td><td>${esc(d.id)}</td><td><input class="ip" data-id="${esc(d.id)}" type="text" style="width:120px" value="${esc(d.ip||'')}" placeholder="192.168.1.50"></td><td><input class="version" data-id="${esc(d.id)}" type="number" step="0.01" min="3" max="4" style="width:64px" value="${esc(d.version||'')}" placeholder="3.3"></td><td>${d.local_key?'Available':'Missing'}</td><td>${d.support_local?'Yes':'Unknown'}</td><td>${d.definition?esc(d.definition):'<span class="muted">none</span>'}</td><td><input class="defurl" data-id="${esc(d.id)}" type="text" style="width:200px" placeholder="GitHub address (optional)"></td></tr>`).join('')+'</tbody></table>'}function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}async function saveConfig(replace){try{let ids=view==='devices'?[...document.querySelectorAll('#devicearea input[type=checkbox]:checked')].map(x=>x.value):[];if(view==='manual'&&!manualFilled(manualPayload())){msg('savestatus','Fill in the manual device form first.');return}if(view==='devices'&&!ids.length){msg('savestatus','Select at least one device.');return}let versions={},ips={};document.querySelectorAll('#devicearea input.version').forEach(e=>{if(e.value)versions[e.dataset.id]=Number(e.value)});document.querySelectorAll('#devicearea input.ip').forEach(e=>{if(e.value.trim())ips[e.dataset.id]=e.value.trim()});let definition_urls={};document.querySelectorAll('#devicearea input.defurl').forEach(e=>{if(e.value.trim())definition_urls[e.dataset.id]=e.value.trim()});let body={device_ids:ids,versions,ips,definition_urls},m=manualPayload();if(view==='manual'&&manualFilled(m)){body.manual=m;body.replace_manual=replace===true}let x=await api('/api/config/save',body);if(x.exists&&!x.saved){let box=document.getElementById('savestatus');box.innerHTML='A device with this ID is already configured as <b>'+esc(x.name)+'</b>. Nothing was saved. <button onclick="saveConfig(true)">Update its connection details and save</button>';box.classList.remove('hidden');return}devices=x.devices;render();let extra='';if(x.manual){extra=' '+(x.manual.exists?'Updated ':'Added ')+x.manual.name+' (MQTT topic '+x.manual.topic+').'+(x.manual.warnings&&x.manual.warnings.length?' '+x.manual.warnings.join(' '):'');manualCancel()}msg('savestatus',`Saved ${x.count} device(s) to ${x.path}; config now has ${x.total}. Existing devices were kept. The bridge reloads automatically.`+extra+(x.notes&&x.notes.length?' '+x.notes.join(' '):'')+(view==='devices'&&manualFilled(manualPayload())?' The manual device form was not saved because it is hidden; press Add device manually and then Save configuration to add it.':''));loadConfigured()}catch(e){msg('savestatus',e.message)}}
let cfgList=[],pendingRemove=null,ed=null,edTimer=null;
async function loadConfigured(){try{let x=await api('/api/configured');cfgList=x.devices;renderConfigured()}catch(e){document.getElementById('configured').innerHTML='<p class="muted">'+esc(e.message)+'</p>'}}
function statusText(d){if(!d.enabled)return 'Disabled';if(d.online===true)return 'Online';if(d.online===false)return 'Offline'+(d.last_error?' ('+d.last_error+')':'');return 'Waiting for first poll'}
function renderConfigured(){
 let a=document.getElementById('configured');
 if(!cfgList.length){a.innerHTML='<p class="muted">No devices in config.yml yet.</p>';return}
 a.innerHTML='<table><thead><tr><th>Name</th><th>Status</th><th>Address</th><th>Datapoints</th><th></th></tr></thead><tbody>'+cfgList.map(d=>{
  let id=esc(d.id);
  let rm=pendingRemove===d.id
   ?`<button class="danger" onclick="removeDevice('${id}')">Confirm remove</button> <button class="plain" onclick="pendingRemove=null;renderConfigured()">Cancel</button>`
   :`<button class="plain" onclick="pendingRemove='${id}';renderConfigured()">Remove</button>`;
  let source=d.explicit?'own file':(d.definition?esc(d.definition):'none');
  return `<tr><td>${esc(d.name)}<br><small class="muted">${esc(d.id)}</small></td><td>${esc(statusText(d))}</td><td>${esc(d.address)}</td><td>${d.datapoints} <small class="muted">(${source})</small></td><td><button onclick="edOpen('${id}')">Datapoints</button> <button class="plain" onclick="setEnabled('${id}',${!d.enabled})">${d.enabled?'Disable':'Enable'}</button> ${rm}</td></tr>`}).join('')+'</tbody></table>'}
async function cfgAction(path,body,okMsg){try{let x=await api(path,body);msg('cfgmsg',okMsg(x));await loadConfigured()}catch(e){msg('cfgmsg',e.message)}}
function setEnabled(id,en){cfgAction('/api/configured/enabled',{id,enabled:en},()=>en?'Device enabled. The bridge reloads automatically.':'Device disabled. It stays in config.yml but is no longer polled.')}
function removeDevice(id){pendingRemove=null;if(ed&&ed.id===id)edClose();cfgAction('/api/configured/remove',{id},x=>'Device removed from config.yml (config.yml.bak and a .bak copy of its settings file were kept)'+(x.topics_cleared?' and its retained MQTT topics were cleared.':'. Its old MQTT topics were not cleared because the bridge is not connected; clear them on the broker if needed.'))}

function pyStr(v){return v===true?'True':v===false?'False':String(v)}
function shown(raw,r){
 if(raw===undefined)return '—';
 let m=r.extra&&r.extra.values;if(m&&pyStr(raw) in m)return String(m[pyStr(raw)]);
 let d=parseFloat(r.divisor)||1,u=r.unit?' '+r.unit:'';
 if(r.type==='bool')return String(raw===true||raw==='true'||raw===1);
 if(r.type==='float'){let n=Number(raw)/d;return isNaN(n)?String(raw):String(Math.round(n*10000)/10000)+u}
 if(r.type==='int'){let n=d!==1?Math.trunc(Number(raw)/d):Number(raw);return isNaN(n)?String(raw):String(n)+u}
 return typeof raw==='object'?JSON.stringify(raw):String(raw)}
function guessType(v){return typeof v==='boolean'?'bool':typeof v==='number'?'int':typeof v==='string'?'str':'raw'}

async function edOpen(id){try{
 let x=await api('/api/device/datapoints',{id});
 ed={id:x.id,name:x.name,file:x.file,rows:x.rows,explicit:x.explicit,definition:x.definition,suggestions:x.suggestions,files:x.files,live:x.live,source:''};
 edRender();clearInterval(edTimer);edTimer=setInterval(edPoll,2000);
 document.getElementById('editor').scrollIntoView({behavior:'smooth'})}catch(e){msg('cfgmsg',e.message)}}
function edClose(){ed=null;clearInterval(edTimer);document.getElementById('editor').classList.add('hidden')}
async function edPoll(){if(!ed)return;try{let x=await api('/api/live/'+encodeURIComponent(ed.id));if(ed){ed.live=x;edLive()}}catch(e){}}
function edRow(r,i){
 let types=['bool','int','float','str','raw'].map(t=>`<option ${r.type===t?'selected':''}>${t}</option>`).join('');
 return `<tr><td><input type="text" style="width:130px" value="${esc(r.alias)}" oninput="edSet(${i},'alias',this.value)"></td><td><input type="text" style="width:48px" value="${esc(r.id)}" oninput="edSet(${i},'id',this.value)"></td><td><select onchange="edSet(${i},'type',this.value)">${types}</select></td><td><input type="text" style="width:60px" value="${esc(r.divisor)}" oninput="edSet(${i},'divisor',this.value)"></td><td><input type="text" style="width:48px" value="${esc(r.unit)}" oninput="edSet(${i},'unit',this.value)"></td><td><input type="checkbox" ${r.readonly?'checked':''} onchange="edSet(${i},'readonly',this.checked)"></td><td class="live" id="lr${i}">—</td><td class="live" id="lv${i}">—</td><td><button class="plain" onclick="edDel(${i})">✕</button></td></tr>`}
function edRender(){
 let el=document.getElementById('editor');el.classList.remove('hidden');
 let sug=ed.suggestions.map(s=>`<option value="${esc(s.file)}">${esc(s.file)} — covers ${s.matched} of its ${s.total} datapoints (suggested)</option>`).join('');
 let rest=ed.files.filter(f=>!ed.suggestions.some(s=>s.file===f.file)).map(f=>`<option value="${esc(f.file)}">${esc(f.file)}${f.name?' — '+esc(f.name):''}</option>`).join('');
 let src=ed.source?`Loaded from ${esc(ed.source)} (not saved yet)`:(ed.explicit?`Datapoints saved in ${esc(ed.file)}`:(ed.definition?`Automatic, from definition ${esc(ed.definition)}`:'No datapoints configured'));
 el.innerHTML=`<h3>Datapoints for ${esc(ed.name)}</h3><p class="muted">${src}</p>
 <div class="row"><select id="edfile"><option value="">Load a stored definition file...</option>${sug}${rest}</select><button class="plain" onclick="edPreview()">Preview</button></div>
 <div class="row" style="margin-top:8px"><input id="edurl" style="flex:1" placeholder="GitHub address of a definition file, e.g. https://github.com/.../devices/xyz.yaml"><button class="plain" onclick="edFetch()">Fetch from GitHub</button></div>
 <div id="edmsg" class="status hidden"></div>
 <p id="edlive" class="muted"></p>
 <div class="edtable"><table><thead><tr><th>Alias</th><th>DP</th><th>Type</th><th>Divisor</th><th>Unit</th><th>Read-only</th><th>Raw now</th><th>Value now</th><th></th></tr></thead><tbody>${ed.rows.map(edRow).join('')}</tbody></table></div>
 <div id="edunmapped" style="margin-top:8px"></div>
 <div class="row" style="margin-top:12px"><button class="plain" onclick="edAdd()">Add row</button><button onclick="edSave()">Save datapoints</button>${ed.source?`<button class="plain" onclick="edUse()">Use ${esc(ed.source)} as the definition instead</button>`:''}<button class="plain" onclick="edReset()">Reset to automatic</button><button class="plain" onclick="edClose()">Close</button></div>`;
 edLive()}
function edLive(){
 if(!ed)return;
 let l=ed.live||{},dps=l.dps||{};
 ed.rows.forEach((r,i)=>{let raw=dps[r.id],a=document.getElementById('lr'+i),b=document.getElementById('lv'+i);if(a)a.textContent=raw===undefined?'—':JSON.stringify(raw);if(b)b.textContent=shown(raw,r)});
 let st=l.online===true?'online':l.online===false?'offline':'no data yet',keys=Object.keys(dps);
 let t=document.getElementById('edlive');
 if(t)t.textContent=`Live from the bridge: ${st}`+(l.updated_at?`, last reading ${new Date(l.updated_at).toLocaleTimeString()}`:'')+(keys.length?`, ${keys.length} datapoints reported`:'')+(l.last_error?`. ${l.last_error}`:'');
 let used=new Set(ed.rows.map(r=>String(r.id))),un=keys.filter(k=>!used.has(k)),u=document.getElementById('edunmapped');
 if(u)u.innerHTML=un.length?'<span class="muted">Reported but not mapped:</span> '+un.map(k=>`<button class="plain" onclick="edAddDp('${esc(k)}')">+ DP ${esc(k)} = ${esc(JSON.stringify(dps[k]))}</button>`).join(' '):''}
function edSet(i,f,v){ed.rows[i][f]=v;edLive()}
function edDel(i){ed.rows.splice(i,1);edRender()}
function edAdd(){ed.rows.push({alias:'',id:'',type:'raw',divisor:'',unit:'',readonly:false,extra:{}});edRender()}
function edAddDp(k){let v=((ed.live||{}).dps||{})[k];ed.rows.push({alias:'dp_'+k,id:k,type:guessType(v),divisor:'',unit:'',readonly:false,extra:{}});edRender()}
function edCoverage(prefix){let keys=Object.keys((ed.live||{}).dps||{}),used=new Set(ed.rows.map(r=>String(r.id)));return keys.length?`${prefix} These rows cover ${keys.filter(k=>used.has(k)).length} of the ${keys.length} datapoints the device reports.`:prefix}
async function edPreview(){let f=document.getElementById('edfile').value;if(!f)return;try{let x=await api('/api/definitions/preview',{file:f});ed.rows=x.rows;ed.source=x.file;edRender();msg('edmsg',edCoverage(`Previewing ${x.file}. Nothing is saved until you press Save datapoints.`))}catch(e){msg('edmsg',e.message)}}
async function edFetch(){let u=document.getElementById('edurl').value.trim();if(!u)return;try{let x=await api('/api/definitions/fetch',{url:u});ed.rows=x.rows;ed.source=x.file;ed.files=ed.files.some(f=>f.file===x.file)?ed.files:ed.files.concat([{file:x.file,name:x.name}]);edRender();msg('edmsg',edCoverage(`Downloaded ${x.file} (${x.datapoints} datapoints) from GitHub. Nothing is saved yet.`))}catch(e){msg('edmsg',e.message)}}
async function edReopen(m){let id=ed.id;await edOpen(id);msg('edmsg',m);loadConfigured()}
async function edSave(){try{let x=await api('/api/device/datapoints/save',{id:ed.id,rows:ed.rows.map(r=>({alias:r.alias,id:r.id,type:r.type,divisor:r.divisor,unit:r.unit,readonly:!!r.readonly,extra:r.extra||{}}))});await edReopen(`Saved ${x.count} datapoints to ${ed.file}. The bridge reloads automatically.`)}catch(e){msg('edmsg',e.message)}}
async function edUse(){try{let x=await api('/api/device/definition/use',{id:ed.id,file:ed.source});await edReopen(`The device now uses ${x.definition} automatically. The bridge reloads automatically.`)}catch(e){msg('edmsg',e.message)}}
async function edReset(){try{await api('/api/device/datapoints/reset',{id:ed.id});await edReopen('The datapoints in the device file were cleared; the device now uses its definition, if one matches.')}catch(e){msg('edmsg',e.message)}}
loadConfigured();setInterval(()=>{if(!pendingRemove)loadConfigured()},5000);

function val(id){return document.getElementById(id).value.trim()}
function setVal(id,v){document.getElementById(id).value=v}
function keyHint(){let v=document.getElementById('m_key').value.trim();document.getElementById('m_keylen').textContent=v?'('+v.length+' characters)':''}
function showKey(){document.getElementById('m_key').type=document.getElementById('m_show').checked?'text':'password'}
let view='devices';
function showView(name){view=name;document.getElementById('devicesview').classList.toggle('hidden',name!=='devices');document.getElementById('manualform').classList.toggle('hidden',name!=='manual')}
function manualPayload(){return {name:val('m_name'),id:val('m_id'),address:val('m_addr'),local_key:document.getElementById('m_key').value,version:val('m_ver'),product_id:val('m_pid'),definition_url:val('m_def')}}
function manualFilled(m){return ['name','id','address','local_key','product_id','definition_url'].some(k=>String(m[k]||'').trim()!=='')}
function manualOpen(){showView('manual');document.getElementById('devstatus').classList.add('hidden');document.getElementById('m_name').focus()}
function manualCancel(){['m_name','m_id','m_addr','m_key','m_ver','m_pid','m_def'].forEach(id=>setVal(id,''));document.getElementById('m_show').checked=false;showKey();keyHint();showView('devices')}
</script></body></html>'''


def main():
    import uvicorn
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    uvicorn.run(app, host=os.getenv("SETUP_HOST", "0.0.0.0"), port=int(os.getenv("SETUP_PORT", "8000")))


if __name__ == "__main__":
    main()
