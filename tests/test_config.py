import os
import sys
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "src"))

from tuya_mqtt.config import load_config, slug


def test_slug():
    assert slug("Office Plug!") == "office_plug"


def test_load_config(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("""
mqtt:\n  host: localhost\ndevices:\n  - name: Desk Plug\n    id: abc\n    address: 192.0.2.2\n    local_key: 1234567890123456\n    datapoints:\n      switch:\n        id: 1\n        type: bool\n""")
    config = load_config(p)
    assert config["devices"][0]["topic_name"] == "desk_plug"
    assert config["mqtt"]["port"] == 1883


def test_mqtt_environment_overrides(tmp_path, monkeypatch):
    p = tmp_path / "config.yml"
    p.write_text("mqtt:\n  host: yaml-broker\ndevices: []\n")
    monkeypatch.setenv("MQTT_HOST", "env-broker")
    monkeypatch.setenv("MQTT_USERNAME", "bridge-user")
    monkeypatch.setenv("MQTT_PASSWORD", "bridge-secret")
    config = load_config(p)
    assert config["mqtt"]["host"] == "env-broker"
    assert config["mqtt"]["username"] == "bridge-user"
    assert config["mqtt"]["password"] == "bridge-secret"


def test_datapoint_divisor_alias(tmp_path):
    p = tmp_path / "config.yml"
    p.write_text("""mqtt:\n  host: localhost\ndevices:\n  - name: Plug\n    id: abc\n    address: 192.0.2.2\n    local_key: 1234567890123456\n    datapoints:\n      voltage:\n        id: 20\n        type: float\n        divisor: 10\n        unit: V\n""")
    config = load_config(p)
    spec = config["devices"][0]["datapoints"]["voltage"]
    assert spec["scale"] == 10
    assert spec["unit"] == "V"


def test_individual_topics_off_by_default(tmp_path):
    p = tmp_path / "config.yml"
    p.write_text("mqtt:\n  host: localhost\ndevices: []\n")
    assert load_config(p)["mqtt"]["publish_individual_topics"] is False


def test_debug_flag(tmp_path, monkeypatch):
    p = tmp_path / "config.yml"
    p.write_text("debug: true\nmqtt:\n  host: localhost\ndevices: []\n")
    assert load_config(p)["debug"] is True
    monkeypatch.setenv("TUYA_DEBUG", "false")
    assert load_config(p)["debug"] is False


def test_enabled_and_offline_threshold_defaults():
    from tuya_mqtt.config import parse_config
    cfg = parse_config({"mqtt": {"host": "b", "offline_after_failures": 5}, "devices": [
        {"name": "a", "id": "1", "address": "1.1.1.1", "local_key": "k"},
        {"name": "b", "id": "2", "address": "1.1.1.2", "local_key": "k", "enabled": "false",
         "offline_after_failures": 1},
    ]})
    a, b = cfg["devices"]
    assert a["enabled"] is True and a["offline_after_failures"] == 5
    assert b["enabled"] is False and b["offline_after_failures"] == 1


def test_force_dps_come_from_the_final_datapoints():
    from tuya_mqtt.config import parse_config
    cfg = parse_config({"mqtt": {"host": "b"}, "devices": [{
        "name": "a", "id": "1", "address": "1.1.1.1", "local_key": "k",
        "datapoints": {"power": {"id": "19", "type": "int", "force": True},
                       "v": {"id": "20", "type": "int"}}}]})
    assert cfg["devices"][0]["force_dps"] == ["19"]


def test_rows_round_trip_and_validation():
    from tuya_mqtt.config import ConfigError, datapoints_to_rows, rows_to_datapoints
    original = {"power": {"id": "19", "type": "float", "divisor": 10, "unit": "W", "readonly": True,
                          "values": {"0": "off"}, "commands": {"off": 0}, "force": True},
                "switch": {"id": "1", "type": "bool"}}
    rows = datapoints_to_rows(original)
    assert rows[0]["divisor"] == 10 and rows[1]["divisor"] == ""
    assert rows_to_datapoints(rows) == original
    for bad in ([{"alias": "a", "id": "1", "type": "bool"}, {"alias": "a", "id": "2", "type": "bool"}],
                [{"alias": "a", "id": "x", "type": "bool"}],
                [{"alias": "a", "id": "1", "type": "float", "divisor": "0"}],
                [{"alias": "a b", "id": "1", "type": "bool"}],
                [{"alias": "a", "id": "1", "type": "nope"}]):
        try:
            rows_to_datapoints(bad)
        except ConfigError:
            continue
        raise AssertionError(f"expected ConfigError for {bad}")


def _tree(tmp: Path, main: str, files: dict | None = None) -> Path:
    os.environ.pop("TUYA_DEVICES_DIR", None)
    (tmp / "config.yml").write_text(main)
    for name, text in (files or {}).items():
        (tmp / "devices").mkdir(exist_ok=True)
        (tmp / "devices" / name).write_text(text)
    return tmp / "config.yml"


MAIN = """mqtt: {host: b}
devices:
  - {name: plug_a, id: A1, address: 1.1.1.1, local_key: k, version: 3.3, poll_interval: 99,
     datapoints: {old: {id: "9", type: int}}}
  - {name: plug_b, id: B2, address: 1.1.1.2, local_key: k, version: 3.3}
"""


def test_device_files_are_merged_by_id_and_win_over_inline_settings():
    from tuya_mqtt.config import load_config
    path = _tree(Path(tempfile.mkdtemp()), MAIN, {
        "anything.yml": "id: A1\npoll_interval: 5\ndatapoints: {sw: {id: '1', type: bool}}\n",
        "b.yaml": "id: B2\nenabled: false\n"})
    a, b = load_config(path)["devices"]
    assert a["poll_interval"] == 5 and list(a["datapoints"]) == ["sw"]   # file replaces the inline values
    assert b["enabled"] is False and b["datapoints"] == {}


def test_device_files_cannot_change_connection_details():
    from tuya_mqtt.config import load_config
    path = _tree(Path(tempfile.mkdtemp()), MAIN, {
        "a.yml": "id: A1\naddress: 6.6.6.6\nlocal_key: stolen\nname: other\nversion: 3.5\n"})
    a = load_config(path)["devices"][0]
    assert (a["address"], a["local_key"], a["name"], a["version"]) == ("1.1.1.1", "k", "plug_a", 3.3)


def test_bad_or_unmatched_device_files():
    from tuya_mqtt.config import ConfigError, load_config
    path = _tree(Path(tempfile.mkdtemp()), MAIN, {
        "noid.yml": "poll_interval: 1\n", "stranger.yml": "id: ZZZ\npoll_interval: 1\n",
        "plug_a.yml.bak": "id: A1\npoll_interval: 1\n", "plug_a.yml.example": "id: A1\npoll_interval: 1\n"})
    a, b = load_config(path)["devices"]
    assert a["poll_interval"] == 99                              # none of those files apply
    (path.parent / "devices" / "broken.yml").write_text("id: A1\ndatapoints: [oops\n")
    try:
        load_config(path)
    except ConfigError as exc:
        assert "broken.yml" in str(exc)
    else:
        raise AssertionError("expected ConfigError")


def test_signature_changes_with_config_or_device_files():
    from tuya_mqtt.config import config_signature
    path = _tree(Path(tempfile.mkdtemp()), MAIN)
    first = config_signature(path)
    assert config_signature(path.parent / "missing.yml") is None
    (path.parent / "devices").mkdir()
    (path.parent / "devices" / "a.yml").write_text("id: A1\n")
    second = config_signature(path)
    assert second != first
    (path.parent / "devices" / "a.yml").write_text("id: A1\npoll_interval: 3\n")
    assert config_signature(path) != second


def test_split_and_write_config_round_trip():
    from tuya_mqtt.config import CORE_KEYS, read_combined, split_config, write_config
    path = _tree(Path(tempfile.mkdtemp()), MAIN)
    combined = read_combined(path)
    main, extras = split_config(combined)
    assert all(set(d) <= set(CORE_KEYS) for d in main["devices"])
    assert extras == {"A1": {"poll_interval": 99, "datapoints": {"old": {"id": "9", "type": "int"}}}}
    write_config(path, combined)
    assert read_combined(path) == combined                       # nothing lost by splitting
    assert (path.parent / "devices" / "plug_a.yml").exists() and not (path.parent / "devices" / "plug_b.yml").exists()
    assert (path.parent / "config.yml.bak").exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_split_command_converts_an_existing_config(capsys=None):
    from tuya_mqtt import config as C
    path = _tree(Path(tempfile.mkdtemp()), MAIN)
    assert C.main(["split", "-c", str(path)]) == 0
    assert "datapoints" not in path.read_text() and "poll_interval" not in path.read_text()
    assert C.read_combined(path)["devices"][0]["poll_interval"] == 99
    bad = _tree(Path(tempfile.mkdtemp()), "mqtt: {}\ndevices: []\n")
    before = bad.read_text()
    assert C.main(["split", "-c", str(bad)]) == 1 and bad.read_text() == before   # invalid: untouched


def test_a_device_with_no_settings_left_has_its_file_set_aside():
    from tuya_mqtt.config import load_config, read_combined, write_config
    path = _tree(Path(tempfile.mkdtemp()), MAIN, {"plug_b.yml": "id: B2\nenabled: false\n"})
    data = read_combined(path)
    del data["devices"][1]["enabled"]                            # nothing left to store for plug_b
    write_config(path, data)
    assert not (path.parent / "devices" / "plug_b.yml").exists()
    assert (path.parent / "devices" / "plug_b.yml.bak").exists()
    assert load_config(path)["devices"][1]["enabled"] is True    # the old file no longer applies


def test_local_key_must_be_text_except_plain_whole_numbers():
    from tuya_mqtt.config import ConfigError, local_key_warnings, parse_config
    def device(key):
        return {"mqtt": {"host": "b"}, "devices": [{"name": "a", "id": "1", "address": "1.1.1.1", "local_key": key}]}
    for bad in (True, 1.5, ["x"], {"a": 1}):                           # what an unquoted value can turn into, unrecoverably
        try:
            parse_config(device(bad))
        except ConfigError as exc:
            assert "quotes" in str(exc) and "local_key" in str(exc)
        else:
            raise AssertionError(f"expected ConfigError for {bad!r}")
    assert parse_config(device("ab.cd.ef.gh.ij.k"))["devices"][0]["local_key"] == "ab.cd.ef.gh.ij.k"
    numeric = parse_config(device(1234567890123456))["devices"][0]       # an old config with an unquoted digits-only key
    assert numeric["local_key"] == "1234567890123456"
    messages = local_key_warnings([numeric])
    assert len(messages) == 1 and "without quotes" in messages[0] and "1234567890123456" not in messages[0]


def test_odd_key_lengths_are_reported_without_revealing_the_key():
    from tuya_mqtt.config import local_key_warnings
    devices = [{"name": "ok", "local_key": "ab.cd.ef.gh.ij.k"}, {"name": "cut", "local_key": "sec.ret"}]
    messages = local_key_warnings(devices)
    assert len(messages) == 1 and "cut" in messages[0] and "7 characters" in messages[0] and "sec.ret" not in messages[0]


def test_clean_local_key_accepts_every_printable_character():
    from tuya_mqtt.config import ConfigError, clean_local_key
    printable = "".join(chr(c) for c in range(0x21, 0x7F))
    assert clean_local_key(printable)[0] == printable
    assert clean_local_key("  a.b c.d  \n")[0] == "a.b c.d"          # outer whitespace only; an inner space is kept
    assert clean_local_key("0123456789abcdef")[1] == []
    assert len(clean_local_key("abc")[1]) == 1
    for bad in ("", "  ", "a\nb", "a\x00b", "a\u200bb", "a\u00a0b", "\u201cquoted\u201d", "caf\u00e9", None, 12):
        try:
            clean_local_key(bad)
        except ConfigError:
            continue
        raise AssertionError(f"expected ConfigError for {bad!r}")


def test_awkward_keys_survive_config_files_exactly():
    from tuya_mqtt.config import load_config, write_config
    keys = ["ab.cd.ef.gh.ij.k", "$<>;[]=&^|\\xyz!@", "#abcdefghijklmno", "1234567890123456", "yes", "a: b - c",
            "it's \"quoted\"", "12:30:45.678901", "{x}*&!%`~", ".lead", "trail."]
    for key in keys:
        path = _tree(Path(tempfile.mkdtemp()), "mqtt: {host: b}\ndevices: []\n")
        data = {"mqtt": {"host": "b"}, "devices": [{"name": "a", "id": "A1", "address": "1.1.1.1", "local_key": key}]}
        write_config(path, data)
        assert load_config(path)["devices"][0]["local_key"] == key, key


def test_validate_manual_device():
    from tuya_mqtt.config import ConfigError, validate_manual_device
    clean, warnings = validate_manual_device({"name": " Desk Lamp ", "id": "bf0123456789abcdef", "address": " 192.168.001.060".replace("001", "1").replace("060", "60"),
                                              "local_key": "ab.cd.ef.gh.ij.k", "version": "3.5", "product_id": " p1 "})
    assert clean == {"name": "Desk Lamp", "id": "bf0123456789abcdef", "address": "192.168.1.60",
                     "local_key": "ab.cd.ef.gh.ij.k", "version": 3.5, "product_id": "p1"} and warnings == []
    assert validate_manual_device({"name": "a", "id": "abcd1234", "address": "lamp.local", "local_key": "k" * 16})[0]["address"] == "lamp.local"
    assert validate_manual_device({"name": "a", "id": "abcd1234", "address": "::1", "local_key": "k" * 16})[0]["version"] == 3.3
    try:
        validate_manual_device({"name": "a", "id": "abcd1234", "address": "1.1.1.1", "local_key": "k" * 16, "version": "4.0"})
    except ConfigError as exc:
        assert "3.1" in str(exc)
    else:
        raise AssertionError("expected ConfigError")
