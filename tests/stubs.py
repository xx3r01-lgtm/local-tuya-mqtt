"""Stand-ins for third-party packages that may not be installed where tests run.

Only modules that cannot be imported are replaced, so with the real packages
installed the tests exercise those instead.
"""
import importlib
import sys
import types


def _missing(name: str) -> bool:
    try:
        importlib.import_module(name)
        return False
    except ImportError:
        return True


def _mod(name: str, **attrs) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module
    return module


class _App:
    def __init__(self, *a, **k):
        pass

    def middleware(self, *a):
        return lambda f: f

    def post(self, *a, **k):
        return lambda f: f

    get = post


class _HTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code, self.detail = status_code, detail


class _Model:
    def __init__(self, **kwargs):
        for name, value in vars(type(self)).items():
            if not name.startswith("_") and not callable(value):
                setattr(self, name, value)
        self.__dict__.update(kwargs)


def install() -> None:
    if _missing("paho.mqtt.client"):
        client = _mod("paho.mqtt.client", Client=lambda *a, **k: types.SimpleNamespace(
            will_set=lambda *a, **k: None, publish=lambda *a, **k: None),
            CallbackAPIVersion=types.SimpleNamespace(VERSION2=2))
        _mod("paho.mqtt", client=client)
        _mod("paho", mqtt=sys.modules["paho.mqtt"])
    if _missing("tinytuya"):
        _mod("tinytuya", OutletDevice=object)
    if _missing("fastapi"):
        _mod("fastapi", FastAPI=_App, HTTPException=_HTTPException, Request=object)
        _mod("fastapi.responses", HTMLResponse=object, JSONResponse=object, RedirectResponse=object)
    if _missing("starlette"):
        _mod("starlette")
        _mod("starlette.middleware")
        _mod("starlette.middleware.base", BaseHTTPMiddleware=object)
    if _missing("pydantic"):
        _mod("pydantic", BaseModel=_Model)
    if _missing("qrcode"):
        _mod("qrcode")
    if _missing("tuya_sharing"):
        _mod("tuya_sharing", LoginControl=0, Manager=0,
             SharingDeviceListener=object, SharingTokenListener=object)
