from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import threading
import time
from html import escape as _h
from urllib.parse import parse_qs
from pathlib import Path
from typing import Any

import tinytuya
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from pydantic import BaseModel
import qrcode
from .config import ConfigError, slug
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


def _read_existing() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


class StartLogin(BaseModel):
    user_code: str
    app: str = "smartlife"  # smartlife or tuya


class SaveDevices(BaseModel):
    device_ids: list[str]
    versions: dict[str, float] = {}
    ips: dict[str, str] = {}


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


@app.post("/api/devices/scan")
def scan_lan():
    try:
        # TinyTuya UDP discovery reports device id, IP and (when available) protocol version.
        found = tinytuya.deviceScan()
        if isinstance(found, dict):
            if any(k in found for k in ("gwId", "id", "device_id", "ip")):
                scan = [found]
            else:
                scan = found.get("devices", list(found.values()))
        else:
            scan = found or []
        normalized = []
        for item in scan:
            if not isinstance(item, dict):
                continue
            normalized.append({"id": item.get("gwId") or item.get("id") or item.get("device_id"),
                               "ip": item.get("ip") or item.get("address"),
                               "version": item.get("version") or item.get("protocol_version")})
        with _lock:
            _state["scan"] = normalized
            devices = _state.get("devices", [])
            by_id = {str(x.get("id")): x for x in normalized if x.get("id")}
            for d in devices:
                match = by_id.get(str(d["id"]))
                if match:
                    d["ip"] = match.get("ip") or d.get("ip") or ""
                    d["version"] = match.get("version")
            _annotate(devices)
        return {"devices": _state.get("devices", []), "found": normalized}
    except Exception as exc:
        LOG.exception("LAN discovery failed")
        raise HTTPException(502, f"LAN discovery failed: {exc}") from exc


@app.post("/api/config/save")
def save_config(payload: SaveDevices):
    with _lock:
        devices = list(_state.get("devices", []))
    selected = set(payload.device_ids)
    chosen = [d for d in devices if d["id"] in selected]
    if not chosen:
        raise HTTPException(400, "Select at least one device")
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
        else:
            entry = {"name": str(d["name"]).strip(), "id": d["id"], "address": ip,
                     "local_key": d["local_key"], "version": float(version),
                     "poll_interval": 10, "datapoints": {}}
        updated[str(d["id"])] = entry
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
    temp = CONFIG_PATH.with_suffix(CONFIG_PATH.suffix + ".tmp")
    try:
        CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(yaml.safe_dump(config, sort_keys=False, allow_unicode=True), encoding="utf-8")
        os.chmod(temp, 0o600)
        temp.replace(CONFIG_PATH)
    except OSError as exc:
        LOG.exception("Could not write %s", CONFIG_PATH)
        raise HTTPException(500, f"Cannot write {CONFIG_PATH}: {exc}. The container runs as UID {os.getuid()}:{os.getgid()}; "
                                 f"make ./config writable by that user (set PUID/PGID in .env or chown the folder).") from exc
    with _lock:
        for d in _state.get("devices", []):
            if str(d["id"]) in selected_ids:
                saved = next(i for i in output if str(i.get("id")) == str(d["id"]))
                d["ip"], d["version"] = saved["address"], saved["version"]
        _annotate(_state.get("devices", []))
        devices_out = list(_state.get("devices", []))
    return {"saved": True, "path": str(CONFIG_PATH), "count": len(selected_ids), "total": len(output),
            "devices": devices_out}


LOGIN_HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>tuya-mqtt login</title>
<style>:root{color-scheme:dark}body{font:16px system-ui;background:#0f1419;color:#e6e9ed;margin:0;display:flex;min-height:100vh;align-items:center;justify-content:center}form{background:#1a2027;border:1px solid #2d3640;border-radius:14px;padding:28px;width:300px;box-shadow:0 2px 12px #00000066}h1{margin:0 0 4px;font-size:22px}p{color:#8b98a7;margin:0 0 18px}label{display:block;font-size:14px;margin:12px 0 4px}input,button{font:inherit;padding:11px;border:1px solid #3a4652;border-radius:8px;width:100%;box-sizing:border-box;background:#0f1419;color:#e6e9ed}button{background:#3b82f6;color:white;border:0;cursor:pointer;margin-top:18px}.err{background:#3b1a1a;color:#ffb4ab;border-radius:8px;padding:10px;margin-bottom:8px;font-size:14px}</style></head><body>
<form method="post" action="/login"><h1>tuya-mqtt setup<!--LOGOUT--></h1><p>Sign in to continue</p><!--ERROR--><label for="u">Username</label><input id="u" name="username" autocomplete="username" autofocus required><label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required><button type="submit">Sign in</button></form></body></html>'''


HTML = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>tuya-mqtt setup</title>
<style>:root{color-scheme:dark}body{font:16px system-ui;background:#0f1419;color:#e6e9ed;margin:0}.wrap{max-width:900px;margin:36px auto;padding:0 18px}.card{background:#1a2027;border:1px solid #2d3640;border-radius:14px;padding:22px;margin:16px 0;box-shadow:0 2px 12px #00000066}h1{margin-bottom:4px}.muted{color:#8b98a7}.row{display:flex;gap:12px;flex-wrap:wrap}input,select,button{font:inherit;padding:11px;border:1px solid #3a4652;border-radius:8px;background:#0f1419;color:#e6e9ed}input::placeholder{color:#6b7885}input{min-width:260px}input[type=checkbox]{min-width:0;width:18px;height:18px;padding:0}.device input[type=text],.device input[type=number]{padding:6px 8px;min-width:0}.device td,.device th{padding:8px 6px}.device td:nth-child(4){word-break:break-all;font-size:13px}.logout{float:right;font-size:14px;color:#6ea8fe;text-decoration:none}button{background:#3b82f6;color:white;border:0;cursor:pointer}button:disabled{opacity:.5}table{border-collapse:collapse;width:100%;margin-top:12px}td,th{text-align:left;border-bottom:1px solid #2d3640;padding:10px 6px;font-size:14px}#qr{max-width:250px;display:block;margin:12px 0;background:#fff;padding:8px;border-radius:8px}.hidden{display:none}.status{padding:10px;background:#16263d;color:#cfe0ff;border-radius:8px;margin-top:12px;white-space:pre-wrap}.device{overflow:auto}</style></head><body><main class="wrap"><h1>tuya-mqtt setup</h1><div class="muted">Connect your Tuya / Smart Life account, discover Wi-Fi devices and write config.yml.</div>
<section class="card"><h2>1. Connect Tuya account</h2><p class="muted">Find your User Code in the app under Me/Profile → Settings → Account and Security. No Tuya IoT developer project is required.</p><div class="row"><input id="user" placeholder="Tuya / Smart Life User Code"><select id="app"><option value="smartlife">Smart Life</option><option value="tuya">Tuya Smart</option></select><button onclick="startLogin()">Generate QR code</button></div><img id="qr" class="hidden"><p id="instructions" class="muted"></p><button id="check" class="hidden" onclick="checkLogin()">Check login approval</button> <button id="forget" class="hidden" onclick="forgetLogin()">Disconnect Tuya account</button><div id="loginstatus" class="status hidden"></div></section>
<section class="card"><h2>2. Retrieve devices and scan LAN</h2><p class="muted">After approving the QR login, retrieve account devices, then scan your LAN to match device IDs to IP addresses and protocol versions.</p><div class="row"><button onclick="refreshDevices()">Retrieve Tuya devices</button><button onclick="scanLan()">Scan local network</button></div><div id="devicearea" class="device"></div></section>
<section class="card"><h2>3. Save configuration</h2><p class="muted">Select local Wi-Fi devices that have a local key and LAN address. Credentials are written to config.yml with restrictive file permissions.</p><button onclick="saveConfig()">Save selected devices to config.yml</button><div id="savestatus" class="status hidden"></div></section></main>
<script>let devices=[];async function api(path,body){let r=await fetch(path,{method:body?'POST':'GET',headers:{'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});let t=await r.text(),j;try{j=JSON.parse(t)}catch(e){j=null}if(r.status===401){location.href='/login';return new Promise(()=>{})}if(!r.ok)throw Error((j&&j.detail)||`Server error ${r.status}: ${t.slice(0,200)||r.statusText} (see: docker compose logs tuya-mqtt)`);if(!j)throw Error('Server returned an unexpected non-JSON response');return j}function msg(id,s){let e=document.getElementById(id);e.textContent=s;e.classList.remove('hidden')}async function startLogin(){try{let x=await api('/api/login/qr',{user_code:document.getElementById('user').value,app:document.getElementById('app').value});let q=document.getElementById('qr');q.src=x.qr;q.classList.remove('hidden');document.getElementById('instructions').textContent=x.instructions;document.getElementById('check').classList.remove('hidden');msg('loginstatus','QR code ready. Scan and approve it in your Tuya app.')}catch(e){msg('loginstatus',e.message)}}async function checkLogin(){try{let x=await api('/api/login/check',{});msg('loginstatus',x.message);if(x.authenticated){document.getElementById('check').disabled=true;document.getElementById('forget').classList.remove('hidden')}}catch(e){msg('loginstatus',e.message)}}async function forgetLogin(){try{await api('/api/login/forget',{});devices=[];render();document.getElementById('forget').classList.add('hidden');document.getElementById('check').disabled=false;msg('loginstatus','Tuya account disconnected. Scan a new QR code to connect again.')}catch(e){msg('loginstatus',e.message)}}api('/api/status').then(x=>{if(x.authenticated){msg('loginstatus','Tuya account connected from a saved login. Retrieve devices; no QR scan needed.');document.getElementById('forget').classList.remove('hidden')}}).catch(()=>{});async function refreshDevices(){try{let x=await api('/api/devices/refresh',{});devices=x.devices;render();msg('loginstatus',`Retrieved ${x.count} account devices.`)}catch(e){msg('loginstatus',e.message)}}async function scanLan(){try{let x=await api('/api/devices/scan',{});devices=x.devices;render();msg('loginstatus',`LAN scan found ${x.found.length} Tuya device(s).`)}catch(e){msg('loginstatus',e.message)}}function render(){let a=document.getElementById('devicearea');if(!devices.length){a.innerHTML='<p class="muted">No devices loaded yet.</p>';return}a.innerHTML='<table><thead><tr><th>Select</th><th>Name</th><th>Product</th><th>Device ID</th><th>LAN IP (editable)</th><th>Protocol version</th><th>Key</th><th>Local</th></tr></thead><tbody>'+devices.map(d=>`<tr><td><input type="checkbox" value="${esc(d.id)}" ${!d.configured&&d.local_key&&d.ip?'checked':''}></td><td>${esc(d.config_name||d.name)}${d.configured?' <small>✓ configured</small>':''}</td><td>${esc(d.product_name||'')}</td><td>${esc(d.id)}</td><td><input class="ip" data-id="${esc(d.id)}" type="text" style="width:120px" value="${esc(d.ip||'')}" placeholder="192.168.1.50"></td><td><input class="version" data-id="${esc(d.id)}" type="number" step="0.01" min="3" max="4" style="width:64px" value="${esc(d.version||'')}" placeholder="3.3"></td><td>${d.local_key?'Available':'Missing'}</td><td>${d.support_local?'Yes':'Unknown'}</td></tr>`).join('')+'</tbody></table>'}function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}async function saveConfig(){try{let ids=[...document.querySelectorAll('#devicearea input[type=checkbox]:checked')].map(x=>x.value);let versions={},ips={};document.querySelectorAll('#devicearea input.version').forEach(e=>{if(e.value)versions[e.dataset.id]=Number(e.value)});document.querySelectorAll('#devicearea input.ip').forEach(e=>{if(e.value.trim())ips[e.dataset.id]=e.value.trim()});let x=await api('/api/config/save',{device_ids:ids,versions,ips});devices=x.devices;render();msg('savestatus',`Saved ${x.count} device(s) to ${x.path}; config now has ${x.total}. Existing devices were kept. The bridge reloads automatically.`)}catch(e){msg('savestatus',e.message)}}</script></body></html>'''


def main():
    import uvicorn
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    uvicorn.run(app, host=os.getenv("SETUP_HOST", "0.0.0.0"), port=int(os.getenv("SETUP_PORT", "8000")))


if __name__ == "__main__":
    main()
