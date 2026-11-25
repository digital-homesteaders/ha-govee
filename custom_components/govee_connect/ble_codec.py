"""Govee BLE control protocol as pure functions (no Home Assistant imports).

The on-wire unit is a fixed 20-byte frame, identical in shape to the LAN/IoT ptReal frames that
`scenes.py` already builds:

    byte[0]      proType     0x33 = set/write, 0xaa = query/read
    byte[1]      command     0x01 power, 0x04 brightness, 0x05 light-mode, …
    byte[2..18]  payload     command arguments, zero-padded
    byte[19]     checksum    XOR of bytes[0..18]

Commands are written (write-without-response) to GATT char …2b11; the device answers on …2b10 with
the same frame shape.

Two device generations:
  * PLAINTEXT (older lights, e.g. H6052): frames go on the wire as built here.
  * ENCRYPTED V1 (fans H7101/H7111, newer lights with the …fe00 service): every frame is wrapped
    AES-128-ECB(bytes[0:16]) + RC4(bytes[16:20]) under a per-connection session key, obtained from a
    two-stage 0xE7 handshake encrypted with the public app key. `ble.py` runs the handshake and the
    wrapping; the plaintext frames themselves are built here. (Scheme ported from
    jnstockley/govee_ble_client, MIT — see NOTICE.)

Confirmation status (hardware, docs/ble-design.md and the BLE testing 2026-11-11/12 and 2026-11-15):
  CONFIRMED : power (33 01), brightness (33 04, 0-100), solid colour 33 05 0d (H6052, and H6022 +
              H60B0 captured 2026-11-15 and replayed over LAN), colour temperature on plain-RGB via
              kelvin→RGB, native CT on RGBIC (33 05 15 01 <k16>, H6072), native CT on the H60B0
              (33 05 2c 03 03 <k16>, captured + LAN-replayed 2026-11-15), scenes on plain-RGB (shared
              LAN frames), fan power + speed (33 05 01 <n>, encrypted), fan oscillation (33 16 <0/1>
              ff*4 — captured on H7101/H7111 as the only writable toggle in the session 2026-11-15;
              not LAN-replayed like the lights, since the fans aren't on the LAN).
  UNVERIFIED (→ BleUnsupported, so the command falls back to LAN/IoT/API): RGBIC segment colour,
              colour on un-fingerprinted plain-RGB, and fan preset modes (sleep/nature/auto, captured
              as 33 05 05/06/07 but the Govee workMode-number → submode-byte mapping is unconfirmed).

`encode_command` returns frames only for the CONFIRMED set and raises `BleUnsupported` otherwise, so
the coordinator sends another transport rather than bytes we haven't verified.
"""

from __future__ import annotations

import base64
import math
import secrets
from typing import Any

from cryptography.hazmat.decrepit.ciphers.algorithms import ARC4
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import scenes

PRO_SET = 0x33
PRO_QUERY = 0xAA

# byte[1] command types.
CMD_POWER = 0x01
CMD_BRIGHTNESS = 0x04
CMD_LIGHT_MODE = 0x05  # the mode is selected by the next byte (see MODE_* below)
CMD_OSCILLATE = 0x16  # 33 16 <0/1> ff ff ff ff -> fan oscillation on/off (captured H7101/H7111 2026-11-15)
CMD_MUSIC = 0x30  # 33 30 02 <0/1> -> music/mic mode on/off (the H60B0 ripple zone runs under it)

# byte[2] sub-command under CMD_LIGHT_MODE (0x05), from the open-source reverse-engineering + hardware:
MODE_FAN_SPEED = 0x01  # 33 05 01 <n>        -> fan speed step (also "music" on lights)
MODE_MANUAL_COLOR = 0x02  # 33 05 02 RR GG BB -> solid colour (documented; some models ignore it)
MODE_SCENE = 0x04  # 33 05 04 <code...>      -> run a scene (NOT colour)
MODE_DIY = 0x0A
MODE_SEGMENT_COLOR = 0x0B  # 33 05 0b RR GG BB LEFT RIGHT -> per-segment colour (segmented models)
MODE_MANUAL_COLOR_0D = 0x0D  # 33 05 0d RR GG BB  -> solid colour on the H6052 (CONFIRMED on hardware)
MODE_CT_NATIVE = 0x15  # 33 05 15 01 <kHi> <kLo> -> native colour temperature on RGBIC (CONFIRMED H6072)
MODE_CT_2C = 0x2C  # 33 05 2c 03 03 <kHi> <kLo> -> native colour temperature on the H60B0 (CONFIRMED)
MODE_SCENE_13 = 0x13  # 33 05 13 <code> 63 -> ripple/music effect select on the H60B0 (CONFIRMED)

# Per-model manual-colour submode (the byte after 0x05). The documented default 0x02 is ignored by
# some models, so the submode is model-specific. To find a model's submode: put the light on a known
# solid colour (e.g. green in the Govee app) and read `aa 05` — the reply is [submode, R, G, B], so
# byte[2] is exactly the submode to send. H6052 reported `aa 05 0d 00 ff 00`, confirmed by watching
# `33 05 0d` step red/green/blue on the light (2026-11-12). 0x02 and 0x0b did nothing on the H6052.
# The H6022 and H60B0 both drive solid colour with the same 0x0d submode (captured from the Govee app
# over BLE and replayed over LAN, red/green/blue confirmed on hardware 2026-11-15), even though both
# report segment caps (is_rgbic) in the Platform API.
COLOR_SUBMODE: dict[str, int] = {
    "H6052": MODE_MANUAL_COLOR_0D,
    "H6022": MODE_MANUAL_COLOR_0D,
    "H60B0": MODE_MANUAL_COLOR_0D,
}

# Models with a native colour-temperature command distinct from the generic RGBIC 0x15 path. The H60B0
# uses 33 05 2c 03 03 <k16> (captured + LAN-replayed 2026-11-15, warm→cool confirmed on hardware).
CT_SUBMODE_2C: frozenset[str] = frozenset({"H60B0"})

FRAME_LEN = 20

# ---- encrypted V1 session (fans + newer lights) ----
PUBLIC_KEY = b"MakingLifeSmarte"  # Govee's publicly-recovered app key (16 bytes)
HANDSHAKE_PREFIX = 0xE7


class BleUnsupported(Exception):
    """A command that can't be sent over BLE on this model (so the coordinator uses another route)."""


def mac_of(device_id: str) -> str:
    """The BLE MAC from a Govee device id, upper-cased. The id is a 2-octet prefix + the 6-octet MAC,
    so the MAC is the LAST six octets (confirmed on hardware against proxy advertisements):
    `AA:BB:CC:DD:EE:FF:60:52` -> `CC:DD:EE:FF:60:52`. A plain 6-octet value is returned unchanged."""
    return ":".join(device_id.split(":")[-6:]).upper()


def _clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def _xor(data: bytes | bytearray) -> int:
    x = 0
    for b in data:
        x ^= b
    return x


def frame(pro_type: int, cmd: int, payload: list[int] | bytes = b"") -> bytes:
    """A 20-byte Govee frame: proType, cmd, payload…, zero-pad, XOR checksum at [19]."""
    body = bytes([pro_type & 0xFF, cmd & 0xFF, *[b & 0xFF for b in payload]])
    if len(body) > FRAME_LEN - 1:
        raise ValueError("BLE payload too long for a 20-byte frame")
    buf = bytearray(FRAME_LEN)
    buf[: len(body)] = body
    buf[FRAME_LEN - 1] = _xor(buf[: FRAME_LEN - 1])
    return bytes(buf)


def frame_ok(buf: bytes) -> bool:
    """A 20-byte frame whose XOR checksum is intact (used to validate decrypted replies)."""
    return len(buf) == FRAME_LEN and _xor(buf) == 0


# ---------------------------------------------------------------- encrypted session crypto


def _aes_rc4(buf: bytes, key: bytes, *, decrypt: bool) -> bytes:
    """AES-128-ECB over the first 16 bytes + an RC4 stream over the last 4, same key (Govee V1)."""
    aes = Cipher(algorithms.AES(key), modes.ECB())
    ctx = aes.decryptor() if decrypt else aes.encryptor()
    block = ctx.update(buf[:16]) + ctx.finalize()
    rc4 = Cipher(ARC4(key), mode=None).decryptor()  # RC4 is symmetric
    return block + rc4.update(buf[16:])


def encrypt_frame(buf: bytes, key: bytes) -> bytes:
    return _aes_rc4(buf, key, decrypt=False)


def decrypt_frame(buf: bytes, key: bytes) -> bytes:
    return _aes_rc4(buf, key, decrypt=True)


def handshake_frame(opcode: int) -> bytes:
    """A 0xE7 handshake frame (0x01 start, 0x02 finish) with 17 random bytes and the XOR checksum."""
    f = bytearray((HANDSHAKE_PREFIX, opcode & 0xFF))
    f.extend(secrets.token_bytes(FRAME_LEN - 3))
    f.append(_xor(f))
    return bytes(f)


def session_key(decrypted_reply: bytes) -> bytes:
    """The per-session key carried in bytes 2..18 of the decrypted 0xE7/0x01 handshake reply."""
    return bytes(decrypted_reply[2:18])


# ---------------------------------------------------------------- command encoders


def power(on: bool) -> bytes:
    """CONFIRMED on H6052 (light) and H7101/H7111 (fan, encrypted)."""
    return frame(PRO_SET, CMD_POWER, [1 if on else 0])


def brightness(level: int) -> bytes:
    """Brightness as a percent (0-100 scale). CONFIRMED on H6052."""
    return frame(PRO_SET, CMD_BRIGHTNESS, [_clamp(int(level), 0, 100)])


def fan_speed(step: int) -> bytes:
    """Fan speed step (33 05 01 <n>). CONFIRMED on H7101/H7111 (encrypted session)."""
    return frame(PRO_SET, CMD_LIGHT_MODE, [MODE_FAN_SPEED, _clamp(int(step), 1, 12)])


def color(rgb: dict[str, int], sku: str = "") -> bytes:
    """Solid colour. Uses the per-model submode from COLOR_SUBMODE (0x0d CONFIRMED on the H6052),
    falling back to the documented 0x02 for models not yet fingerprinted."""
    sub = COLOR_SUBMODE.get(sku.upper(), MODE_MANUAL_COLOR)
    return frame(PRO_SET, CMD_LIGHT_MODE, [sub, rgb.get("r", 0) & 0xFF, rgb.get("g", 0) & 0xFF, rgb.get("b", 0) & 0xFF])


def segment_color(rgb: dict[str, int], left: int = 0xFF, right: int = 0x7F) -> bytes:
    """Per-segment colour (33 05 0b) for segmented/RGBIC models. UNVERIFIED on our hardware."""
    return frame(
        PRO_SET,
        CMD_LIGHT_MODE,
        [MODE_SEGMENT_COLOR, rgb.get("r", 0) & 0xFF, rgb.get("g", 0) & 0xFF, rgb.get("b", 0) & 0xFF, left & 0xFF, right & 0xFF],
    )


def ct_native(kelvin: int) -> bytes:
    """Native colour temperature on RGBIC models: 33 05 15 01 <kHi> <kLo> (16-bit big-endian kelvin).
    CONFIRMED on the H6072 (watched 2700K→4000K→6500K)."""
    k = _clamp(int(kelvin), 2000, 9000)
    return frame(PRO_SET, CMD_LIGHT_MODE, [MODE_CT_NATIVE, 0x01, (k >> 8) & 0xFF, k & 0xFF])


def ct_2c(kelvin: int) -> bytes:
    """Native colour temperature on the H60B0: 33 05 2c 03 03 <kHi> <kLo> (16-bit big-endian kelvin).
    CONFIRMED on hardware (captured from the app and replayed over LAN 2700K↔6500K, 2026-11-15)."""
    k = _clamp(int(kelvin), 2000, 9000)
    return frame(PRO_SET, CMD_LIGHT_MODE, [MODE_CT_2C, 0x03, 0x03, (k >> 8) & 0xFF, k & 0xFF])


def oscillate(on: bool) -> bytes:
    """Fan oscillation on/off: 33 16 <0/1> ff ff ff ff. Captured from the Govee app on the H7101/H7111
    (2026-11-15) as the fan session's only writable toggle; not independently replayed (fans aren't on
    the LAN). The earlier design-doc guess of 33 1f was wrong: 0x1f appears only as a read (aa 1f 01)."""
    return frame(PRO_SET, CMD_OSCILLATE, [1 if on else 0, 0xFF, 0xFF, 0xFF, 0xFF])


# ---------------------------------------------------------------- H60B0 multi-zone (lower / side / ripple)
# The H60B0 "Uplighter Floor Lamp" has three independent zones, reverse-engineered from an Android HCI
# capture and validated cloud-free over LAN (2026-11-15):
#   * lower (downlight): tunable white  -> ct_2c()  (33 05 2c 03 03 <k16>), already above
#   * side:  per-segment RGB            -> side_color() below
#   * ripple: music-reactive effects    -> music_mode() + ripple_effect() below
SIDE_SEGMENTS = 8  # the side zone has 8 individually-addressable segments (bit per segment in the mask)
SIDE_ALL = 0xFF  # mask: every side segment

# Ripple music-effect code -> name (each played over LAN and named by the owner, in this order).
RIPPLE_EFFECTS: dict[str, int] = {
    "Custom": 0x30,
    "Rippling": 0x31,
    "Hopping": 0x33,
    "Flowing Light": 0x51,
    "Luminous": 0x53,
    "Bloom": 0x72,
    "Rhythm": 0x82,
    "Shiny": 0x83,
}
RIPPLE_SELECT_PARAM = 0x63  # the trailing byte on the select (likely sensitivity; 0x63 as the app sends)
RIPPLE_CUSTOM = RIPPLE_EFFECTS["Custom"]  # the user-palette effect (0x30)
RIPPLE_PALETTE_MAX = 7  # the app's ripple palette carries up to 7 colours (the default is the rainbow)


def side_color(rgb: dict[str, int], mask: int = SIDE_ALL, kelvin: int = 0) -> bytes:
    """H60B0 side-zone colour for the segments in `mask` (bit per segment): 33 05 2c 02 01 R G B kHi kLo
    <mask>. `kelvin` > 0 makes those segments a white temperature instead of RGB. CONFIRMED: a split
    (segs 0-3 vs 4-7) was watched on hardware over LAN 2026-11-15."""
    k = _clamp(int(kelvin), 0, 9000)
    return frame(
        PRO_SET,
        CMD_LIGHT_MODE,
        [MODE_CT_2C, 0x02, 0x01, rgb.get("r", 0) & 0xFF, rgb.get("g", 0) & 0xFF, rgb.get("b", 0) & 0xFF,
         (k >> 8) & 0xFF, k & 0xFF, mask & 0xFF],
    )


def music_mode(on: bool) -> bytes:
    """H60B0 music/mic mode on/off: 33 30 02 <0/1>. The ripple zone's effects run under it. CONFIRMED on
    (02 01); off (02 00) mirrors it (the app's music-off wasn't separately captured)."""
    return frame(PRO_SET, CMD_MUSIC, [0x02, 1 if on else 0])


def ripple_effect(code: int) -> bytes:
    """H60B0 ripple effect select: 33 05 13 <code> 63. CONFIRMED over LAN for all 8 effect codes
    (see RIPPLE_EFFECTS). Send music_mode(True) first; for the 7 presets the select alone is enough,
    and only "Custom" (0x30) needs a colour palette uploaded first (see ripple_palette)."""
    return frame(PRO_SET, CMD_LIGHT_MODE, [MODE_SCENE_13, code & 0xFF, RIPPLE_SELECT_PARAM])


def ripple_palette(colors: list[dict[str, int]], code: int = RIPPLE_CUSTOM) -> list[bytes]:
    """The a3 colour-palette upload that precedes a ripple effect select, carrying up to 7 RGB colours:
    the data stream is `41 <code> <count> <RGB…> 01`, segmented into numbered a3 lines by the same
    byte-exact builder scenes use. Send these frames, then ripple_effect(code) (music_mode(True) first).

    Captured from the Govee app for every ripple effect (the app uploads the effect's palette before
    selecting it; "Custom"/0x30 carries the user's palette). The framing and the `41 <code> <count>` +
    trailing `01` are byte-faithful to the capture (2026-11-15); substituting non-default colours is
    inferred from that layout and has NOT yet been replayed on hardware."""
    cols = colors[:RIPPLE_PALETTE_MAX] or [{"r": 255, "g": 255, "b": 255}]
    payload = [0x41, code & 0xFF, len(cols)]
    for c in cols:
        payload += [c.get("r", 0) & 0xFF, c.get("g", 0) & 0xFF, c.get("b", 0) & 0xFF]
    payload.append(0x01)  # the trailer flag the app sends on the Custom palette
    return [base64.b64decode(f) for f in scenes.data_frames(payload)]


def kelvin_to_rgb(kelvin: int) -> dict[str, int]:
    """Approximate an RGB for a colour temperature (Tanner Helland). Used to send CT as a solid colour
    on plain-RGB models that have no native CT command. CONFIRMED to shift warm→cool on the H6052."""
    t = _clamp(int(kelvin), 1000, 40000) / 100.0
    if t <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(t) - 161.1195681661
    else:
        r = 329.698727446 * (t - 60) ** -0.1332047592
        g = 288.1221695283 * (t - 60) ** -0.0755148492
    if t >= 66:
        b = 255.0
    elif t <= 19:
        b = 0.0
    else:
        b = 138.5177312231 * math.log(t - 10) - 305.0447927307
    return {"r": _clamp(round(r), 0, 255), "g": _clamp(round(g), 0, 255), "b": _clamp(round(b), 0, 255)}


def scene_frames(sku: str, scene: list[Any]) -> list[bytes] | None:
    """BLE frames for a library scene, reusing the byte-checked LAN scene builder, or None if the
    model should use the API for scenes. The scene-start frame is 33 05 04 <code> (MODE_SCENE).
    CONFIRMED over BLE on the H6052 (both param-upload and code-only scenes)."""
    b64 = scenes.lan_scene_frames(sku, scene)
    if b64 is None:
        return None
    return [base64.b64decode(f) for f in b64]


def keepalive() -> bytes:
    """Periodic heartbeat; also the power read. Govee devices drop idle links without it."""
    return frame(PRO_QUERY, CMD_POWER)


def query(attr: int = CMD_POWER) -> bytes:
    return frame(PRO_QUERY, attr)


QUERY_ALL = [frame(PRO_QUERY, c) for c in (CMD_POWER, CMD_BRIGHTNESS, CMD_LIGHT_MODE)]


# ---------------------------------------------------------------- Plan item -> frames


def _colour_frame(rgb: dict[str, int], sku: str, ic: int) -> bytes:
    # A pinned submode is hardware-confirmed truth and wins over the ic heuristic: the H6052 reports
    # segment caps in the Platform API (so is_rgbic calls it RGBIC) yet is plain-RGB over BLE (0x0d).
    if sku.upper() in COLOR_SUBMODE:
        return color(rgb, sku)
    if ic > 0:
        raise BleUnsupported("RGBIC segment colour over BLE is not verified")
    raise BleUnsupported(f"colour submode for {sku or '?'} is not pinned")


def _ct_frame(kelvin: int, sku: str, ic: int) -> bytes:
    u = sku.upper()
    # A model with its own native CT submode (CONFIRMED) uses it — truer white than a kelvin→RGB guess.
    if u in CT_SUBMODE_2C:
        return ct_2c(kelvin)  # H60B0: 33 05 2c 03 03 <k16> (CONFIRMED)
    # Pinned plain-RGB models (CONFIRMED) send CT as a solid colour, even if their API caps look RGBIC.
    if u in COLOR_SUBMODE:
        return color(kelvin_to_rgb(kelvin), sku)
    if ic > 0:
        return ct_native(kelvin)  # RGBIC: native CT command (CONFIRMED H6072)
    raise BleUnsupported(f"colour temperature over BLE for {sku or '?'} is not pinned")


def encode_command(item: dict[str, Any], sku: str = "", ic: int = 0, caps: dict[str, Any] | None = None) -> list[bytes]:
    """Turn a Plan item into BLE frames, for the CONFIRMED commands only. `item` is the same dict LAN
    and IoT consume: light commands carry `cmd`/`data`, fan commands carry only `api`. Raises
    BleUnsupported for anything not verified over BLE on this model, so it falls back to another route.
    (Scenes are built separately via `scene_frames`, which needs the scene library.)"""
    caps = caps or {}
    cmd = item.get("cmd")
    data = item.get("data") or {}
    api = item.get("api") or {}
    if cmd == "turn":
        return [power(bool(data["val"]))]
    if cmd == "brightness":
        return [brightness(int(data["val"]))]
    if cmd == "colorwc":
        kelvin = int(data.get("colorTemInKelvin") or 0)
        if kelvin > 0:
            return [_ct_frame(kelvin, sku, ic)]
        return [_colour_frame(data.get("color") or {}, sku, ic)]
    if api.get("instance") == "oscillationToggle":
        return [oscillate(bool(api.get("value")))]
    if api.get("instance") == "workMode":
        value = api.get("value") or {}
        work_mode, mode_value = value.get("workMode"), value.get("modeValue")
        if caps.get("speedMode") is not None and work_mode == caps["speedMode"] and mode_value is not None:
            return [fan_speed(int(mode_value))]
        # Preset modes (sleep/nature/auto) were captured as 33 05 05/06/07, but the Govee workMode
        # number → submode-byte mapping is unconfirmed, so fall back to the API rather than guess.
        raise BleUnsupported("fan preset mode over BLE is not verified")
    raise BleUnsupported(f"{cmd or api.get('instance') or '?'} is not verified over BLE on this model")


# ---------------------------------------------------------------- notifications -> state


def parse_notify(b: bytes) -> dict[str, Any]:
    """A …2b10 notification -> the app's state keys (same keys as mapping.normalize_iot).

    Reads are proType 0xaa and carry state; set-echoes (0x33) are acks whose value byte is unreliable,
    so only 0xaa frames are decoded. Power and brightness are trustworthy; colour read-back is
    entangled with scene/effect state and is treated as advisory only.
    """
    if len(b) < 2 or b[0] != PRO_QUERY:
        return {}
    cmd = b[1]
    out: dict[str, Any] = {}
    if cmd == CMD_POWER and len(b) > 2:
        out["onOff"] = b[2] & 0x01
    elif cmd == CMD_BRIGHTNESS and len(b) > 2:
        out["brightness"] = b[2]
    return out
