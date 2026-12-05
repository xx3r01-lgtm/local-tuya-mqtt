from pathlib import Path
import sys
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
