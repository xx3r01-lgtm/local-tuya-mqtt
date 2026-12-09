"""LAN discovery: frames are built by hand following the layout in Tuyeasie's TuyaLanScanner.kt.

These tests prove the decoder and probe follow that layout and that scanning collects every
device. They cannot prove behaviour on a real network or with real devices.
"""
import json
import socket
import struct
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import stubs  # noqa: E402

stubs.install()
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes  # noqa: E402
from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from tuya_mqtt import lan_discovery as L  # noqa: E402


def frame_55aa(info: dict | bytes, encrypt=True) -> bytes:
    body = info if isinstance(info, bytes) else json.dumps(info).encode()
    if encrypt:
        pad = 16 - len(body) % 16
        encryptor = Cipher(algorithms.AES(L.UDP_KEY), modes.ECB()).encryptor()
        body = encryptor.update(body + bytes([pad]) * pad) + encryptor.finalize()
    header = struct.pack(">IIII", 0x55AA, 0, 0x13, len(body) + 12)
    return header + b"\x00\x00\x00\x00" + body + b"\x00\x00\x00\x00" + struct.pack(">I", 0xAA55)


def frame_6699(info: dict, return_code=False, key=None) -> bytes:
    body = json.dumps(info).encode()
    if return_code:
        body = b"\x00\x00\x00\x00" + body
    iv = bytes(range(21, 33))
    header = struct.pack(">IHIII", 0x6699, 0, 1, 0x13, len(iv) + len(body) + 16)
    encrypted = AESGCM(key or L.UDP_KEY).encrypt(iv, body, header[4:18])
    return header + iv + encrypted + struct.pack(">I", 0x9966)


PLUG = {"ip": "192.168.1.50", "gwId": "bf1234567890abcdefxyz1", "active": 2, "ablilty": 0,
        "encrypt": True, "productKey": "keyabc123", "version": "3.3"}


def test_probe_frame_follows_the_documented_layout():
    frame = L.build_probe()
    payload = b'{"from":"app","ip":"255.255.255.255"}'
    assert len(frame) == 18 + 12 + len(payload) + 16 + 4
    prefix, reserved, seq, cmd, length = struct.unpack(">IHIII", frame[:18])
    assert (prefix, reserved, seq, cmd) == (0x6699, 0, 0, 0x25) and length == 12 + len(payload) + 16
    assert frame[18:30] == bytes(range(1, 13))                       # the fixed IV 1..12
    assert AESGCM(L.UDP_KEY).decrypt(frame[18:30], frame[30:-4], frame[4:18]) == payload
    assert struct.unpack(">I", frame[-4:])[0] == 0x9966


def test_decodes_both_broadcast_formats():
    for frame in (frame_55aa(PLUG), frame_55aa(PLUG, encrypt=False), frame_6699(PLUG), frame_6699(PLUG, return_code=True)):
        assert L.decode_broadcast(frame, "10.0.0.9") == {
            "id": "bf1234567890abcdefxyz1", "ip": "192.168.1.50", "version": "3.3", "product_key": "keyabc123"}


def test_missing_or_bad_ip_falls_back_to_the_sender_and_optional_fields_may_be_absent():
    bare = {"gwId": "dev1"}
    assert L.decode_broadcast(frame_6699(bare), "10.0.0.9") == {"id": "dev1", "ip": "10.0.0.9", "version": None, "product_key": None}
    assert L.decode_broadcast(frame_6699({**bare, "ip": "not-an-ip"}), "10.0.0.9")["ip"] == "10.0.0.9"
    assert L.decode_broadcast(frame_6699(bare), None) is None        # nowhere to take an address from


def test_rejects_anything_that_is_not_a_tuya_broadcast():
    good = frame_6699(PLUG)
    tampered = bytearray(good)
    tampered[40] ^= 0xFF                                             # breaks the GCM tag check
    wrong_key = frame_6699(PLUG, key=b"0" * 16)
    junk_55aa = struct.pack(">IIII", 0x55AA, 0, 0x13, 20) + b"\x00" * 4 + b"not whole blocks!!" + b"\x00" * 8
    cases = [b"", b"short", bytes(tampered), wrong_key, junk_55aa, b"\x00" * 64,
             frame_6699({"no": "gwId"}), frame_6699({"gwId": ""}), frame_6699({"gwId": 5}),
             frame_55aa(b'["a list"]'), frame_55aa(b"not json at all {{{")]
    for data in cases:
        assert L.decode_broadcast(data, "10.0.0.9") is None, data[:12]


def _listener():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    return sock


def test_scan_collects_every_device_and_keeps_listening_for_the_whole_time():
    first, second = _listener(), _listener()
    other = {**PLUG, "gwId": "dev-two", "ip": "192.168.1.7", "version": "3.5", "productKey": "keyxyz"}
    moved = {**PLUG, "ip": "192.168.1.51"}
    probes = []

    def talk():
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for data, target in ((frame_55aa(PLUG), first), (b"garbage", first), (frame_6699(other), second)):
            sender.sendto(data, target.getsockname())
            time.sleep(0.15)
        time.sleep(0.3)
        sender.sendto(frame_6699(moved), first.getsockname())          # a later broadcast: newer IP wins
        sender.close()

    thread = threading.Thread(target=talk)
    thread.start()
    started = time.monotonic()
    try:
        found = L.scan(1.5, listeners=[first, second], probe=lambda: probes.append(1), probe_interval=0.4)
    finally:
        thread.join()
        first.close(), second.close()
    assert time.monotonic() - started >= 1.4                         # does not stop at the first device
    assert [(d["id"], d["ip"], d["version"], d["product_key"]) for d in found] == [
        ("dev-two", "192.168.1.7", "3.5", "keyxyz"),                  # sorted by IP address, numerically
        ("bf1234567890abcdefxyz1", "192.168.1.51", "3.3", "keyabc123")]   # and the later, newer IP wins
    assert len(probes) >= 3                                          # the probe is repeated during the scan


def test_scan_with_no_answers_returns_an_empty_list():
    sock = _listener()
    try:
        assert L.scan(0.6, listeners=[sock], probe=lambda: None) == []
    finally:
        sock.close()


def test_open_listeners_skips_busy_ports_and_explains_when_none_can_be_bound():
    blocker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)       # no SO_REUSEADDR: the port is really taken
    blocker.bind(("", 0))
    busy = blocker.getsockname()[1]
    free = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    free.bind(("", 0))
    free_port = free.getsockname()[1]
    free.close()
    try:
        sockets = L.open_listeners((busy, free_port))
        assert [s.getsockname()[1] for s in sockets] == [free_port]
        [s.close() for s in sockets]
        try:
            L.open_listeners((busy,))
        except L.LanDiscoveryError as exc:
            assert "network_mode: host" in str(exc) and "6666" in str(exc)
        else:
            raise AssertionError("expected LanDiscoveryError")
    finally:
        blocker.close()


def test_interface_broadcasts_never_raises_and_returns_ipv4_addresses():
    import ipaddress
    for address in L.interface_broadcasts():
        assert isinstance(ipaddress.ip_address(address), ipaddress.IPv4Address)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
