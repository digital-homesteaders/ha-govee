"""Govee BLE transport: discover devices advertising, and send 20-byte command frames to the
control characteristic, reading state back from its notifications.

Unlike `lan.py`/`iot.py`, this transport must use Home Assistant's Bluetooth stack (so it shares the
host adapter and any ESP32 Bluetooth proxies). It imports `homeassistant.components.bluetooth`
*lazily* (inside the methods that use it) so the module loads without pulling in the whole bluetooth
component chain — matching the coordinator, which only imports `BleClient` when BLE is enabled.
The wire protocol itself is HA-free in `ble_codec.py`.

GATT (confirmed on hardware, docs/ble-design.md §2): control service …1910, write char …2b11
(write-without-response), notify char …2b10. Fans and newer lights also expose an encrypted service
(…fe00): their frames are wrapped in the V1 AES/RC4 session (a two-stage 0xE7 handshake yields a
per-connection key). `command()` runs the handshake and the wrapping transparently; the frame crypto
lives in `ble_codec` (scheme ported from jnstockley/govee_ble_client, MIT — see NOTICE).

A device's BLE address is the last six octets of its Govee device id, which is a 2-octet prefix
followed by the 6-octet MAC (`AA:BB:CC:DD:EE:FF:60:52` -> `CC:DD:EE:FF:60:52`); see
`ble_codec.mac_of`. Fans advertise on their base MAC + 1, so `_match_wanted` recovers the base.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from bleak import BleakClient
from bleak.exc import BleakError
from bleak_retry_connector import establish_connection
from homeassistant.core import HomeAssistant

from . import ble_codec

if TYPE_CHECKING:
    from homeassistant.components import bluetooth

_LOGGER = logging.getLogger(__name__)

SVC_CONTROL = "00010203-0405-0607-0809-0a0b0c0d1910"
CHAR_WRITE = "00010203-0405-0607-0809-0a0b0c0d2b11"
CHAR_NOTIFY = "00010203-0405-0607-0809-0a0b0c0d2b10"
# Presence of this service marks a device whose control channel uses the encrypted V1 session
# (handled transparently by command()); its absence does not guarantee plaintext (some fans lack it).
SVC_ENCRYPTED = "02f00000-0000-0000-0000-00000000fe00"

# A device counts as "in range" for routing only if it advertised within this window (adverts from a
# connectable Govee device arrive every few seconds; a departed one must stop being chosen for BLE).
SEEN_FRESH_S = 180.0
# After a connect fails, skip BLE for this device (route to the next transport) for this long, so a
# flaky link or Govee's one-central limit can't stall EVERY command for a device that lives on LAN/API.
FAIL_COOLDOWN_S = 90.0
# Hard cap on one connect attempt, and how many times bleak_retry_connector may retry inside it: a
# failing Govee/ESP32 connect (status 133) must give up fast and fall back, not hang the command.
CONNECT_TIMEOUT_S = 8.0
CONNECT_ATTEMPTS = 2
# Hard cap on everything AFTER the connect (notify subscribe, the two-stage handshake, the frame
# writes and the read-back listen) so a link that connects but then stalls a write or notify can't
# hang the HA service call. Covers the worst legitimate encrypted command (handshake 2×_await_frame
# + writes + LISTEN_S) with headroom; a true stall is cut off and falls back.
OP_TIMEOUT_S = 15.0
# How long to keep a connection open after a command, to catch the state notifications.
LISTEN_S = 1.0
# Gap between frames on one connection.
FRAME_GAP_S = 0.12


mac_of = ble_codec.mac_of  # re-exported: the BLE MAC from a Govee device id


class BleClient:
    """Advertisement discovery + connect/write/notify, keyed by BLE MAC address."""

    def __init__(
        self,
        hass: HomeAssistant,
        on_status: Callable[[str, dict[str, Any]], None],
        on_found: Callable[[str, str | None], None] | None = None,
    ) -> None:
        self._hass = hass
        self._on_status = on_status
        self._on_found = on_found
        self._unsub: Callable[[], None] | None = None
        # address -> {"sku": str|None, "at": float, "encrypted": bool|None}
        self._seen: dict[str, dict[str, Any]] = {}
        self._failed: dict[str, float] = {}  # address -> monotonic time of the last connect failure
        self._wanted: set[str] = set()  # BLE addresses of configured devices (matched regardless of name)
        self._fan_wanted: set[str] = set()  # subset that are fans (they advertise on their base MAC + 1)
        self._logged_govee: set[str] = set()  # addresses we've already logged a Govee-named advert for
        self._locks: dict[str, asyncio.Lock] = {}

    def watch(self, macs: Iterable[str], fan_macs: Iterable[str] = ()) -> None:
        """The BLE addresses of this account's devices. An advert from one of these is registered even
        when it carries no name and no control-service UUID — which is the norm through ESP32 proxies /
        passive scans (the name arrives only in an active-scan response, and the …1910 service is a GATT
        service discovered after connecting, not advertised). `fan_macs` are the fan subset: fans
        advertise on their base MAC + 1, so only those get the +1 tolerance (lights match exactly, which
        avoids falsely matching a neighbouring device whose MAC is one away)."""
        self._wanted = {m.upper() for m in macs}
        self._fan_wanted = {m.upper() for m in fan_macs}
        _LOGGER.debug("Govee BLE: watching %d device address(es): %s", len(self._wanted), ", ".join(sorted(self._wanted)))

    # ---------------------------------------------------------------- discovery

    async def start(self) -> bool:
        """Begin passive advertisement discovery. Returns False (BLE stays off) only if the Bluetooth
        integration isn't set up at all. A *zero* connectable-scanner count is NOT fatal: ESP32 proxies
        (and USB adapters) commonly come online a few seconds after this integration sets up, so bailing
        on the count at a cold boot would wrongly disable BLE for the whole session. The callback simply
        receives nothing until a scanner exists, then picks devices up as the proxies connect."""
        try:
            from homeassistant.components import bluetooth
        except ImportError:
            return False
        try:
            self._unsub = bluetooth.async_register_callback(
                self._hass,
                self._advert,
                {"connectable": True},
                bluetooth.BluetoothScanningMode.PASSIVE,
            )
        except (RuntimeError, KeyError):  # the Bluetooth integration itself isn't set up
            return False
        if not bluetooth.async_scanner_count(self._hass, connectable=True):
            _LOGGER.debug("Govee BLE: no connectable adapter/proxy online yet; will use them as they connect")
        return True

    def stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None

    @property
    def running(self) -> bool:
        return self._unsub is not None

    def _match_wanted(self, addr: str) -> str | None:
        """The configured (device-id-derived) address this advert belongs to: an exact match, or — for
        a FAN only — the base MAC of a +1 advert (fans advertise on base MAC + 1). Restricting the +1 to
        known fans keeps a light from falsely matching a neighbouring device one MAC away. Returns the
        canonical (device-id) address so the coordinator keeps matching by it, or None if not ours."""
        if addr in self._wanted:
            return addr
        octets = addr.split(":")
        try:
            n = int("".join(octets), 16) - 1  # the fan's base MAC (advert = base + 1), borrowing across octets
        except ValueError:
            return None
        base = ":".join(f"{(n >> (8 * (len(octets) - 1 - i))) & 0xFF:02X}" for i in range(len(octets)))
        return base if base in self._fan_wanted else None

    def _advert(self, info: bluetooth.BluetoothServiceInfoBleak, change: Any) -> None:
        addr = info.address.upper()
        name = info.name or ""
        sku = _sku_from_name(name)
        canon = self._match_wanted(addr)  # the device-id address this advert belongs to (±1 for fans)
        # Diagnostic: log the first advert from each Govee-named device a proxy hears, with its real
        # address, even if our filter would drop it — to tell "out of range" from a MAC mismatch.
        low = name.lower()
        if ("govee" in low or "ihoment" in low) and addr not in self._logged_govee:
            self._logged_govee.add(addr)
            _LOGGER.debug("Govee BLE: heard advert %s name=%r sku=%s matched=%s", addr, name, sku, canon)
        # Keep an advert from one of our devices (matched by address) always; otherwise only if it
        # looks like a Govee device by name or the control service (for discovery/logging).
        if canon is None and sku is None and SVC_CONTROL not in {u.lower() for u in info.service_uuids}:
            return
        key = canon or addr  # store under the device-id address; remember the real one to connect to
        prev = self._seen.get(key)
        self._seen[key] = {"addr": addr, "sku": sku or (prev or {}).get("sku"), "at": info.time, "encrypted": (prev or {}).get("encrypted")}
        if self._on_found and prev is None:
            self._on_found(key, sku)

    def known(self, mac: str) -> bool:
        """True if this address advertised recently enough to be worth a connect attempt AND isn't in a
        post-failure cooldown. The `_seen` set never forgets a device, so without a freshness window a
        long-departed device would still be routed to BLE; and a device whose connect just failed is
        skipped for FAIL_COOLDOWN_S so control falls to LAN/API at once instead of restalling on BLE."""
        mac = mac.upper()
        seen = self._seen.get(mac)
        if seen is None or (time.monotonic() - seen["at"]) > SEEN_FRESH_S:
            return False
        failed = self._failed.get(mac)
        return failed is None or (time.monotonic() - failed) >= FAIL_COOLDOWN_S

    # ---------------------------------------------------------------- commands

    def _lock(self, mac: str) -> asyncio.Lock:
        return self._locks.setdefault(mac.upper(), asyncio.Lock())

    async def command(self, mac: str, frames: list[bytes], *, read_back: bool = True, encrypted_hint: bool = False) -> bool:
        """Connect, write each frame, then (optionally) query and listen for the state reply. Encrypted
        devices get the V1 handshake first and every frame wrapped. `encrypted_hint` forces the handshake
        for models that need it but don't advertise the …fe00 service (the fans) — without it their
        plaintext frames would be silently ignored yet reported as sent. Returns True if written."""
        from homeassistant.components import bluetooth

        mac = mac.upper()
        async with self._lock(mac):
            entry = self._seen.get(mac)
            addr = entry.get("addr", mac) if entry else mac  # connect to the real advertised address
            device = bluetooth.async_ble_device_from_address(self._hass, addr, connectable=True)
            if device is None:
                _LOGGER.debug("Govee BLE: %s not in range", mac)
                return False
            try:
                client = await asyncio.wait_for(
                    establish_connection(BleakClient, device, addr, max_attempts=CONNECT_ATTEMPTS),
                    CONNECT_TIMEOUT_S,
                )
            except (BleakError, TimeoutError) as err:
                self._failed[mac] = time.monotonic()  # back off so the next command doesn't restall here
                _LOGGER.debug("Govee BLE: connect to %s failed (%s); skipping BLE for %ds", mac, err, int(FAIL_COOLDOWN_S))
                return False
            self._failed.pop(mac, None)  # connected: clear any back-off

            async def _run() -> bool:
                queue: asyncio.Queue[bytes] = asyncio.Queue()
                encrypted = self._is_encrypted(client, mac) or encrypted_hint
                key: bytes | None = None
                handshaking = encrypted  # True ONLY while awaiting the raw E7 handshake replies

                def handler(_c: Any, data: bytearray) -> None:
                    buf = bytes(data)
                    if len(buf) != ble_codec.FRAME_LEN:
                        return  # not a Govee frame; never hand a short buffer to the AES decryptor
                    if handshaking:
                        queue.put_nowait(buf)  # handshake phase: hand the raw reply to _handshake()
                        return
                    # Plaintext devices (key stays None) report state directly; encrypted ones decrypt.
                    dec = ble_codec.decrypt_frame(buf, key) if key is not None else buf
                    if ble_codec.frame_ok(dec):
                        self._notify(mac, dec)

                try:
                    await client.start_notify(CHAR_NOTIFY, handler)
                except (BleakError, TimeoutError) as err:
                    # No notify channel => no handshake replies and no state read-back. Fatal for an
                    # encrypted device; for plaintext we can still write (fire-and-forget) but can't confirm.
                    if encrypted:
                        _LOGGER.warning("Govee BLE: %s: can't subscribe to notifications (%s); BLE unusable for it", mac, err)
                        return False
                    _LOGGER.debug("Govee BLE: %s: no notify channel (%s); writing without read-back", mac, err)
                    notify_ok = False
                else:
                    notify_ok = True

                if encrypted:
                    key = await self._handshake(client, queue)
                    if key is None:
                        _LOGGER.debug("Govee BLE: %s encrypted handshake failed", mac)
                        return False
                handshaking = False  # subsequent notifications are device state, not handshake

                def wrap(f: bytes) -> bytes:
                    return ble_codec.encrypt_frame(f, key) if key is not None else f

                for f in frames:
                    await client.write_gatt_char(CHAR_WRITE, wrap(f), response=False)
                    await asyncio.sleep(FRAME_GAP_S)
                if read_back and notify_ok:
                    for q in ble_codec.QUERY_ALL:
                        await client.write_gatt_char(CHAR_WRITE, wrap(q), response=False)
                        await asyncio.sleep(FRAME_GAP_S)
                    await asyncio.sleep(LISTEN_S)
                return True

            try:
                # One deadline over the whole post-connect body: a connected-but-stalled write or
                # notify can't hang the awaiting service call past OP_TIMEOUT_S (the connect has its own).
                return await asyncio.wait_for(_run(), OP_TIMEOUT_S)
            except (BleakError, TimeoutError) as err:
                _LOGGER.debug("Govee BLE: command to %s failed: %s", mac, err)
                return False
            finally:
                with contextlib.suppress(BleakError, TimeoutError, EOFError):
                    await client.disconnect()

    async def query(self, mac: str) -> bool:
        """Read current state over BLE (no control change)."""
        return await self.command(mac, [], read_back=True)

    async def _handshake(self, client: BleakClient, queue: asyncio.Queue[bytes]) -> bytes | None:
        """Two-stage 0xE7 handshake under the public key; returns the per-session key or None."""
        try:
            await client.write_gatt_char(CHAR_WRITE, ble_codec.encrypt_frame(ble_codec.handshake_frame(0x01), ble_codec.PUBLIC_KEY), response=False)
            reply = await _await_frame(queue, ble_codec.PUBLIC_KEY, ble_codec.HANDSHAKE_PREFIX, 0x01)
            if reply is None:
                return None
            skey = ble_codec.session_key(reply)
            await client.write_gatt_char(CHAR_WRITE, ble_codec.encrypt_frame(ble_codec.handshake_frame(0x02), ble_codec.PUBLIC_KEY), response=False)
            # The device must acknowledge the finish stage before it will accept commands; if it times
            # out, fail the handshake (-> fall back) rather than write frames it will silently ignore.
            if await _await_frame(queue, ble_codec.PUBLIC_KEY, ble_codec.HANDSHAKE_PREFIX, 0x02) is None:
                return None
            return skey
        except (BleakError, TimeoutError):
            return None

    def _is_encrypted(self, client: BleakClient, mac: str) -> bool:
        enc = any(s.uuid.lower() == SVC_ENCRYPTED for s in client.services)
        if mac in self._seen:
            self._seen[mac]["encrypted"] = enc
        return enc

    def _notify(self, mac: str, data: bytes) -> None:
        state = ble_codec.parse_notify(data)
        if state:
            self._on_status(mac, state)


async def _await_frame(queue: asyncio.Queue[bytes], key: bytes, prefix: int, op: int, timeout: float = 6.0) -> bytes | None:
    """Wait for a queued notification that decrypts (with `key`) to a valid frame starting prefix/op."""
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        try:
            raw = await asyncio.wait_for(queue.get(), timeout=max(0.01, end - loop.time()))
        except TimeoutError:
            return None
        if len(raw) != ble_codec.FRAME_LEN:
            continue  # a short/garbage notify is not a handshake reply (and would break the decryptor)
        dec = ble_codec.decrypt_frame(raw, key)
        if ble_codec.frame_ok(dec) and len(dec) >= 2 and dec[0] == prefix and dec[1] == op:
            return dec
    return None


def _sku_from_name(name: str) -> str | None:
    m = re.search(r"\bH[0-9A-Fa-f]{4}\b", name)
    return m.group(0).upper() if m else None
