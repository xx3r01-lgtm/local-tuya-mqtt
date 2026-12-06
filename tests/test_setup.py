"""Setup UI endpoints, called directly (no web server or Tuya account needed)."""
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(tempfile.mkdtemp())
os.environ["TUYA_CONFIG"] = str(ROOT / "config.yml")
os.environ["TUYA_AUTH_FILE"] = str(ROOT / "auth.json")
os.environ["TUYA_DEFINITIONS_DIR"] = str(ROOT / "definitions")
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import stubs  # noqa: E402

stubs.install()
import yaml  # noqa: E402
from tuya_mqtt.config import CORE_KEYS, read_combined  # noqa: E402
from test_definitions import GITHUB_URL, OTHER, SAMPLE, fake_download, put  # noqa: E402

import tuya_mqtt.setup as S  # noqa: E402
from tuya_mqtt import definitions, runtime  # noqa: E402

CONFIG = """\
mqtt: {host: broker}
debug: true
devices:
  - {name: plug_a, id: a, address: 1.1.1.1, local_key: k, version: 3.3, product_id: 37mnhia3pojleqfh}
  - {name: plug_b, id: b, address: 1.1.1.2, local_key: k, version: 3.3,
     datapoints: {switch: {id: "1", type: bool}}}
"""


def fresh():
    for p in (ROOT / "config.yml", ROOT / "config.yml.bak"):
        p.unlink(missing_ok=True)
    (ROOT / "config.yml").write_text(CONFIG)
    import shutil
    shutil.rmtree(ROOT / "definitions", ignore_errors=True)
    shutil.rmtree(ROOT / "devices", ignore_errors=True)
    put("plug.yaml", SAMPLE)
    put("other.yaml", OTHER)
    runtime._devices.clear()
    runtime.set_bridge(None)


def cfg():
    """The configuration as the bridge sees it: config.yml plus each device's own file."""
    return read_combined(ROOT / "config.yml")


def raw_main():
    return yaml.safe_load((ROOT / "config.yml").read_text())


def device_file(name):
    return yaml.safe_load((ROOT / "devices" / name).read_text())


def fails(fn, *args, status=None):
    try:
        fn(*args)
    except S.HTTPException as exc:
        assert status is None or exc.status_code == status, exc.status_code
        return exc.detail
    raise AssertionError("expected HTTPException")


def test_configured_list_shows_definition_source_and_live_status():
    fresh()
    runtime.update("plug_a", online=True, failures=0, updated_at="2026-12-05T10:00:00+00:00")
    devices = {d["id"]: d for d in S.configured_devices()["devices"]}
    a, b = devices["a"], devices["b"]
    assert a["definition"] == "plug.yaml" and a["explicit"] is False and a["datapoints"] == 7 and a["online"] is True
    assert b["explicit"] is True and b["datapoints"] == 1 and b["online"] is None and a["enabled"] and b["enabled"]


def test_disable_and_enable_keep_the_device_and_write_a_backup():
    fresh()
    S.configured_enabled(S.EnabledRequest(id="a", enabled=False))
    assert cfg()["devices"][0]["enabled"] is False
    assert len(cfg()["devices"]) == 2 and (ROOT / "config.yml.bak").exists()
    assert yaml.safe_load((ROOT / "config.yml.bak").read_text())["devices"][0].get("enabled") is None
    assert oct((ROOT / "config.yml.bak").stat().st_mode & 0o777) == "0o600"
    assert S.configured_devices()["devices"][0]["enabled"] is False
    S.configured_enabled(S.EnabledRequest(id="a", enabled=True))
    assert S.configured_devices()["devices"][0]["enabled"] is True
    fails(S.configured_enabled, S.EnabledRequest(id="zzz", enabled=True), status=404)


def test_remove_deletes_entry_keeps_others_and_clears_broker_topics():
    fresh()
    cleared = []
    runtime.set_bridge(types.SimpleNamespace(clear_topics=lambda name, aliases: cleared.append((name, aliases))))
    runtime.update("plug_a", online=True)
    result = S.configured_remove(S.DeviceRef(id="a"))
    assert result == {"removed": True, "topics_cleared": True}
    assert [d["id"] for d in cfg()["devices"]] == ["b"] and cfg()["debug"] is True
    assert cleared[0][0] == "plug_a" and "voltage" in cleared[0][1]   # aliases come from its definition
    assert runtime.snapshot("plug_a") == {}
    assert (ROOT / "config.yml.bak").exists()
    runtime.set_bridge(None)
    assert S.configured_remove(S.DeviceRef(id="b"))["topics_cleared"] is False   # config still saved
    assert cfg()["devices"] == []


def test_editor_lists_rows_live_values_and_suggestions():
    fresh()
    runtime.update("plug_a", dps={"1": True, "18": 5, "19": 100, "20": 2400}, online=True)
    info = S.device_datapoints(S.DeviceRef(id="a"))
    assert info["definition"] == "plug.yaml" and info["explicit"] is False
    assert {r["alias"] for r in info["rows"]} >= {"voltage", "current", "power"}
    assert info["live"]["dps"]["20"] == 2400
    assert info["suggestions"][0]["file"] == "other.yaml"             # DPs 1/18/19/20 fit the other file
    assert {f["file"] for f in info["files"]} == {"plug.yaml", "other.yaml"}
    assert S.live_values("a")["dps"]["19"] == 100


def test_editor_save_validates_and_writes_explicit_datapoints():
    fresh()
    rows = S.definitions_preview(S.PreviewRequest(file="other.yaml"))["rows"]
    rows[2]["unit"] = "A"
    rows[2]["divisor"] = "1000"
    assert S.device_datapoints_save(S.RowsRequest(id="a", rows=rows))["count"] == 4
    saved = {d["id"]: d for d in cfg()["devices"]}["a"]["datapoints"]
    assert saved["current"] == {"id": "18", "type": "int", "divisor": 1000, "unit": "A", "readonly": True}
    assert S.configured_devices()["devices"][0]["explicit"] is True
    before = (ROOT / "config.yml").read_text()
    bad_rows = [
        [{"alias": "x", "id": "1", "type": "bool"}, {"alias": "x", "id": "2", "type": "bool"}],   # duplicate alias
        [{"alias": "x", "id": "abc", "type": "bool"}],                                              # DP not a number
        [{"alias": "x", "id": "1", "type": "float", "divisor": "0"}],                               # zero divisor
        [{"alias": "bad alias!", "id": "1", "type": "bool"}],
        [{"alias": "x", "id": "1", "type": "weird"}],
        [{"alias": "", "id": "1", "type": "bool"}],
    ]
    for rows in bad_rows:
        fails(S.device_datapoints_save, S.RowsRequest(id="a", rows=rows), status=400)
    assert (ROOT / "config.yml").read_text() == before                # nothing written on any rejection


def test_editor_keeps_values_commands_and_force_it_cannot_show():
    fresh()
    S.device_datapoints_save(S.RowsRequest(
        id="a", rows=[r for r in S.definitions_preview(S.PreviewRequest(file="plug.yaml"))["rows"]]))
    saved = {d["id"]: d for d in cfg()["devices"]}["a"]["datapoints"]
    assert saved["mode"]["values"] == {"a": "Auto", "m": "Manual"} and saved["mode"]["commands"]["Auto"] == "a"
    assert saved["power"]["force"] is True
    parsed = S._parsed_devices(S._read_for_edit())["a"]
    assert parsed["force_dps"] == ["5"]


def test_reset_and_use_definition():
    fresh()
    S.device_datapoints_reset(S.DeviceRef(id="b"))
    assert {d["id"]: d for d in cfg()["devices"]}["b"]["datapoints"] == {}
    S.device_use_definition(S.UseDefinition(id="b", file="other.yaml"))
    b = {d["id"]: d for d in cfg()["devices"]}["b"]
    assert b["definition"] == "other.yaml" and b["datapoints"] == {}
    assert S.configured_devices()["devices"][1]["datapoints"] == 4
    fails(S.device_use_definition, S.UseDefinition(id="b", file="never-fetched.yaml"), status=400)


def test_fetch_endpoint_returns_preview_rows():
    fresh()
    restore = fake_download({"handler": lambda url: SAMPLE.replace("37mnhia3pojleqfh", "newproduct").encode()})
    try:
        result = S.definitions_fetch(S.FetchRequest(url=GITHUB_URL.replace("plug", "fresh")))
    finally:
        restore()
    assert result["file"] == "fresh.yaml" and any(r["alias"] == "voltage" for r in result["rows"])
    assert definitions.find_files(["newproduct"]) == ["fresh.yaml"]
    detail = fails(S.definitions_fetch, S.FetchRequest(url="https://example.com/x.yaml"), status=400)
    assert "github" in detail.lower()


def test_save_with_definition_url_fetches_before_writing_and_links_the_device():
    fresh()
    S._state["devices"] = [{"id": "c", "name": "Plug C", "local_key": "kc", "ip": "1.1.1.3",
                            "version": 3.3, "product_id": "newproduct"}]
    before = (ROOT / "config.yml").read_text()
    def refuse(url):
        raise definitions.DefinitionError("GitHub returned 404")
    restore = fake_download({"handler": refuse})
    try:
        detail = fails(S.save_config, S.SaveDevices(device_ids=["c"], definition_urls={"c": GITHUB_URL}), status=400)
    finally:
        restore()
    assert "Plug C" in detail and "404" in detail
    assert (ROOT / "config.yml").read_text() == before                # a bad address saves nothing
    restore = fake_download({"handler": lambda url: SAMPLE.encode()})
    try:
        result = S.save_config(S.SaveDevices(device_ids=["c"], definition_urls={"c": GITHUB_URL}))
    finally:
        restore()
    entry = {d["id"]: d for d in cfg()["devices"]}["c"]
    assert entry["definition"] == "plug.yaml" and entry["datapoints"] == {} and entry["product_id"] == "newproduct"
    assert result["total"] == 3 and result["notes"] == []
    assert [d["id"] for d in cfg()["devices"]] == ["a", "b", "c"]    # existing devices kept


def test_save_note_when_explicit_datapoints_override_a_new_definition():
    fresh()
    S._state["devices"] = [{"id": "b", "name": "b", "local_key": "k", "ip": "1.1.1.2", "version": 3.3}]
    restore = fake_download({"handler": lambda url: SAMPLE.encode()})
    try:
        result = S.save_config(S.SaveDevices(device_ids=["b"], definition_urls={"b": GITHUB_URL}))
    finally:
        restore()
    assert len(result["notes"]) == 1 and "take priority" in result["notes"][0]


def test_ui_writes_only_connection_details_to_config_yml_and_settings_to_device_files():
    fresh()   # legacy layout: plug_b has its datapoints inline in config.yml
    S.configured_enabled(S.EnabledRequest(id="a", enabled=False))
    main = raw_main()
    for device in main["devices"]:
        assert set(device) <= set(CORE_KEYS), device                  # nothing but connection details
    assert [d["name"] for d in main["devices"]] == ["plug_a", "plug_b"] and main["debug"] is True
    assert device_file("plug_a.yml") == {"id": "a", "enabled": False}
    assert device_file("plug_b.yml")["datapoints"] == {"switch": {"id": "1", "type": "bool"}}  # migrated
    assert device_file("plug_b.yml")["id"] == "b" and "local_key" not in device_file("plug_b.yml")
    assert cfg()["devices"][1]["datapoints"]["switch"]["id"] == "1"   # the bridge sees the same thing


def test_editor_save_goes_to_the_device_file():
    fresh()
    rows = S.definitions_preview(S.PreviewRequest(file="other.yaml"))["rows"]
    S.device_datapoints_save(S.RowsRequest(id="a", rows=rows))
    assert "datapoints" not in raw_main()["devices"][0]
    assert set(device_file("plug_a.yml")["datapoints"]) == {"switch", "voltage", "current", "power"}
    assert (ROOT / "config.yml.bak").exists()
    first = (ROOT / "devices" / "plug_a.yml").read_text()
    assert first.startswith("# Settings for plug_a")
    rows[0]["alias"] = "relay"
    S.device_datapoints_save(S.RowsRequest(id="a", rows=rows))
    assert (ROOT / "devices" / "plug_a.yml.bak").read_text() == first    # the replaced file is kept
    assert "relay" in device_file("plug_a.yml")["datapoints"]
    info = S.device_datapoints(S.DeviceRef(id="a"))
    assert info["file"] == "devices/plug_a.yml" and info["explicit"] is True


def test_new_device_gets_a_settings_file_and_existing_ones_are_kept():
    fresh()
    S._state["devices"] = [{"id": "c", "name": "Plug C", "local_key": "kc", "ip": "1.1.1.3",
                            "version": 3.3, "product_id": "newproduct"}]
    restore = fake_download({"handler": lambda url: SAMPLE.encode()})
    try:
        S.save_config(S.SaveDevices(device_ids=["c"], definition_urls={"c": GITHUB_URL}))
    finally:
        restore()
    main = raw_main()
    assert [set(d) <= set(CORE_KEYS) for d in main["devices"]] == [True, True, True]
    assert main["devices"][2] == {"name": "Plug C", "id": "c", "address": "1.1.1.3", "local_key": "kc",
                                  "version": 3.3, "product_id": "newproduct"}
    assert device_file("plug_c.yml") == {"id": "c", "poll_interval": 10, "datapoints": {}, "definition": "plug.yaml"}
    assert device_file("plug_b.yml")["datapoints"]["switch"]["id"] == "1"


def test_enabling_again_keeps_the_device_file_with_the_new_value():
    fresh()
    S.configured_enabled(S.EnabledRequest(id="a", enabled=False))
    assert (ROOT / "devices" / "plug_a.yml").exists()
    S.configured_enabled(S.EnabledRequest(id="a", enabled=True))
    assert device_file("plug_a.yml") == {"id": "a", "enabled": True}


def test_remove_sets_the_device_file_aside_and_does_not_touch_others():
    fresh()
    S.configured_enabled(S.EnabledRequest(id="a", enabled=False))
    S.configured_remove(S.DeviceRef(id="a"))
    assert not (ROOT / "devices" / "plug_a.yml").exists() and (ROOT / "devices" / "plug_a.yml.bak").exists()
    assert (ROOT / "devices" / "plug_b.yml").exists() and [d["id"] for d in cfg()["devices"]] == ["b"]
    # re-adding the same device must not silently bring the old settings back
    S._state["devices"] = [{"id": "a", "name": "plug_a", "local_key": "k", "ip": "1.1.1.1", "version": 3.3}]
    S.save_config(S.SaveDevices(device_ids=["a"]))
    assert device_file("plug_a.yml") == {"id": "a", "poll_interval": 10, "datapoints": {}}


def test_a_device_file_is_found_by_id_even_after_renaming_it_or_the_device():
    fresh()
    S.configured_enabled(S.EnabledRequest(id="b", enabled=False))
    (ROOT / "devices" / "plug_b.yml").rename(ROOT / "devices" / "whatever.yaml")
    assert cfg()["devices"][1]["enabled"] is False and cfg()["devices"][1]["datapoints"]
    S.device_datapoints_save(S.RowsRequest(id="b", rows=[{"alias": "sw", "id": "1", "type": "bool"}]))
    assert not (ROOT / "devices" / "plug_b.yml").exists()           # the renamed file was updated in place
    assert list(device_file("whatever.yaml")["datapoints"]) == ["sw"]


def test_a_new_device_never_overwrites_another_devices_file():
    fresh()
    (ROOT / "devices").mkdir()
    (ROOT / "devices" / "plug_c.yml").write_text("id: someone-else\npoll_interval: 99\n")
    S._state["devices"] = [{"id": "c1", "name": "plug_c", "local_key": "k", "ip": "1.1.1.9", "version": 3.3}]
    S.save_config(S.SaveDevices(device_ids=["c1"]))
    assert device_file("plug_c.yml") == {"id": "someone-else", "poll_interval": 99}
    assert device_file("plug_c-c1.yml")["id"] == "c1"


def test_an_unwritable_or_broken_device_file_stops_the_save_cleanly():
    fresh()
    S.configured_enabled(S.EnabledRequest(id="b", enabled=True))
    (ROOT / "devices" / "plug_b.yml").write_text("id: b\ndatapoints: [unclosed\n")
    before = (ROOT / "config.yml").read_text()
    detail = fails(S.configured_enabled, S.EnabledRequest(id="a", enabled=False), status=400)
    assert "plug_b.yml" in detail
    assert (ROOT / "config.yml").read_text() == before


def test_table_heading_no_longer_says_editable():
    assert "(editable)" not in S.HTML and "<th>LAN IP</th>" in S.HTML


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
