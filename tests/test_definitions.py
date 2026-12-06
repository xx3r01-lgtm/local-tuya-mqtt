"""Tests for tuya-local definition support. No network: downloads are replaced by a fake."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import stubs  # noqa: E402

stubs.install()

# Example definition in the tuya-local format (an energy plug using DPs 1, 4, 5, 6, 7, 2).
SAMPLE = """\
name: Energy monitoring smartplug
products:
  - id: 37mnhia3pojleqfh
    model: SP111-A
  - id: kOKEJBFoF9VNB5FR
entities:
  - entity: switch
    class: outlet
    dps:
      - id: 1
        type: boolean
        name: switch
  - entity: sensor
    category: diagnostic
    class: voltage
    dps:
      - id: 6
        name: sensor
        type: integer
        class: measurement
        unit: V
        mapping:
          - scale: 10
  - entity: sensor
    class: current
    dps:
      - id: 4
        name: sensor
        type: integer
        unit: mA
  - entity: sensor
    class: power
    dps:
      - id: 5
        name: sensor
        type: integer
        unit: W
        force: true
        mapping:
          - scale: 10
  - entity: binary_sensor
    name: Overcurrent alarm
    dps:
      - id: 7
        type: boolean
        optional: true
        name: available
        mapping:
          - dps_val: null
            value: false
      - id: 7
        type: boolean
        name: sensor
        optional: true
  - entity: select
    name: Mode
    dps:
      - id: 3
        type: string
        name: option
        optional: true
        mapping:
          - dps_val: a
            value: Auto
          - dps_val: m
            value: Manual
  - entity: time
    category: config
    translation_key: timer
    dps:
      - id: 2
        type: integer
        name: second
        optional: true
"""

# Test fixture shaped like a plug that reports voltage/current/power on DPs 20/18/19.
OTHER = """\
name: Fixture plug with 18/19/20
products:
  - id: fixtureproduct0001
entities:
  - entity: switch
    dps:
      - {id: 1, type: boolean, name: switch}
  - entity: sensor
    class: voltage
    dps:
      - id: 20
        name: sensor
        type: integer
        unit: V
        mapping:
          - scale: 10
  - entity: sensor
    class: current
    dps:
      - {id: 18, name: sensor, type: integer, unit: mA}
  - entity: sensor
    class: power
    dps:
      - id: 19
        name: sensor
        type: integer
        unit: W
        mapping:
          - scale: 10
"""

GITHUB_URL = ("https://github.com/make-all/tuya-local/blob/main/"
              "custom_components/tuya_local/devices/plug.yaml")


def setup_env() -> Path:
    root = Path(tempfile.mkdtemp())
    os.environ["TUYA_DEFINITIONS_DIR"] = str(root / "definitions")
    return root


def put(name: str, text: str) -> None:
    from tuya_mqtt import definitions
    folder = definitions.definitions_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")


def fake_download(monkey: dict):
    """Replace definitions._download; returns a restore function."""
    from tuya_mqtt import definitions
    original = definitions._download
    definitions._download = lambda url: monkey["handler"](url)
    return lambda: setattr(definitions, "_download", original)


def raises(exc_type, fn, *args):
    try:
        fn(*args)
    except exc_type as exc:
        return exc
    raise AssertionError(f"expected {exc_type.__name__}")


def test_flatten_translates_sample():
    from tuya_mqtt import definitions
    import yaml
    flat = definitions.flatten(yaml.safe_load(SAMPLE))
    dps = flat["datapoints"]
    assert dps["switch"] == {"id": "1", "type": "bool"}
    assert dps["voltage"] == {"id": "6", "type": "float", "divisor": 10, "unit": "V", "readonly": True}
    assert dps["current"]["unit"] == "mA" and dps["current"]["type"] == "int"
    assert dps["power"]["divisor"] == 10 and dps["power"]["force"] is True
    assert "overcurrent_alarm" in dps and dps["overcurrent_alarm"]["id"] == "7"
    assert "available" not in dps and "overcurrent_alarm_available" not in dps
    assert dps["mode"]["values"] == {"a": "Auto", "m": "Manual"}
    assert dps["mode"]["commands"] == {"Auto": "a", "Manual": "m"}
    assert dps["timer_second"]["id"] == "2"
    assert flat["force_dps"] == ["5"]


def test_index_lookup_and_listing():
    from tuya_mqtt import definitions
    setup_env()
    assert definitions.status() == {"available": False, "count": 0}
    put("plug.yaml", SAMPLE)
    put("other.yaml", OTHER)
    assert definitions.find_files(["37mnhia3pojleqfh"]) == ["plug.yaml"]
    assert definitions.find_files(["nope"]) == []
    assert definitions.status()["count"] == 2
    assert [f["file"] for f in definitions.list_files()] == ["other.yaml", "plug.yaml"]
    put("third.yaml", OTHER.replace("fixtureproduct0001", "thirdproduct"))  # picked up without a rebuild call
    assert definitions.find_files(["thirdproduct"]) == ["third.yaml"]


def test_suggest_ranks_by_required_dps():
    from tuya_mqtt import definitions
    setup_env()
    put("plug.yaml", SAMPLE)
    put("other.yaml", OTHER)
    ranked = definitions.suggest(["1", "9", "18", "19", "20", "21", "22", "23", "24", "25", "26"])
    assert ranked and ranked[0]["file"] == "other.yaml"
    assert all(r["file"] != "plug.yaml" for r in ranked)  # DPs 4, 5, 6 are required but absent
    assert definitions.suggest([]) == []


def test_config_uses_definition_by_product_id_and_user_overrides_win():
    from tuya_mqtt.config import load_config
    root = setup_env()
    put("plug.yaml", SAMPLE)
    put("other.yaml", OTHER)
    cfg = root / "config.yml"
    cfg.write_text("""mqtt: {host: broker}
devices:
  - {name: plug_a, id: a, address: 1.1.1.1, local_key: k, product_id: 37mnhia3pojleqfh}
  - {name: plug_b, id: b, address: 1.1.1.2, local_key: k, product_id: fixtureproduct0001,
     datapoints: {voltage: {id: "99", type: int}}}
  - {name: plug_c, id: c, address: 1.1.1.3, local_key: k, product_id: 37mnhia3pojleqfh,
     datapoints: {mine: {id: "1", type: bool}}}
  - {name: plug_d, id: d, address: 1.1.1.4, local_key: k, definition: other}
  - {name: plug_e, id: e, address: 1.1.1.5, local_key: k, product_id: 37mnhia3pojleqfh, definition: none}
""")
    devices = {d["name"]: d for d in load_config(cfg)["devices"]}
    a = devices["plug_a"]
    assert a["definition_file"] == "plug.yaml" and a["force_dps"] == ["5"]
    assert a["datapoints"]["voltage"]["scale"] == 10        # divisor became scale
    assert devices["plug_b"]["datapoints"]["voltage"]["id"] == "99"   # user wins, definition not merged in
    assert "definition_file" not in devices["plug_c"] and list(devices["plug_c"]["datapoints"]) == ["mine"]
    assert devices["plug_d"]["datapoints"]["current"]["id"] == "18"   # explicit file, .yaml added
    assert devices["plug_e"]["datapoints"] == {}


def test_missing_definitions_do_not_break_config():
    from tuya_mqtt.config import load_config
    root = setup_env()
    cfg = root / "config.yml"
    cfg.write_text("mqtt: {host: b}\ndevices:\n  - {name: x, id: a, address: 1.1.1.1, local_key: k, product_id: p, definition: missing.yaml}\n")
    assert load_config(cfg)["devices"][0]["datapoints"] == {}


def test_github_raw_url():
    from tuya_mqtt import definitions
    raw = "https://raw.githubusercontent.com/make-all/tuya-local/main/custom_components/tuya_local/devices/plug.yaml"
    assert definitions.github_raw_url(GITHUB_URL) == raw
    assert definitions.github_raw_url(raw) == raw
    assert definitions.github_raw_url(GITHUB_URL.replace("/blob/", "/raw/")) == raw
    for bad in ("http://github.com/a/b/blob/main/x.yaml",           # not https
                "https://example.com/a/b/blob/main/x.yaml",          # other host
                "https://github.com/a/b/tree/main/devices",          # a folder, not a file
                "https://github.com/a/b/blob/main/readme.md",        # not yaml
                "https://github.com/a/b",                            # incomplete
                "https://github.com.evil.example/a/b/blob/main/x.yaml",
                ""):
        raises(definitions.DefinitionError, definitions.github_raw_url, bad)


def test_fetch_stores_only_that_file_and_records_source():
    from tuya_mqtt import definitions
    setup_env()
    seen = []
    restore = fake_download({"handler": lambda url: seen.append(url) or SAMPLE.encode()})
    try:
        info = definitions.fetch_definition(GITHUB_URL)
    finally:
        restore()
    assert seen == ["https://raw.githubusercontent.com/make-all/tuya-local/main/custom_components/tuya_local/devices/plug.yaml"]
    assert info["file"] == "plug.yaml" and info["datapoints"] == 7 and "37mnhia3pojleqfh" in info["products"]
    assert sorted(p.name for p in definitions.definitions_dir().iterdir()) == ["plug.yaml"]
    assert definitions.find_files(["37mnhia3pojleqfh"]) == ["plug.yaml"]
    assert definitions.list_files()[0]["source"] == seen[0]
    assert definitions.preview("plug.yaml")["datapoints"]["voltage"]["divisor"] == 10


def test_fetch_rejects_bad_content_and_keeps_existing_files():
    from tuya_mqtt import definitions
    setup_env()
    put("plug.yaml", SAMPLE)
    cases = {
        "not yaml": b"a: [unclosed",
        "not a definition": b"hello: world\n",
        "no datapoints": b"name: x\nentities:\n  - entity: sensor\n    dps: []\n",
        "binary": b"\xff\xfe\x00",
    }
    for label, body in cases.items():
        restore = fake_download({"handler": lambda url, body=body: body})
        try:
            raises(definitions.DefinitionError, definitions.fetch_definition, GITHUB_URL.replace("plug", label.replace(" ", "")))
        finally:
            restore()
    def boom(url):
        raise definitions.DefinitionError("GitHub returned 404")
    restore = fake_download({"handler": boom})
    try:
        raises(definitions.DefinitionError, definitions.fetch_definition, GITHUB_URL)
    finally:
        restore()
    assert [f["file"] for f in definitions.list_files()] == ["plug.yaml"]
    assert (definitions.definitions_dir() / "plug.yaml").read_text() == SAMPLE


def test_names_are_sanitised():
    from tuya_mqtt import definitions
    assert definitions._safe_name("../../etc/passwd") is None
    assert definitions._safe_name(".hidden") is None
    assert definitions._safe_name("plug") == "plug.yaml"
    raises(definitions.DefinitionError, definitions.preview, "../x")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
