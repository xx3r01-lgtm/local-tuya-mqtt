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
| `tuya/office_plug/diagnostics` | publish | JSON health: `online`, `last_seen`, `failures`, `last_error`, address, version |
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

`config/config.yml` holds the MQTT settings and, for each device, only its connection details:

```yaml
mqtt:
  host: 192.168.1.10
  port: 1883
  base_topic: tuya
  client_id: tuya-mqtt
  qos: 1
  retain: true

devices:
  - name: office_plug
    id: "0123456789abcdef0123"
    address: 192.168.1.50
    local_key: "replace-with-device-local-key"
    version: 3.3
    product_id: "37mnhia3pojleqfh"
```

Everything else about a device goes in its own file in `config/devices/` (see `config/devices/office_plug.yml.example`):

```yaml
# config/devices/office_plug.yml
id: "0123456789abcdef0123"     # matches the device in config.yml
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
    id: "18"
    type: float
    divisor: 1000
    unit: A
  power:
    id: "19"
    type: float
    divisor: 10
    unit: W
```

A device file is matched to its device by the `id:` inside it, not by its file name, so renaming a device in `config.yml` does not orphan its file. It can hold any option except the connection details: `datapoints`, `definition`, `enabled`, `poll_interval`, `timeout`, `offline_after_failures`. A device without a file simply has no extra settings. Files in `devices/` must end in `.yml` or `.yaml` (`.bak` and `.example` files are ignored). Device files contain no secrets (the local key stays in `config.yml`), so you can share them. `TUYA_DEVICES_DIR` moves the folder.

The bridge reloads automatically when `config.yml` or any device file changes. Saving from the setup UI keeps this layout: it moves any datapoints or options found inline in `config.yml` into the device's file, and keeps the previous `config.yml` and any replaced device file as `.bak` copies. To convert an existing inline config now, without opening the UI:

```bash
docker compose exec tuya-mqtt python -m tuya_mqtt.config split
```

Inline settings in `config.yml` still work if you leave them there; when a device also has a file, the file's values win.

Each mapping key (`switch`, `voltage`, etc.) is the human-readable alias. `id` is the Tuya DP number. Supported value types are `bool`, `int`, `float`, `str`, and `raw`. `scale` or its clearer synonym `divisor` converts numeric values as `raw / divisor`; `unit` is included in the combined state JSON under `units`. Optional `values` maps raw enum values to readable labels. For commands, `commands` (or `enum`) maps readable command values back to the device's raw values. Raw DP IDs remain accepted for commands, so existing integrations remain compatible. DP IDs and scaling are model-specific: verify them for the exact device before using the example values.

The `state` payload contains only converted `values` keyed by alias plus `units`. The original `dps` object is kept unchanged on the separate `.../raw` topic, so each piece of data is published once. Set `publish_individual_topics: true` under `mqtt:` to also get one `.../state/<alias>` topic per value.

The bridge and the setup UI run in the single `tuya-mqtt` container. `config/config.yml` is mounted read/write; when the setup UI saves it (or you edit it by hand), the bridge detects the change and restarts itself within a couple of seconds, with no `docker compose restart` needed. Set `SETUP_ENABLED=false` in `.env` to run the bridge only.

## Finding and adding devices

The setup UI has three ways to get a device into `config.yml`:

1. **Tuya account** (sections 1 to 3): scan the QR code, retrieve your devices, tick the ones you want. The account supplies each local key.
2. **Scan the local network** (the Scan local network button in section 2): finds each Tuya device on the network and fills in the IP address and protocol version of the devices from your Tuya account.
3. **Add device manually** (the button next to Scan local network in section 2): shows boxes for the name, device ID, IP address, local key and protocol version (for example `3.3`; 3.1 to 3.5 are accepted, and empty means 3.3), plus an optional product ID and definition address. There is no separate add button: the device is added when you press **Save configuration** in section 3, together with any devices ticked in the table. An open form that you have not typed anything into is ignored, and a half-filled one is reported as an error. If the ID is already configured you are asked before anything is written, and updating changes only the address, key and version (the name and datapoints are kept).

How the scan works (ported from the Tuyeasie Android app's `TuyaLanScanner`, adapted to collect every device that answers): it listens on UDP ports 6666, 6667 and 7000 for the broadcasts Tuya devices send, and every two seconds sends an encrypted probe (the newer 0x6699 AES-GCM frame) to port 7000, which makes devices announce themselves. Both broadcast formats are decoded: 0x55AA (AES-ECB or plain JSON) and 0x6699 (AES-GCM), using Tuya's well-known discovery key. The probe also goes to each network interface's own broadcast address, which helps on hosts with several network cards. A scan takes about 8 seconds. Discovery can report a device's ID, address, version and product key, but never its local key. A device that is not in your Tuya account is not listed on the page, so use Add device manually in section 2 (`python -m tuya_mqtt.lan_discovery` prints everything the scan finds). `docker compose exec tuya-mqtt python -m tuya_mqtt.lan_discovery` runs a scan from the command line.

Broadcasts only reach the container if it is on the host network or on the same LAN (`network_mode: host`, as in the shipped compose file, or macvlan). On Docker's default bridge network a scan finds nothing, and the page says so. Only one scan runs at a time. The scan could not be tested against real devices here, only against frames built from the documented format.

### Local keys

A local key may contain any printable keyboard character, including `.` and symbols such as `# $ : ; < > [ ] = & ^ | \`. The setup page stores it exactly as typed; only spaces and line breaks around it are removed, and invisible or non-keyboard characters (a pasted zero-width space or curly quote, for example) are refused with the position of the problem, because they guarantee a failed connection. A key that is not 16 characters is accepted but flagged, since that usually means it was cut short.

If you edit `config.yml` by hand, put the key in quotes:

```yaml
local_key: "ab.cd#ef:gh$ij;k"
```

Unquoted, YAML can silently change a key: `ab #cd` becomes `ab`, `yes` becomes `true`, and `a: b` is an error. A bool, decimal or list is rejected with a message asking for quotes. A whole-number key that was left unquoted still works but triggers a warning at start-up, because leading zeros would be lost. The bridge also warns once at start-up about any key that is not 16 characters. Keys are never written to the logs.

## Device definitions (tuya-local)

Instead of writing every datapoint into `config.yml`, a device only needs its basic details. What each datapoint means can come from a definition file of the [tuya-local](https://github.com/make-all/tuya-local) project (MIT licence), which has one YAML file per device type.

Only the files you point at are downloaded; the whole repository is never fetched.

1. Find your device's file on GitHub (the `custom_components/tuya_local/devices` folder) and copy its address, for example `https://github.com/make-all/tuya-local/blob/main/custom_components/tuya_local/devices/<file>.yaml`.
2. Paste it into the **Definition URL** column when you add the device in the setup UI, or into **Fetch from GitHub** in the datapoint editor (section 4). Only `github.com` and `raw.githubusercontent.com` addresses over https are accepted, the file is limited to 1 MB, and it must parse as a definition with at least one usable datapoint.
3. The file is stored in `data/definitions/` (its source address is recorded next to it). A device saved with a URL gets `definition: <file>` in its device file. Other devices whose `product_id` is listed in a stored file use it automatically, so you only fetch each device type once.
4. Datapoints from the file become the device's aliases with scaling and units applied. Units are used as the file gives them, so a current in mA stays mA.

```yaml
devices:
  - name: office_plug
    id: "..."
    address: 192.168.1.50
    local_key: "..."
    version: 3.3
    product_id: "37mnhia3pojleqfh"
```

and in `config/devices/office_plug.yml`:

```yaml
id: "..."
definition: plug.yaml        # optional when product_id is listed in a stored file
```

Rules:

- If a device has its own `datapoints:` (in its device file), those are used as written and no definition is applied automatically. An explicit `definition:` is merged underneath your own datapoints, alias by alias, and yours win. `definition: none` turns definitions off for a device.
- Sensors are read-only, so commands to them are refused. Datapoints marked `force: true` are requested explicitly on every poll, which some energy plugs need before they report readings.
- If a device has no datapoints and nothing matches, the bridge logs once which stored files could describe it, ranked by how many of its datapoints they cover. The datapoint editor shows the same suggestions. Check a suggestion against the live values before saving it.
- `python -m tuya_mqtt.definitions fetch <github address>`, `... match <product id>` and `... suggest 1,9,18,19,20` do the same from the command line (`docker compose exec tuya-mqtt ...`).

Supported from the definition format: DP names and types, `scale`, simple `dps_val` to `value` mappings (also used for commands), `unit`, `readonly`, `force`, and `hidden`. Not supported yet (the datapoint is still published, just without that rule): `conditions`/`constraint`, `value_redirect`, `value_mirror`, `target_range`, and decoding of `hex`/`base64`/`json` values, which are published as received. Everything is always available on the `raw` topic.

## Configured devices and the datapoint editor

Section 4 of the setup UI lists the devices in `config.yml` with live status from the bridge.

- **Disable / Enable** sets `enabled: false` in the device's file. The device stays in `config.yml` but is no longer polled, and is reported offline.
- **Remove** deletes the device from `config.yml`, renames its device file to `<name>.yml.bak`, and clears its retained MQTT topics from the broker. Every change made from the UI first copies the previous `config.yml` to `config.yml.bak` (mode 600; it contains your local keys), and a configuration that would be invalid is rejected without being written.
- **Datapoints** opens the editor for that device: alias, datapoint ID, type, divisor, unit and read-only for each row, with the raw value and the converted value as the bridge is reading them right now (they update every two seconds, and the converted value follows your edits before you save). Datapoints the device reports but you have not mapped are offered as buttons. You can load rows from a stored definition file (files that fit the reported datapoints are suggested first), or fetch one from a GitHub address.
  - Loading a file only fills the table. **Save datapoints** writes the rows into the device's file in `config/devices/`; **Use ... as the definition instead** links the device to the file and keeps `datapoints:` empty; **Reset to automatic** clears the device's own datapoints.
  - Live values come from the bridge's own polling, so no second connection is opened to the device. A device that is not being polled (disabled, or just added) shows no live values until the bridge has read it.

## Availability and diagnostics

- `tuya/bridge/availability` is `online`/`offline` for the bridge itself (an MQTT last-will covers a crash).
- `tuya/<device>/availability` is `online`/`offline` per device. A device is marked offline only after `offline_after_failures` failed polls in a row (default 3, set under `mqtt:` or per device), so one dropped poll does not flip it. Only changes are published, and known states are republished after a broker reconnect. Devices are published offline when the bridge stops or reloads its configuration, and disabled devices are published offline.
- `tuya/<device>/diagnostics` is JSON with `online`, `last_seen`, `failures`, `last_error`, `address`, `version`, `definition` and `enabled`.

## Adding more devices

Saving from the setup page adds or updates only the devices you tick and keeps every device already in `config.yml` (with its name, datapoints and other settings, which live in its device file). A new device gets a device file with `poll_interval` and an empty `datapoints:` (plus `definition:` if you gave a URL). Devices already configured show "configured" and are unticked by default; tick one only to refresh its IP, version or key. To remove a device, delete its entry from `config.yml`.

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
