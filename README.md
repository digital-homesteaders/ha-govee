# Govee Connect for Home Assistant

Govee lights and fans in Home Assistant, with **live updates**, **LAN control** and **scenes
that run locally**. It's a port of
[Govee Connect for Hubitat](https://github.com/digital-homesteaders/hubitat-govee), with the same
routing, confirmation and fall-back logic.

- **Live updates.** The integration signs in the way the Govee Home app does, including Govee's
  emailed verification code. It then keeps one live connection to Govee's cloud (AWS IoT MQTT) for
  the whole account. Changes made in the Govee app, with a Govee button or on a schedule show up
  in Home Assistant within about a second.
- **LAN control.** Lights with *LAN Control* turned on in the Govee Home app (device > settings)
  are found by a scan every 5 minutes. Their power, brightness, colour and colour temperature then
  go straight to the light on your network. Each command is checked with a status read right after
  it. A light that doesn't confirm gets the command through the cloud instead, and after two misses
  in a row LAN is paused for that light for an hour.
- **Confirmed commands.** A live (MQTT) command counts only once the light reports the new value.
  If it doesn't within about 6 s, the command goes again over the Govee API. Some firmware reports
  over MQTT but ignores commands there (seen: H6052): after two misses in a row, that device's
  commands go straight to the API, and MQTT is tried again weekly.
- **Scenes.** With the API key, each light's Govee scenes and DIY scenes are its **effects**. On a
  light controlled over the LAN, Govee's own scenes run **locally**: the integration fetches the
  model's scene library from Govee once (no sign-in needed) and sends the scene to the light as
  ptReal frames, using per-model encoding rules. DIY scenes, and scenes missing from the library or
  in an unknown encoding, use the API.
- **Scene detection.** A light doesn't say which scene runs, but it reports a mode number, which
  differs by model. The integration learns each light's numbers from the reports that follow its own
  colour and scene commands. After that, a scene started anywhere shows in the light's `scene`
  attribute (`unknown` if Home Assistant didn't start it), and a plain colour clears it.
- **Bluetooth (experimental, off by default).** With *Bluetooth* turned on in Options and a
  Bluetooth adapter or ESP32 proxy set up in Home Assistant, a device in range can be driven over BLE
  when neither the LAN nor the live cloud link can reach it (the order is LAN → live cloud → BLE →
  API). A device's **Prefer Bluetooth** switch moves BLE above LAN and the live cloud link for that
  device, so it's driven over BLE first while it's in range — useful for local-only control or a
  device that behaves better over BLE. Plaintext lights get power, brightness, colour and colour
  temperature (and scenes on plain-RGB models); RGBIC lights get power, brightness and colour
  temperature; fans — which use Govee's encrypted BLE session — get power and speed. Anything a model
  doesn't do over BLE falls back to the API. BLE also reads a device's state back, so changes show up
  even on this path.
- **Health.** A device not heard from for 16 minutes is asked directly (LAN and MQTT). If it doesn't
  answer where silence means something, it becomes unavailable and stays that way, even across a
  restart, until it's heard from again. Govee's own cloud flag has said "online" for a light that
  was off Wi-Fi, so that flag is trusted last.

## Install

HACS → Integrations → ⋮ → Custom repositories → add this repository (type: Integration), then
install **Govee Connect** and restart Home Assistant. Or copy `custom_components/govee_connect` into
your `config/custom_components/`.

Then **Settings → Devices & services → Add integration → Govee Connect**:

1. Enter your Govee email and password. If Govee emails a code, enter it.
2. Optionally add your API key (Govee Home app → Profile → Settings → Apply for API Key).

Home Assistant keeps a sign-in token and the account's device certificate. It never keeps your
password: that lives only in the sign-in dialog while the code is awaited. When Govee's token
expires, devices keep working (the certificate is valid for decades) and Home Assistant asks you to
sign in again to pick up new devices.

**Options:** the API key, LAN control on/off, Bluetooth on/off (experimental, off by default), and
how often the API reads devices with no recent live report (2–30 minutes, default 5).

### The API key

The key is optional but recommended. It's needed for:

- fan speed, mode and oscillation (the live connection reports only a fan's power)
- scenes (the effect lists come from the API)
- devices that don't answer on the live connection (seen: H605B, H6095)
- the fallback when a live command isn't confirmed

The integration respects the API's limits. At most four requests are open at once, commands ahead of
reads. After an HTTP 429, reads wait a minute, doubling to 30 minutes while it repeats. A rejected key
pauses the API for an hour and warns once. The **API requests left today** sensor shows Govee's count.

## Entities

| Entity | What |
|---|---|
| `light.*` | on/off, brightness, HS colour, colour temperature (range from the API), effects = scenes, flash |
| `fan.*` | on/off (live); speed percentage, preset modes (Auto, Sleep, Nature, Turbo, Custom) and oscillation with the API key |
| `sensor.*_transport` | how the device was last reached: `local` (LAN), `local-ble` (Bluetooth), `cloud-live` (MQTT) or `cloud-api` |
| `switch.*_prefer_bluetooth` | only with Bluetooth enabled: drive this device over BLE first (above LAN and the live cloud link) while it's in range, instead of BLE being just the fallback. Out of range, normal routing applies |
| `binary_sensor.govee_account_live_connection` | the MQTT session |
| `sensor.govee_account_api_requests_left_today` | from the API's response headers |

Govee's "FanSpeed" mode is the fan's percentage; "Storm" shows as **Turbo**, as in the Govee app.

**Flash:** `flash: short` blinks once, `flash: long` five times, and either leaves the light as it was.
It's refused for lights whose commands go through the API (too slow and rate-limited).

**Services** (target a Govee light):

- `govee_connect.set_scene`: `name` is a scene name, or part of one ("sun" finds Sunrise).
- `govee_connect.next_scene` / `previous_scene`: step through the light's scenes, wrapping around.
  `scenes` (optional) limits it to a list, like Hubitat's favourite scenes, e.g. for a remote's
  double-press:

```yaml
action: govee_connect.next_scene
target: {entity_id: light.living_room_uplighter}
data:
  scenes: [Sunrise, Forest, "DIY: Movie night"]
```

- `govee_connect.set_segment`: paint or dim one or more segments of an addressable RGBIC strip
  (H612B and most RGBIC strips). `segments` are 1-based labels as the Govee app shows them;
  pass `rgb_color` to paint them, `brightness` to dim them, or both together.
  Needs the Govee API key (it goes through the Platform API only). See `docs/segment-control.md`.

## Coming from the Hubitat app

| Hubitat | Home Assistant |
|---|---|
| Device picker on the app page | Every supported device is added; disable any you don't want |
| `healthStatus` | the entity is unavailable while offline |
| `transport` attribute | the Transport sensor |
| `lastError` | the service call fails with the same message |
| Set Effect numbers, `lightEffects` | effect names (`effect_list`) |
| Set Scene (part of a name) | `govee_connect.set_scene` |
| Favorite scenes + Next/Previous Effect | `next_scene` / `previous_scene` with `scenes` |
| Set Color keeps the current brightness | always: a colour without `brightness` leaves brightness alone |
| Flash (5 blinks) | `flash: long` (`short` is one blink) |
| Start/Stop Level Change (hold to dim) | not ported: use `brightness_step_pct` from the remote's automation |
| Fan speed names, `cycleSpeed`, `setSpeedLevel` | percentage (each step is 100/n %), `fan.increase_speed` |
| (no Bluetooth on the hub) | optional **Bluetooth** transport as a local fallback — Home Assistant only |

The two can run on the same Govee account at the same time. Each uses its own client id
(`uuid5(DNS, "ha-govee:" + email)` here), so Govee may email a code once for Home Assistant.

## How it works

- `api.py`: the account API (sign-in, certificate, device list, scene library) and the Platform API
  (queue, back-off, key rejection). `iot.py`: the MQTT session (p12 → PEM with `cryptography`, mutual
  TLS to AWS IoT, reconnect with back-off). `lan.py`: scan, listen, send (UDP 4001/4002/4003).
- `mapping.py` and `scenes.py`: pure functions ported from the Hubitat app (state, commands, the
  ptReal frames, byte-checked against govee2mqtt and AlgoClaw).
- `coordinator.py`: routing, confirmation, fall-back, health, mode learning, scene lists and polling.
  The API polls only fans and devices with no live report in 10 minutes.

The LAN socket can start beside another Govee LAN program on port 4002 (`SO_REUSEADDR`/`SO_REUSEPORT`),
but sharing is only partial: on Linux each direct reply reaches just one of them, so some lights may not be
found or confirmed. Use either this integration or Home Assistant's `govee_light_local` for LAN control,
not both (the log warns when both are set up).

## Development

```bash
python3.14 -m venv .venv && .venv/bin/pip install -r requirements_test.txt ruff mypy
.venv/bin/python -m pytest
.venv/bin/ruff check custom_components tests --select E,F,W,I,B,UP,SIM --ignore E501
.venv/bin/mypy custom_components/govee_connect --ignore-missing-imports
```

## What needs testing

Proven before the first install: the mapping, frames and flows in the test suite, which are ported
from the Hubitat app's tests (86 tests, including one for each finding of the 2026-11-01 review), and a LAN scan from a Mac on the maintainer's network on
2026-11-01, which found five lights that all answered `devStatus`.

Not yet tried on a real Home Assistant:

- [ ] Sign-in with the emailed code (a new client id, so expect a code)
- [ ] The MQTT session: connects, pushes arrive within a second, reconnects after a network drop
- [ ] LAN control and confirmation on the H60B0, H6022 and H619C; LAN beside `govee_light_local`
- [ ] Scenes over the LAN (H6022 per-model rule, H619C default rule); H60B0 type-6 scenes go to the API
- [ ] H6052: two missed MQTT commands, then API-only
- [ ] H7101/H7111 fans: percentage steps, presets including Turbo, oscillation
- [ ] H605B/H6095: state from the API. (The 2026-11-01 scan found the H6095 on the LAN.)
- [ ] Mode learning on models other than the H60B0 (5 = plain, 8 = scene)
- [ ] Health: unplug a LAN light, which should become unavailable about 16–22 minutes later
- [ ] Token expiry: the reauth notice appears while devices keep working
- [ ] A rejected API key: one warning an hour; fixing it in the options clears it

Not ported yet (also not in the Hubitat app): per-segment colour, Matter linking, sensors and other appliances.

## Credits and licence

MIT License, Copyright (c) 2026 Digital Homesteaders; see [LICENSE](LICENSE).

Govee protocol details come from
[govee-homeassistant](https://github.com/lasswellt/govee-homeassistant) (Florian Lagg and
contributors) and [govee2mqtt](https://github.com/wez/govee2mqtt) (Wez Furlong), both MIT
licensed. Per-model scene rules follow [AlgoClaw's decoding](https://github.com/AlgoClaw/Govee) of
the Govee app. Details are in [NOTICE](NOTICE). Not affiliated with or endorsed by Govee.
