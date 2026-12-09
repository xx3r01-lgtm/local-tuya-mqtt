"""Find Tuya devices on the local network.

A port of the discovery in Tuyeasie's TuyaLanScanner (Android app). Like that scanner it

* listens on UDP 6666, 6667 and 7000 for the broadcasts Tuya devices send,
* actively asks devices to announce themselves by sending an encrypted probe
  (the newer 0x6699 / AES-GCM frame) to port 7000 every two seconds, and
* decodes both broadcast formats: 0x55AA (AES-ECB, or plain JSON) and 0x6699 (AES-GCM),
  with the well-known Tuya discovery key, MD5("yGAdlopoPVldABfn").

Tuyeasie stops as soon as one particular device ID answers. This version keeps
listening for the whole scan time and returns every device that answered.

Discovery gives a device's ID, IP address, protocol version and product key. It
cannot give the local key; that comes from the Tuya account or is typed in.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import logging
import select
import socket
import struct
import threading
import time
from typing import Callable, Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

LOG = logging.getLogger("tuya_mqtt.lan")

UDP_KEY = hashlib.md5(b"yGAdlopoPVldABfn").digest()
LISTEN_PORTS = (6666, 6667, 7000)
PROBE_PORT = 7000
PROBE_INTERVAL = 2.0
_PREFIX_55AA = 0x000055AA
_PREFIX_6699 = 0x00006699
_SUFFIX_6699 = 0x00009966
_PROBE_PAYLOAD = b'{"from":"app","ip":"255.255.255.255"}'


class LanDiscoveryError(RuntimeError):
    pass


def build_probe() -> bytes:
    """The encrypted 'please announce yourself' frame (same bytes Tuyeasie sends)."""
    iv = bytes(range(1, 13))
    header = struct.pack(">IHIII", _PREFIX_6699, 0, 0, 0x25, len(iv) + len(_PROBE_PAYLOAD) + 16)
    encrypted = AESGCM(UDP_KEY).encrypt(iv, _PROBE_PAYLOAD, header[4:18])
    return header + iv + encrypted + struct.pack(">I", _SUFFIX_6699)


def decode_broadcast(data: bytes, source_ip: str | None = None) -> dict | None:
    """Decode one datagram. Returns {'id','ip','version','product_key'} or None if it is not a Tuya broadcast."""
    if len(data) < 28:
        return None
    prefix = int.from_bytes(data[:4], "big")
    try:
        if prefix == _PREFIX_55AA:
            payload = data[20:len(data) - 8]
            if payload[:1] == b"{":
                decrypted = payload
            else:
                # Any host on the LAN can send to these ports; anything that is not whole AES blocks is not Tuya.
                if not payload or len(payload) % 16:
                    return None
                decryptor = Cipher(algorithms.AES(UDP_KEY), modes.ECB()).decryptor()
                decrypted = decryptor.update(payload) + decryptor.finalize()
        elif prefix == _PREFIX_6699:
            if len(data) < 34:
                return None
            decrypted = AESGCM(UDP_KEY).decrypt(data[18:30], data[30:len(data) - 4], data[4:18])
            if len(decrypted) > 4 and decrypted[:1] != b"{":
                decrypted = decrypted[4:]  # leading return code
        else:
            return None
    except (InvalidTag, ValueError):
        return None
    text = decrypted.decode("utf-8", errors="replace")
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        info = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(info, dict):
        return None
    device_id = info.get("gwId")
    if not isinstance(device_id, str) or not device_id.strip():
        return None
    ip = info.get("ip")
    try:
        ip = str(ipaddress.ip_address(ip.strip())) if isinstance(ip, str) and ip.strip() else None
    except ValueError:
        ip = None  # a malformed address in the payload is ignored in favour of the sender's
    ip = ip or source_ip
    if not ip:
        return None
    version = info.get("version")
    product_key = info.get("productKey")
    return {"id": device_id.strip(), "ip": ip,
            "version": str(version).strip() if version not in (None, "") else None,
            "product_key": str(product_key).strip() if product_key not in (None, "") else None}


def open_listeners(ports: Iterable[int] = LISTEN_PORTS) -> list[socket.socket]:
    """Bind the discovery ports. Another program may hold some of them; those are skipped."""
    sockets: list[socket.socket] = []
    for port in ports:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("", port))
        except OSError as exc:
            LOG.debug("Could not bind UDP port %s: %s", port, exc)
            sock.close()
            continue
        sockets.append(sock)
    if not sockets:
        raise LanDiscoveryError(
            "Could not bind any Tuya discovery UDP port (6666, 6667, 7000). Another program may be using them, "
            "or the container is not on the host network: broadcasts do not reach a container on Docker's "
            "default bridge network, so use network_mode: host (or a macvlan network).")
    return sockets


def interface_broadcasts() -> list[str]:
    """Directed broadcast address of each network interface (Linux). Empty where that is not available."""
    found: list[str] = []
    try:
        import fcntl
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            for _, name in socket.if_nameindex():
                try:
                    # SIOCGIFBRDADDR
                    packed = fcntl.ioctl(probe.fileno(), 0x8919, struct.pack("256s", name.encode()[:15]))
                    address = socket.inet_ntoa(packed[20:24])
                except OSError:
                    continue
                if address not in ("0.0.0.0", "127.255.255.255") and address not in found:
                    found.append(address)
    except Exception:  # best effort only: the global broadcast below still goes out
        return found
    return found


def send_probe(sender: socket.socket, frame: bytes | None = None) -> None:
    """Broadcast the probe to 255.255.255.255 and to each interface's own broadcast address."""
    frame = frame or build_probe()
    for target in ["255.255.255.255", *interface_broadcasts()]:
        try:
            sender.sendto(frame, (target, PROBE_PORT))
        except OSError as exc:
            LOG.debug("Probe to %s failed: %s", target, exc)


def scan(timeout: float = 8.0, *, listeners: list[socket.socket] | None = None,
         probe: Callable[[], None] | None = None, probe_interval: float = PROBE_INTERVAL,
         clock: Callable[[], float] = time.monotonic) -> list[dict]:
    """Listen for `timeout` seconds and return every Tuya device that announced itself, sorted by IP."""
    own_listeners = listeners is None
    sockets = open_listeners() if own_listeners else list(listeners or [])
    sender: socket.socket | None = None
    found: dict[str, dict] = {}
    try:
        if probe is None:
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            frame = build_probe()
            probe = lambda: send_probe(sender, frame)  # noqa: E731
            sockets.append(sender)  # a device may answer the probe's own source port
        deadline = clock() + max(0.5, float(timeout))
        next_probe = clock()
        while clock() < deadline:
            if clock() >= next_probe:
                probe()
                next_probe = clock() + probe_interval
            ready, _, _ = select.select(sockets, [], [], 0.25)
            for sock in ready:
                try:
                    data, (source, _port) = sock.recvfrom(4096)
                except OSError:
                    continue
                device = decode_broadcast(data, source)
                if device:
                    found[device["id"]] = {**found.get(device["id"], {}), **{k: v for k, v in device.items() if v}}
    finally:
        if own_listeners:
            for sock in sockets:
                sock.close()
        elif sender:
            sender.close()
    result = sorted(found.values(), key=lambda d: tuple(int(p) if p.isdigit() else 0 for p in d["ip"].split(".")))
    LOG.info("LAN discovery found %d device(s)", len(result))
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Find Tuya devices on the local network")
    parser.add_argument("-t", "--seconds", type=float, default=8.0)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        devices = scan(args.seconds)
    except LanDiscoveryError as exc:
        raise SystemExit(str(exc))
    for d in devices:
        print(f"{d['ip']:<16} {d['id']}  version {d.get('version') or '?'}  product key {d.get('product_key') or '?'}")
    if not devices:
        print("No Tuya devices answered.")


if __name__ == "__main__":
    main()
