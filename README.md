# tuya-mqtt

A standalone Docker-based bridge for **Tuya Wi-Fi devices → generic MQTT**. It does not require Home Assistant. Device communication on the LAN uses TinyTuya; the optional browser setup wizard uses Tuya's QR app-sharing login to obtain device metadata/local keys without a Tuya IoT developer project.

> Tuya's app-sharing endpoints and SDK are not a guaranteed public API. Their availability can change independently of this project. QR account login requires your Tuya Smart or Smart Life app account and internet access during setup. The bridge's device control path is local LAN communication.

## Quick start

```bash
cp .env.example .env
# Edit .env and set MQTT_HOST, MQTT_PORT, MQTT_USERNAME and MQTT_PASSWORD if needed
mkdir -p config data
docker compose up -d --build
```

Open `http://<docker-host>:8000`.

For the setup UI, set **both** `SETUP_USERNAME` and `SETUP_PASSWORD` in `.env` before exposing port 8000 to a network. The UI then shows a sign-in page instead of a browser pop-up; the session lasts 12 hours, ends when the container restarts, and a Log out link is shown in the page header. Five failed sign-ins from one address lock it out for five minutes. If you only need local access, set `SETUP_HOST=127.0.0.1`. The UI handles Tuya account credentials and local keys; do not expose it to the public internet. Use HTTPS via a trusted reverse proxy if remote access is required.

## Setup wizard

1. In Smart Life or Tuya Smart, find your **User Code** under Profile/Me → Settings → Account and Security.
2. Enter the User Code and select the app, then generate a QR code.
3. In the mobile app, use its Scan function to scan the QR code and approve the login.
4. Press **Check login approval**, then **Retrieve Tuya devices**.
5. Press **Scan local network** to match account devices with LAN IP addresses and protocol versions.
6. Edit the LAN IP field for any device whose address is missing or has changed. You can also adjust the protocol version.
7. Select devices with a local key and IP, then save. The wizard writes `config/config.yml` and preserves existing datapoint mappings for devices already configured.

The wizard uses the same general QR-sharing integration path used by `tuya-local` (`tuya-device-sharing-sdk` / `tuya_sharing.LoginControl` and `Manager`). It does not ask for Tuya IoT developer Access ID/Secret. QR login returns account/device information and local keys; the LAN scan is a separate operation used to find local IPs and protocol versions. A device missing a key or not reachable on the LAN cannot be automatically added as a local Wi-Fi device.

# protocol versions

Valid options are, 3.1, 3.2, 3.3, 3.4, 3.5, 3.22. Some 3.2, 3.22 and maybe 3.4 devices may be misdetected as 3.3 (or vice-versa), so if your device does not seem to respond to commands reliably, try selecting between those protocol versions. Protocol 3.22 is a special case, that enables tinytuya's "device22" detection with protocol 3.3. Previously we let tinytuya auto-detect this, but it was found to sometimes misdetect genuine 3.3 devices as device22 which stops them receiving updates, so an explicit version was added to enable the device22 detection.

At the end of this step, an attempt is made to connect to the device and see if it returns any data. For tuya protocol version 3.1 devices, the local key is only used for sending commands to the device, so if your local key is incorrect the setup will appear to work, and you will not see any problems until you try to control your device. For more recent Tuya protocol versions, the local key is used to decrypt received data as well, so an incorrect key will be detected at this step and cause an immediate failure.

## MQTT credentials via environment

MQTT credentials are intentionally not written into `config.yml`. Set these in `.env`:

```dotenv
MQTT_HOST=192.168.1.10
MQTT_PORT=1883
MQTT_USERNAME=tuya-mqtt
MQTT_PASSWORD=replace-me
MQTT_BASE_TOPIC=tuya
MQTT_CLIENT_ID=tuya-mqtt
```

Environment variables override the corresponding MQTT values in YAML. The setup wizard saves the broker host/port/base topic but leaves username/password empty in YAML.

## MQTT topics

For a device whose configured name is `office_plug`:

| Topic | Direction | Meaning |
|---|---|---|
| `tuya/office_plug/state` | publish | JSON with converted `values` (by alias) and `units` |
| `tuya/office_plug/raw` | publish | JSON with the untouched raw `dps` exactly as the device reported them |
| `tuya/office_plug/state/<alias>` | publish | Individual converted value; only if `mqtt.publish_individual_topics: true` (off by default, duplicates `state`) |
| `tuya/office_plug/availability` | publish | `online` / `offline` |
| `tuya/office_plug/set` | subscribe | JSON object of aliases or raw DP IDs to values |
| `tuya/bridge/availability` | publish | Bridge availability |

Example command:

```bash
mosquitto_pub -h 192.168.1.10 -t tuya/office_plug/set -m '{"switch":true}'
```

The setup wizard currently imports device credentials and network details. Device-specific datapoint aliases/profile conversions are configured in YAML; the generic raw-DP command path remains available.

## Debug logging

Set `debug: true` at the top level of `config.yml` (or `TUYA_DEBUG=true` in `.env`, which overrides the file) to log every MQTT message the bridge publishes, every command it receives, and which values changed on each poll:

```
DEBUG tuya_mqtt: smart_plug changed: {'power': '0.0 -> 31.2'}
DEBUG tuya_mqtt: PUBLISH tuya/smart_plug/state (retain) {"device":"smart_plug","values":{...}}
```

View it with `docker compose logs -f tuya-mqtt`. Changing `config.yml` restarts the bridge automatically, so the setting applies within seconds. Leave it off in normal use: it logs a message per poll per device.

## Manual YAML configuration

```yaml
mqtt:
  host: 192.168.1.10
  port: 1883
  base_topic: tuya
  client_id: tuya-mqtt
  qos: 1
  retain: true

devices:
  - name: Office Plug
    id: "0123456789abcdef0123"
    address: 192.168.1.50
    local_key: "replace-with-device-local-key"
    version: 3.3
    poll_interval: 10
    datapoints:
      switch:
        id: "1"
        type: bool
      voltage:
        id: "20"
        type: float
        divisor: 10
        unit: V
      current:
        id: "22"
        type: float
        divisor: 1000
        unit: A
      power:
        id: "23"
        type: float
        divisor: 1000
        unit: W
```

Each mapping key (`switch`, `voltage`, etc.) is the human-readable alias. `id` is the Tuya DP number. Supported value types are `bool`, `int`, `float`, `str`, and `raw`. `scale` or its clearer synonym `divisor` converts numeric values as `raw / divisor`; `unit` is included in the combined state JSON under `units`. Optional `values` maps raw enum values to readable labels. For commands, `commands` (or `enum`) maps readable command values back to the device's raw values. Raw DP IDs remain accepted for commands, so existing integrations remain compatible. DP IDs and scaling are model-specific: verify them for the exact device before using the example values.

The `state` payload contains only converted `values` keyed by alias plus `units`. The original `dps` object is kept unchanged on the separate `.../raw` topic, so each piece of data is published once. Set `publish_individual_topics: true` under `mqtt:` to also get one `.../state/<alias>` topic per value.

The bridge and the setup UI run in the single `tuya-mqtt` container. `config/config.yml` is mounted read/write; when the setup UI saves it (or you edit it by hand), the bridge detects the change and restarts itself within a couple of seconds, with no `docker compose restart` needed. Set `SETUP_ENABLED=false` in `.env` to run the bridge only.

## Adding more devices

Saving from the setup page adds or updates only the devices you tick and keeps every device already in `config.yml` (with its name, datapoints and other settings). Devices already configured show "configured" and are unticked by default; tick one only to refresh its IP, version or key. To remove a device, delete its entry from `config.yml`.

## Discovery and networking notes

- Docker Compose uses host networking because Tuya LAN discovery uses local UDP broadcast and device traffic is LAN-local.
- The Docker host must be on a network/VLAN that can reach the Tuya devices. Broadcast discovery generally does not cross VLANs; configure IPs manually if devices are segmented.
- Some devices do not expose a usable local endpoint or may report incomplete metadata. The wizard shows missing IP/key/version rather than fabricating values.
- After you approve the QR login once, the Tuya login is saved to `data/tuya_auth.json` (mode 600) and reused after restarts, so adding another device later does not need a new scan. Treat that file as a secret. The **Disconnect Tuya account** button deletes it. If Tuya rejects the saved login, disconnect and scan again. Device local keys persist in `config.yml` after you save.

## Development checks

```bash
python -m compileall -q src
python -m unittest discover -s tests
```

## Security

Treat `config/config.yml` as a secret because it contains local device keys. Back it up securely and restrict filesystem permissions. MQTT passwords are provided through environment variables and are not written to YAML. The setup UI can reveal local keys, so require the login page (`SETUP_USERNAME`/`SETUP_PASSWORD`) or bind it to localhost / a trusted private network.
