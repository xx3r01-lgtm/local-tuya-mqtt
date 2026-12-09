"""Bridge health, availability and diagnostics. No broker or Tuya device needed."""
import json
import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import stubs  # noqa: E402

stubs.install()

CONFIG = """\
mqtt: {host: broker, offline_after_failures: 3}
devices:
  - {name: plug_a, id: a, address: 1.1.1.1, local_key: k, version: 3.3,
     datapoints: {switch: {id: "1", type: bool}, power: {id: "19", type: float, divisor: 10, unit: W}}}
  - {name: plug_b, id: b, address: 1.1.1.2, local_key: k, version: 3.3, enabled: false}
  - {name: plug_c, id: c, address: 1.1.1.3, local_key: k, version: 3.3, offline_after_failures: 1}
"""


class FakeClient:
    def __init__(self):
        self.published = []
        self.connected = False

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload.decode() if isinstance(payload, bytes) else payload, retain))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=None: None)

    def connect(self, *a, **k):
        self.connected = True

    def loop_start(self): pass
    def loop_stop(self): pass
    def disconnect(self): pass
    def subscribe(self, *a, **k): pass


def make_bridge():
    import tinytuya
    tinytuya.OutletDevice = lambda **k: types.SimpleNamespace(set_socketTimeout=lambda t: None)
    from tuya_mqtt.bridge import TuyaMqttBridge
    path = Path(tempfile.mkdtemp()) / "config.yml"
    path.write_text(CONFIG)
    bridge = TuyaMqttBridge(str(path))
    bridge.client = FakeClient()
    return bridge, bridge.client


def sent(client, topic):
    return [(p, r) for t, p, r in client.published if t == topic]


def test_offline_only_after_consecutive_failures_then_back_online():
    bridge, client = make_bridge()
    a = bridge.devices[0]
    for _ in range(2):
        bridge._record_failure(a, "timed out")
    assert sent(client, "tuya/plug_a/availability") == []          # still within the allowed failures
    bridge._record_failure(a, "timed out")
    assert sent(client, "tuya/plug_a/availability") == [("offline", True)]
    bridge._record_failure(a, "timed out")
    assert len(sent(client, "tuya/plug_a/availability")) == 1      # no repeat while it stays offline
    bridge._record_success(a)
    assert sent(client, "tuya/plug_a/availability")[-1] == ("online", True)
    bridge._record_success(a)
    assert len(sent(client, "tuya/plug_a/availability")) == 2      # only changes are published
    diag = json.loads(sent(client, "tuya/plug_a/diagnostics")[-1][0])
    assert diag["online"] is True and diag["failures"] == 0 and diag["last_error"] is None
    assert diag["address"] == "1.1.1.1" and diag["last_seen"]


def test_a_single_failure_does_not_flip_a_working_device():
    bridge, client = make_bridge()
    a = bridge.devices[0]
    bridge._record_success(a)
    bridge._record_failure(a, "blip")
    bridge._record_success(a)
    assert [p for p, _ in sent(client, "tuya/plug_a/availability")] == ["online"]


def test_per_device_threshold_and_diagnostics_content():
    bridge, client = make_bridge()
    c = bridge.devices[2]                                           # offline_after_failures: 1
    bridge._record_failure(c, "refused")
    assert sent(client, "tuya/plug_c/availability") == [("offline", True)]
    diag = json.loads(sent(client, "tuya/plug_c/diagnostics")[-1][0])
    assert diag["online"] is False and diag["failures"] == 1 and diag["last_error"] == "refused"


def test_state_publish_has_no_availability_and_updates_live_store():
    from tuya_mqtt import runtime
    bridge, client = make_bridge()
    bridge._publish_state(bridge.devices[0], {"dps": {"1": True, "19": 312}})
    assert sent(client, "tuya/plug_a/availability") == []
    state = json.loads(sent(client, "tuya/plug_a/state")[-1][0])
    assert state["values"] == {"switch": True, "power": 31.2} and "dps" not in state
    live = runtime.snapshot("plug_a")
    assert live["dps"] == {"1": True, "19": 312} and live["values"]["power"] == 31.2


def test_run_marks_disabled_offline_and_everything_offline_on_stop():
    from tuya_mqtt import runtime
    bridge, client = make_bridge()
    assert [d["name"] for d in bridge.active] == ["plug_a", "plug_c"]
    bridge._record_success(bridge.devices[0])
    client.published.clear()
    bridge.stop_event.set()                                         # run() starts, skips the loop, shuts down
    bridge.run()
    topics = {(t, p) for t, p, _ in client.published}
    assert ("tuya/plug_b/availability", "offline") in topics         # disabled device is reported offline
    assert ("tuya/plug_a/availability", "offline") in topics         # stop must not leave devices online
    assert ("tuya/plug_c/availability", "offline") in topics
    assert ("tuya/bridge/availability", "offline") in topics
    assert runtime.snapshot("plug_a")["online"] is False
    assert runtime._bridge is None


def test_start_warns_once_about_unusual_key_lengths_without_printing_the_key():
    import logging
    bridge, client = make_bridge()                                  # the fixture keys are 1 character long
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger("tuya_mqtt").addHandler(handler)
    try:
        bridge.stop_event.set()
        bridge.run()
    finally:
        logging.getLogger("tuya_mqtt").removeHandler(handler)
    warned = [r.getMessage() for r in records if "local_key" in r.getMessage()]
    assert len(warned) == 2 and all("1 characters" in m for m in warned)      # plug_a and plug_c (plug_b is disabled)
    assert not any("k" == m.split()[-1] for m in warned)


def test_clear_topics_publishes_empty_retained_messages():
    bridge, client = make_bridge()
    bridge.clear_topics("plug_a", ["switch", "power"])
    cleared = {t for t, p, r in client.published if p == "" and r is True}
    assert cleared == {f"tuya/plug_a/{x}" for x in ("state", "raw", "availability", "diagnostics",
                                                      "state/switch", "state/power")}


def test_known_availability_is_republished_after_broker_reconnect():
    bridge, client = make_bridge()
    bridge._record_success(bridge.devices[0])
    client.published.clear()
    bridge._on_connect(client, None, None, types.SimpleNamespace(is_failure=False), None)
    assert ("tuya/plug_a/availability", "online") in {(t, p) for t, p, _ in client.published}
    assert not sent(client, "tuya/plug_c/availability")             # never polled: nothing to claim


def test_readonly_datapoints_refuse_commands():
    bridge, client = make_bridge()
    bridge.devices[0]["datapoints"]["power"]["readonly"] = True
    calls = []
    bridge._tuya["plug_a"] = types.SimpleNamespace(set_value=lambda dp, v: calls.append((dp, v)) or "ok")
    bridge.commands.put(("plug_a", "", {"power": 5, "switch": True}))
    bridge._handle_commands()
    assert calls == [(1, True)]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
