"""The BLE protocol codec, byte-checked against frames confirmed on real hardware.

Confirmed on hardware (docs/ble-design.md, BLE phase-0 testing 2026-11-11/12): power + brightness +
solid colour (33 05 0d) + CT on the H6052; native CT (33 05 15 01) on the RGBIC H6072; fan power +
speed (33 05 01 <n>) over the encrypted session on the H7101/H7111. These tests pin that contract and
the honest BleUnsupported fallbacks (RGBIC colour, fan modes, un-fingerprinted colour).
"""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.govee_connect import ble_codec


def hx(b: bytes) -> str:
    return " ".join(f"{x:02x}" for x in b)


def _item(cmd: str | None = None, data: dict | None = None, api: dict | None = None) -> dict:
    """A minimal Plan-item dict as encode_command consumes it."""
    out: dict = {}
    if cmd is not None:
        out["cmd"] = cmd
    if data is not None:
        out["data"] = data
    if api is not None:
        out["api"] = api
    return out


def test_frame_is_20_bytes_with_xor_checksum() -> None:
    f = ble_codec.frame(0x33, 0x01, [0x01])
    assert len(f) == 20
    x = 0
    for b in f[:19]:
        x ^= b
    assert f[19] == x
    assert ble_codec.frame_ok(f)
    assert not ble_codec.frame_ok(f[:19] + bytes([f[19] ^ 0x01]))


def test_power_frames_match_hardware() -> None:
    # 33 01 01 … XOR=0x33  /  33 01 00 … XOR=0x32  (captured from H6052)
    assert hx(ble_codec.power(True)) == "33 01 01 " + "00 " * 16 + "33"
    assert hx(ble_codec.power(False)) == "33 01 00 " + "00 " * 16 + "32"


def test_brightness_is_0_100_scale() -> None:
    # 33 04 64 (=100) … XOR=0x53, confirmed by read-back aa 04 64 on H6052.
    assert hx(ble_codec.brightness(100)) == "33 04 64 " + "00 " * 16 + "53"
    assert ble_codec.brightness(250)[2] == 100
    assert ble_codec.brightness(-5)[2] == 0


def test_fan_speed_matches_hardware() -> None:
    # 33 05 01 05 … (speed 5) confirmed on the H7111 over the encrypted session.
    assert ble_codec.fan_speed(5)[:4] == bytes([0x33, 0x05, 0x01, 0x05])
    assert ble_codec.fan_speed(99)[3] == 12  # clamped


def test_native_ct_matches_hardware() -> None:
    # 33 05 15 01 <kHi> <kLo> for 4000K confirmed on the RGBIC H6072.
    assert ble_codec.ct_native(4000)[:6] == bytes([0x33, 0x05, 0x15, 0x01, 0x0F, 0xA0])


def test_kelvin_to_rgb_shifts_warm_to_cool() -> None:
    warm = ble_codec.kelvin_to_rgb(2700)
    cool = ble_codec.kelvin_to_rgb(6500)
    # Warm has full red and little blue; cool is near-white (high blue).
    assert warm["r"] == 255 and warm["b"] < cool["b"]
    assert cool["b"] >= 200


def test_query_and_keepalive() -> None:
    assert hx(ble_codec.keepalive()) == "aa 01 " + "00 " * 17 + "ab"
    assert hx(ble_codec.query(0x04)) == "aa 04 " + "00 " * 17 + "ae"
    assert hx(ble_codec.query(0x05)) == "aa 05 " + "00 " * 17 + "af"


def test_encode_command_power_and_brightness() -> None:
    assert ble_codec.encode_command(_item("turn", {"val": 1})) == [ble_codec.power(True)]
    assert ble_codec.encode_command(_item("brightness", {"val": 50})) == [ble_codec.brightness(50)]


def test_encode_command_colour_plain_rgb() -> None:
    # Plain-RGB with a pinned submode (H6052): colour IS supported over BLE now.
    out = ble_codec.encode_command(_item("colorwc", {"color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0}), "H6052", ic=0)
    assert out == [ble_codec.color({"r": 255, "g": 0, "b": 0}, "H6052")]
    assert out[0][:6] == bytes([0x33, 0x05, 0x0D, 0xFF, 0x00, 0x00])


def test_encode_command_colour_unpinned_or_rgbic_falls_back() -> None:
    # Un-fingerprinted plain-RGB: we won't send guessed colour bytes.
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item("colorwc", {"color": {"r": 1, "g": 2, "b": 3}, "colorTemInKelvin": 0}), "H6099", ic=0)
    # RGBIC colour (segment addressing) is not verified -> fall back.
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item("colorwc", {"color": {"r": 1, "g": 2, "b": 3}, "colorTemInKelvin": 0}), "H6072", ic=1)


def test_encode_command_ct_plain_and_rgbic() -> None:
    # Plain-RGB CT: sent as a solid colour via kelvin->RGB on the pinned submode.
    plain = ble_codec.encode_command(_item("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 4000}), "H6052", ic=0)
    assert plain == [ble_codec.color(ble_codec.kelvin_to_rgb(4000), "H6052")]
    # RGBIC CT: native command.
    rgbic = ble_codec.encode_command(_item("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 4000}), "H6072", ic=1)
    assert rgbic == [ble_codec.ct_native(4000)]
    # Plain-RGB with no pinned submode: fall back.
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 4000}), "H6099", ic=0)


def test_encode_command_fan_speed_and_mode() -> None:
    caps = {"speedMode": 2, "speeds": [1, 2, 3, 4, 5, 6, 7, 8]}
    speed = ble_codec.encode_command(_item(api={"instance": "workMode", "value": {"workMode": 2, "modeValue": 5}}), "H7111", caps=caps)
    assert speed == [ble_codec.fan_speed(5)]
    # A non-speed work mode (sleep/nature/turbo) is not verified over BLE -> fall back.
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item(api={"instance": "workMode", "value": {"workMode": 5, "modeValue": 0}}), "H7111", caps=caps)


def test_encode_command_rejects_unknown() -> None:
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item(api={"instance": "nightlightScene", "value": 1}))
    with pytest.raises(ble_codec.BleUnsupported):
        ble_codec.encode_command(_item("mystery", {}))


def test_fan_oscillation_encoder() -> None:
    # Oscillation is a clean on/off toggle: 33 16 <0/1> ff ff ff ff (CONFIRMED H7101/H7111 2026-11-15).
    on = ble_codec.encode_command(_item(api={"instance": "oscillationToggle", "value": 1}), "H7111")
    off = ble_codec.encode_command(_item(api={"instance": "oscillationToggle", "value": 0}), "H7111")
    assert on == [ble_codec.oscillate(True)]
    assert on[0][:7] == bytes([0x33, 0x16, 0x01, 0xFF, 0xFF, 0xFF, 0xFF])
    assert off[0][:7] == bytes([0x33, 0x16, 0x00, 0xFF, 0xFF, 0xFF, 0xFF])
    assert ble_codec.frame_ok(on[0]) and ble_codec.frame_ok(off[0])


def test_h60b0_and_h6022_colour_and_ct() -> None:
    # Both lights report segment caps (ic=1) but drive solid colour with the pinned 0x0d submode,
    # captured from the app over BLE and replayed over LAN red/green/blue (2026-11-15).
    for sku in ("H60B0", "H6022"):
        assert ble_codec.COLOR_SUBMODE[sku] == 0x0D
        rgb = ble_codec.encode_command(_item("colorwc", {"color": {"r": 255, "g": 0, "b": 0}}), sku, ic=1)
        assert rgb[0][:6] == bytes([0x33, 0x05, 0x0D, 0xFF, 0x00, 0x00])
    # The H60B0 has a native CT submode (33 05 2c 03 03 <k16>), matching the captured sweep exactly.
    ct = ble_codec.encode_command(_item("colorwc", {"colorTemInKelvin": 2700}), "H60B0", ic=1)
    assert ct == [ble_codec.ct_2c(2700)]
    assert ct[0][:7] == bytes([0x33, 0x05, 0x2C, 0x03, 0x03, 0x0A, 0x8C])
    assert ble_codec.encode_command(_item("colorwc", {"colorTemInKelvin": 6500}), "H60B0", ic=1)[0][:7] == bytes(
        [0x33, 0x05, 0x2C, 0x03, 0x03, 0x19, 0x64]
    )
    # The H6022 has no native CT command, so CT falls to the plain-RGB kelvin->RGB path (0x0d), not 2c.
    h6022_ct = ble_codec.encode_command(_item("colorwc", {"colorTemInKelvin": 2700}), "H6022", ic=1)
    assert h6022_ct[0][:3] == bytes([0x33, 0x05, 0x0D])
    assert h6022_ct == [ble_codec.color(ble_codec.kelvin_to_rgb(2700), "H6022")]


def test_colour_encoders_use_documented_modes() -> None:
    # Default manual colour is 33 05 02 (NOT 0x04, which is the scene command).
    assert ble_codec.color({"r": 255, "g": 0, "b": 0})[:3] == bytes([0x33, 0x05, 0x02])
    seg = ble_codec.segment_color({"r": 1, "g": 2, "b": 3}, left=0xFF, right=0x7F)
    assert seg[:3] == bytes([0x33, 0x05, 0x0B]) and seg[6] == 0xFF and seg[7] == 0x7F
    # The H6052's manual-colour submode is 0x0d (CONFIRMED on hardware; 0x02/0x0b are ignored).
    assert ble_codec.COLOR_SUBMODE["H6052"] == 0x0D
    assert ble_codec.color({"r": 255, "g": 0, "b": 0}, sku="H6052")[:6] == bytes([0x33, 0x05, 0x0D, 0xFF, 0x00, 0x00])


def test_pinned_submode_beats_rgbic_classification() -> None:
    # The H6052's Platform API caps include segment instances, so is_rgbic() -> ic=1; but its colour
    # submode is pinned from hardware (0x0d), and the pin must win over the ic heuristic: plain-RGB
    # colour + kelvin->RGB CT, NOT the RGBIC fall-back / native-CT path.
    colour = ble_codec.encode_command(
        _item("colorwc", {"color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0}), "H6052", ic=1
    )
    assert colour == [ble_codec.color({"r": 255, "g": 0, "b": 0}, "H6052")]
    assert colour[0][:3] == bytes([0x33, 0x05, 0x0D])
    ct = ble_codec.encode_command(
        _item("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 4000}), "H6052", ic=1
    )
    assert ct == [ble_codec.color(ble_codec.kelvin_to_rgb(4000), "H6052")]  # not ct_native


async def test_await_frame_skips_short_frames() -> None:
    # A short/garbage notification must be ignored, not fed to the AES decryptor (which would raise
    # and escape the handshake's narrow except). The valid reply that follows is still returned.
    import asyncio

    from custom_components.govee_connect.ble import _await_frame

    key = bytes(range(16))
    reply = ble_codec.frame(ble_codec.HANDSHAKE_PREFIX, 0x01, list(range(17)))
    q: asyncio.Queue[bytes] = asyncio.Queue()
    q.put_nowait(b"\x01\x02\x03")  # too short for AES-ECB
    q.put_nowait(ble_codec.encrypt_frame(reply, key))
    got = await _await_frame(q, key, ble_codec.HANDSHAKE_PREFIX, 0x01, timeout=1.0)
    assert got == reply


async def test_handshake_requires_the_finish_stage_ack(monkeypatch: pytest.MonkeyPatch) -> None:
    # The two-stage 0xE7 handshake must fail (-> fall back) if the FINISH stage (0x02) never replies:
    # returning the session key anyway would write frames the device silently ignores, yet report them
    # sent. Stage 1 supplies the key; stage 2 must still be acknowledged.
    import asyncio

    from custom_components.govee_connect import ble as ble_mod
    from custom_components.govee_connect.ble import BleClient

    reply = ble_codec.frame(ble_codec.HANDSHAKE_PREFIX, 0x01, list(range(17)))

    class _FakeClient:
        async def write_gatt_char(self, char: str, data: bytes, response: bool = False) -> None:
            return None

    client = BleClient.__new__(BleClient)  # _handshake uses no instance state
    q: asyncio.Queue[bytes] = asyncio.Queue()

    async def finish_times_out(_q: Any, _k: bytes, _p: int, op: int, timeout: float = 6.0) -> bytes | None:
        return reply if op == 0x01 else None  # stage 1 ok, stage 2 silent

    monkeypatch.setattr(ble_mod, "_await_frame", finish_times_out)
    assert await client._handshake(_FakeClient(), q) is None  # type: ignore[arg-type]

    async def both_ack(_q: Any, _k: bytes, _p: int, op: int, timeout: float = 6.0) -> bytes | None:
        return reply

    monkeypatch.setattr(ble_mod, "_await_frame", both_ack)
    assert await client._handshake(_FakeClient(), q) == ble_codec.session_key(reply)  # type: ignore[arg-type]


def test_known_requires_a_recent_advert() -> None:
    # known() must mean "advertised recently", not "ever advertised" — else a departed device keeps
    # being routed to BLE and costs a connect timeout. (BleClient here is the real class; the fakes
    # fixture that swaps it for FakeBle isn't active in this module.)
    import time

    from custom_components.govee_connect.ble import SEEN_FRESH_S, BleClient

    client = BleClient(None, lambda *_a: None)  # type: ignore[arg-type]
    now = time.monotonic()
    client._seen["AA:BB:CC:DD:EE:FF"] = {"sku": "H6052", "at": now, "encrypted": None}
    client._seen["11:22:33:44:55:66"] = {"sku": "H6052", "at": now - SEEN_FRESH_S - 10, "encrypted": None}
    assert client.known("aa:bb:cc:dd:ee:ff")  # fresh advert, case-insensitive
    assert not client.known("11:22:33:44:55:66")  # advertised too long ago
    assert not client.known("00:00:00:00:00:00")  # never seen


def test_advert_matches_configured_device_by_mac() -> None:
    # Through ESP32 proxies / passive scans a Govee advert often has no name and no …1910 service, so
    # matching by the configured device's MAC is what lets us see it at all.
    import time
    from types import SimpleNamespace

    from custom_components.govee_connect.ble import BleClient

    found: list[tuple[str, str | None]] = []
    client = BleClient(None, lambda *_a: None, lambda addr, sku: found.append((addr, sku)))  # type: ignore[arg-type]
    client.watch(["AA:BB:CC:DD:EE:FF"])
    now = time.monotonic()
    nameless = SimpleNamespace(address="aa:bb:cc:dd:ee:ff", name=None, service_uuids=[], time=now)
    client._advert(nameless, None)  # type: ignore[arg-type]
    assert client.known("AA:BB:CC:DD:EE:FF") and found == [("AA:BB:CC:DD:EE:FF", None)]
    other = SimpleNamespace(address="11:22:33:44:55:66", name=None, service_uuids=[], time=now)
    client._advert(other, None)  # type: ignore[arg-type]
    assert not client.known("11:22:33:44:55:66")  # not ours, no name/service -> ignored


def test_advert_matches_fan_on_base_mac_plus_one() -> None:
    # Govee fans advertise on their base MAC + 1 (lights match exactly). We register under the
    # device-id (canonical) address but remember the real one to connect to.
    import time
    from types import SimpleNamespace

    from custom_components.govee_connect.ble import BleClient

    found: list[str] = []
    client = BleClient(None, lambda *_a: None, lambda addr, _sku: found.append(addr))  # type: ignore[arg-type]
    client.watch(["02:00:00:00:00:10", "02:00:00:00:00:20"], fan_macs=["02:00:00:00:00:10"])
    now = time.monotonic()
    fan = SimpleNamespace(address="02:00:00:00:00:11", name="ihoment_H7111_0011", service_uuids=[], time=now)
    client._advert(fan, None)  # type: ignore[arg-type]
    assert client.known("02:00:00:00:00:10") and found == ["02:00:00:00:00:10"]  # +1 advert -> base
    assert client._seen["02:00:00:00:00:10"]["addr"] == "02:00:00:00:00:11"  # connect to the real address
    # A light (not in fan_macs) must NOT match a neighbour one MAC away.
    neighbour = SimpleNamespace(address="02:00:00:00:00:21", name=None, service_uuids=[], time=now)
    client._advert(neighbour, None)  # type: ignore[arg-type]
    assert not client.known("02:00:00:00:00:20")  # the light is not falsely matched


def test_known_backs_off_after_a_failed_connect() -> None:
    # A device whose connect just failed (e.g. Govee one-central / status 133) is skipped for the
    # cooldown, so control falls straight to LAN/API instead of restalling on BLE every command.
    import time

    from custom_components.govee_connect.ble import FAIL_COOLDOWN_S, BleClient

    client = BleClient(None, lambda *_a: None)  # type: ignore[arg-type]
    now = time.monotonic()
    mac = "AA:BB:CC:DD:EE:FF"
    client._seen[mac] = {"sku": "H7111", "at": now, "encrypted": None}
    assert client.known(mac)
    client._failed[mac] = now  # a connect just failed
    assert not client.known(mac)  # skipped during the cooldown
    client._failed[mac] = now - FAIL_COOLDOWN_S - 1  # cooldown elapsed
    assert client.known(mac)  # eligible again


def test_mac_of_takes_the_last_six_octets() -> None:
    # The Govee device id is a 2-octet prefix + the 6-octet BLE MAC (confirmed vs proxy advertisements).
    assert ble_codec.mac_of("aa:bb:cc:dd:ee:ff:60:52") == "CC:DD:EE:FF:60:52"
    assert ble_codec.mac_of("AA:BB:CC:DD:EE:FF") == "AA:BB:CC:DD:EE:FF"  # a bare MAC is returned as-is


def test_encrypted_session_round_trip() -> None:
    # AES-ECB(0:16) + RC4(16:20) under a session key is reversible, and a handshake reply yields a key.
    key = bytes(range(16))
    f = ble_codec.power(True)
    assert ble_codec.decrypt_frame(ble_codec.encrypt_frame(f, key), key) == f
    hs = ble_codec.handshake_frame(0x01)
    assert len(hs) == 20 and hs[0] == ble_codec.HANDSHAKE_PREFIX and hs[1] == 0x01 and ble_codec.frame_ok(hs)
    # The session key is bytes 2..18 of a decrypted 0xE7/0x01 reply.
    reply = ble_codec.frame(ble_codec.HANDSHAKE_PREFIX, 0x01, list(range(17)))
    assert ble_codec.session_key(reply) == bytes(range(17))[:16]


def test_parse_notify_reads_power_and_brightness() -> None:
    assert ble_codec.parse_notify(bytes.fromhex("aa0101" + "00" * 16 + "aa")) == {"onOff": 1}
    assert ble_codec.parse_notify(bytes.fromhex("aa0100" + "00" * 16 + "ab")) == {"onOff": 0}
    assert ble_codec.parse_notify(bytes.fromhex("aa0430" + "00" * 16 + "9e")) == {"brightness": 0x30}


def test_parse_notify_ignores_echoes_and_colour() -> None:
    assert ble_codec.parse_notify(bytes.fromhex("330100" + "00" * 16 + "32")) == {}
    assert ble_codec.parse_notify(bytes.fromhex("aa05041b0000" + "00" * 13 + "b0")) == {}
    assert ble_codec.parse_notify(b"") == {}
