"""Device definitions from the tuya-local project.

tuya-local (https://github.com/make-all/tuya-local, MIT licence) keeps one YAML
file per supported device type, describing what each Tuya datapoint means. You
paste the GitHub address of the file for your device and only that one file is
downloaded into the definitions directory (default /data/definitions). The
files are indexed by product id, and a definition is translated into this
project's `datapoints:` format, so config.yml only needs basic device details.

Nothing from tuya-local is bundled with this project, and the full repository
is never downloaded.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import yaml

LOG = logging.getLogger("tuya_mqtt.definitions")

MAX_FILE_BYTES = 1024 * 1024
ALLOWED_HOSTS = {"github.com", "raw.githubusercontent.com"}
_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
DISABLE_WORDS = {"none", "off", "false", "no", "disabled"}

# For these entity types the DP named below is the entity's main value, so it
# gets the entity's own alias. Other DPs become <entity>_<dp name>.
_PRIMARY_DP = {
    "sensor": "sensor", "binary_sensor": "sensor", "switch": "switch",
    "number": "value", "text": "value", "select": "option",
    "button": "button", "valve": "valve", "lock": "lock",
}
_READONLY_ENTITIES = {"sensor", "binary_sensor"}


class DefinitionError(RuntimeError):
    pass


def definitions_dir() -> Path:
    return Path(os.getenv("TUYA_DEFINITIONS_DIR", "/data/definitions"))


def _sources_path() -> Path:
    d = definitions_dir()
    return d.with_name(d.name + "-sources.json")


def _index_path() -> Path:
    # Kept beside (not inside) the directory so writing it does not change the
    # directory's modification time, which is used to notice added files.
    d = definitions_dir()
    return d.with_name(d.name + "-index.json")


def _load_yaml(text: str) -> Any:
    return yaml.load(text, Loader=_YAML_LOADER)


# --------------------------------------------------------------------------
# Reading a definition
# --------------------------------------------------------------------------

def _entities(data: dict) -> list[dict]:
    """All entities, supporting both the current and the older file layouts."""
    found: list[dict] = []
    primary = data.get("primary_entity")
    if isinstance(primary, dict):
        found.append(primary)
    for key in ("secondary_entities", "entities"):
        items = data.get(key)
        if isinstance(items, list):
            found.extend(e for e in items if isinstance(e, dict))
    return found


def _slug(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value).lower()).strip("_")


def summarise(data: Any) -> dict | None:
    """What the index stores about one definition file."""
    if not isinstance(data, dict):
        return None
    ids: set[str] = set()
    required: set[str] = set()
    for entity in _entities(data):
        for dp in entity.get("dps") or []:
            if not isinstance(dp, dict) or "id" not in dp:
                continue
            ids.add(str(dp["id"]))
            if not dp.get("optional"):
                required.add(str(dp["id"]))
    products = [str(p["id"]) for p in data.get("products") or []
                if isinstance(p, dict) and p.get("id") is not None]
    return {"name": str(data.get("name", "")), "products": products,
            "ids": sorted(ids, key=_num), "required": sorted(required, key=_num)}


def _num(value: str) -> tuple[int, str]:
    return (int(value), value) if value.isdigit() else (10**9, value)


def _mapping_rules(dp: dict) -> tuple[float | None, dict, dict]:
    """Return (scale, values, commands) from the simple mapping rules.

    Rules that depend on other datapoints (constraint/conditions) are not
    supported here; the DP is still published, just without that rule.
    """
    scale: float | None = None
    values: dict[str, Any] = {}
    commands: dict[str, Any] = {}
    for rule in dp.get("mapping") or []:
        if not isinstance(rule, dict) or rule.get("constraint") or rule.get("conditions"):
            continue
        if "dps_val" not in rule:
            if rule.get("scale") not in (None, 0):
                scale = rule["scale"]
            continue
        if rule["dps_val"] is None or "value" not in rule:
            continue
        values[str(rule["dps_val"])] = rule["value"]
        commands.setdefault(str(rule["value"]), rule["dps_val"])
    return scale, values, commands


def flatten(data: dict) -> dict:
    """Translate a definition into {'name', 'datapoints', 'force_dps'}."""
    datapoints: dict[str, dict] = {}
    force: list[str] = []

    def unique(alias: str) -> str:
        candidate, n = alias, 2
        while candidate in datapoints:
            candidate, n = f"{alias}_{n}", n + 1
        return candidate

    for entity in _entities(data):
        kind = str(entity.get("entity", "")) or "entity"
        raw_base = (entity.get("name")
                    or (entity.get("class") if kind in _PRIMARY_DP and kind != "switch" else None)
                    or entity.get("translation_key") or entity.get("translation_only_key") or kind)
        base = _slug(raw_base) or kind
        seen_ids: set[str] = set()
        for dp in entity.get("dps") or []:
            if not isinstance(dp, dict) or "id" not in dp or not dp.get("name"):
                continue
            name = str(dp["name"])
            if name == "available" or dp.get("hidden") is True:
                continue
            dp_id = str(dp["id"])
            if dp_id in seen_ids:  # the same DP listed twice (e.g. an availability helper)
                continue
            seen_ids.add(dp_id)
            alias = base if _PRIMARY_DP.get(kind) == name else f"{base}_{_slug(name)}"
            scale, values, commands = _mapping_rules(dp)
            dp_type = str(dp.get("type", "")).lower()
            if dp_type == "boolean":
                kind_out = "bool"
            elif dp_type in ("integer", "bitfield", "unixtime", "float"):
                kind_out = "float" if (dp_type == "float" or scale not in (None, 1)) else "int"
            elif dp_type == "string":
                kind_out = "str"
            else:
                kind_out = "raw"  # hex, base64, json, utf16b64: published as received
            spec: dict[str, Any] = {"id": dp_id, "type": kind_out}
            if scale not in (None, 1) and kind_out in ("float", "int"):
                spec["divisor"] = scale
            if isinstance(dp.get("unit"), str):
                spec["unit"] = dp["unit"]
            if values:
                spec["values"] = values
                spec["commands"] = commands
            if dp.get("readonly") or kind in _READONLY_ENTITIES:
                spec["readonly"] = True
            if dp.get("force"):
                spec["force"] = True
                force.append(dp_id)
            datapoints[unique(alias)] = spec
    return {"name": str(data.get("name", "")), "datapoints": datapoints,
            "force_dps": sorted(set(force), key=_num)}


# --------------------------------------------------------------------------
# Index and lookup
# --------------------------------------------------------------------------

def _fingerprint() -> list:
    """Names, sizes and modification times of the definition files, to notice added or edited files."""
    result = []
    for path in sorted(definitions_dir().glob("*.y*ml")):
        try:
            stat = path.stat()
        except OSError:
            continue
        result.append([path.name, stat.st_size, stat.st_mtime_ns])
    return result


def build_index() -> dict | None:
    folder = definitions_dir()
    files: dict[str, dict] = {}
    products: dict[str, list[str]] = {}
    for path in sorted(folder.glob("*.y*ml")):
        try:
            info = summarise(_load_yaml(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
            LOG.warning("Skipping unreadable definition %s: %s", path.name, exc)
            continue
        if not info:
            continue
        files[path.name] = info
        for pid in info["products"]:
            products.setdefault(pid, []).append(path.name)
    if not files:
        return None
    index = {"built_at": datetime.now(timezone.utc).isoformat(), "fingerprint": _fingerprint(),
             "files": files, "products": products}
    try:
        _index_path().write_text(json.dumps(index), encoding="utf-8")
    except OSError as exc:
        LOG.warning("Could not store the definitions index: %s", exc)
    return index


def load_index() -> dict | None:
    folder = definitions_dir()
    if not folder.is_dir():
        return None
    try:
        index = json.loads(_index_path().read_text(encoding="utf-8"))
        if isinstance(index, dict) and index.get("fingerprint") == _fingerprint():
            return index
    except (OSError, ValueError):
        pass
    return build_index()


def find_files(product_ids: Iterable[str]) -> list[str]:
    index = load_index()
    if not index:
        return []
    found: list[str] = []
    for pid in product_ids:
        for name in index["products"].get(str(pid), []):
            if name not in found:
                found.append(name)
    return found


def _safe_name(value: str) -> str | None:
    name = value.strip()
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    return name if name.endswith((".yaml", ".yml")) else name + ".yaml"


def resolve(device: dict) -> dict | None:
    """Find and translate the definition for one configured device.

    Uses `definition:` (a file name) when set, `definition: none` to disable,
    otherwise an exact match on `product_id` / `product_key`.
    """
    explicit = device.get("definition")
    if explicit is not None and str(explicit).strip().lower() in DISABLE_WORDS:
        return None
    if explicit:
        name = _safe_name(str(explicit))
    else:
        ids = [str(device[k]) for k in ("product_id", "product_key") if device.get(k)]
        files = find_files(ids)
        if not files:
            return None
        if len(files) > 1:
            LOG.warning("%s: %d definitions list this product (%s); using %s. "
                        "Set `definition:` in config.yml to choose another.",
                        device.get("name"), len(files), ", ".join(files), files[0])
        name = files[0]
    if not name:
        return None
    try:
        data = _load_yaml((definitions_dir() / name).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        LOG.warning("%s: cannot read definition %s: %s", device.get("name"), name, exc)
        return None
    if not isinstance(data, dict):
        return None
    flat = flatten(data)
    flat["file"] = name
    return flat


def suggest(dp_ids: Iterable[Any], limit: int = 5) -> list[dict]:
    """Rank definitions whose required datapoints are all present on the device."""
    index = load_index()
    if not index:
        return []
    have = {str(i) for i in dp_ids}
    ranked = []
    for name, info in index["files"].items():
        if not set(info["required"]) <= have:
            continue
        matched = len(set(info["ids"]) & have)
        if matched:
            ranked.append({"file": name, "name": info["name"], "matched": matched,
                           "total": len(info["ids"])})
    ranked.sort(key=lambda r: (-r["matched"], r["matched"] / r["total"] * -1, r["file"]))
    return ranked[:limit]


# --------------------------------------------------------------------------
# Fetching one definition file from GitHub
# --------------------------------------------------------------------------

def github_raw_url(url: str) -> str:
    """Turn a GitHub file address into its raw-content address (https GitHub hosts only)."""
    parsed = urllib.parse.urlparse(str(url).strip())
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise DefinitionError("Use a https://github.com/... or https://raw.githubusercontent.com/... address")
    parts = [p for p in parsed.path.split("/") if p]
    if parsed.hostname == "github.com":
        # https://github.com/<owner>/<repo>/blob/<ref>/<path to file>.yaml
        if len(parts) < 5 or parts[2] not in ("blob", "raw"):
            raise DefinitionError("Open the .yaml file on GitHub and copy its address (it contains /blob/)")
        owner, repo, _, ref, *path = parts
        raw = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{'/'.join(path)}"
    else:
        if len(parts) < 4:
            raise DefinitionError("That raw.githubusercontent.com address is incomplete")
        raw = "https://raw.githubusercontent.com/" + "/".join(parts)
    if not raw.endswith((".yaml", ".yml")):
        raise DefinitionError("The address must point to a .yaml file")
    return raw


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # never follow a redirect to another host
        return None


def _download(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "tuya-mqtt"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=20) as response:
            data = response.read(MAX_FILE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise DefinitionError("GitHub returned 404: that file does not exist (check the branch and file name)") from exc
        raise DefinitionError(f"GitHub returned HTTP {exc.code} for that file") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise DefinitionError(f"Could not download the file: {exc}") from exc
    if len(data) > MAX_FILE_BYTES:
        raise DefinitionError("That file is larger than a device definition should be; refusing it")
    return data


def _read_sources() -> dict:
    try:
        data = json.loads(_sources_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def fetch_definition(url: str) -> dict:
    """Download one definition file, check it, and store it in the definitions directory."""
    raw = github_raw_url(url)
    name = _safe_name(urllib.parse.unquote(raw.rsplit("/", 1)[1]))
    if not name:
        raise DefinitionError("That file name cannot be used")
    try:
        text = _download(raw).decode("utf-8")
        data = _load_yaml(text)
    except UnicodeDecodeError as exc:
        raise DefinitionError("The file is not text") from exc
    except yaml.YAMLError as exc:
        raise DefinitionError(f"The file is not valid YAML: {exc}") from exc
    if not isinstance(data, dict) or not _entities(data):
        raise DefinitionError("That file is not a device definition (no entities found)")
    flat = flatten(data)
    if not flat["datapoints"]:
        raise DefinitionError("That definition has no datapoints this bridge can use")
    folder = definitions_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        temp = folder / (name + ".part")
        temp.write_text(text, encoding="utf-8")
        temp.replace(folder / name)
        sources = _read_sources()
        sources[name] = {"url": raw, "fetched_at": datetime.now(timezone.utc).isoformat()}
        _sources_path().write_text(json.dumps(sources, indent=1), encoding="utf-8")
    except OSError as exc:
        raise DefinitionError(f"Could not store the definition in {folder}: {exc}") from exc
    info = summarise(data) or {}
    build_index()
    return {"file": name, "name": flat["name"], "datapoints": len(flat["datapoints"]),
            "products": info.get("products", []), "source": raw}


def list_files() -> list[dict]:
    index = load_index()
    if not index:
        return []
    sources = _read_sources()
    return [{"file": name, "name": info["name"], "products": len(info["products"]),
             "source": sources.get(name, {}).get("url", "")}
            for name, info in sorted(index["files"].items())]


def preview(name: str) -> dict:
    """Translate a stored definition file without applying it."""
    safe = _safe_name(name)
    if not safe:
        raise DefinitionError("Invalid file name")
    try:
        data = _load_yaml((definitions_dir() / safe).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        raise DefinitionError(f"Cannot read {safe}: {exc}") from exc
    if not isinstance(data, dict):
        raise DefinitionError(f"{safe} is not a device definition")
    flat = flatten(data)
    flat["file"] = safe
    return flat


def status() -> dict:
    index = load_index()
    if not index:
        return {"available": False, "count": 0}
    return {"available": True, "count": len(index["files"]),
            "products": len(index["products"]), "updated_at": index.get("built_at")}


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage tuya-local device definitions")
    sub = parser.add_subparsers(dest="cmd", required=True)
    fetch = sub.add_parser("fetch", help="download one definition file from its GitHub address")
    fetch.add_argument("url")
    sub.add_parser("status", help="show what is installed")
    match = sub.add_parser("match", help="find the file for a product id")
    match.add_argument("product_id")
    guess = sub.add_parser("suggest", help="rank files for a list of datapoint ids, e.g. 1,9,18,19,20")
    guess.add_argument("dps")
    args = parser.parse_args()
    if args.cmd == "fetch":
        print(fetch_definition(args.url))
    elif args.cmd == "status":
        print(status())
    elif args.cmd == "match":
        print(find_files([args.product_id]) or "no definition lists that product id")
    else:
        for row in suggest(args.dps.split(",")) or []:
            print(f"{row['file']}: {row['matched']}/{row['total']} datapoints  ({row['name']})")


if __name__ == "__main__":
    main()
