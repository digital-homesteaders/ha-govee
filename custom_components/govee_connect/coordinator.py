"""One coordinator per Govee account: the port of hubitat-govee's app logic.

Discovery, the live MQTT connection, LAN control, the Platform API, command routing with
confirmation and fall-back, health, scene lists and learning each light's mode numbers.
Routing for each command: the LAN (when the light answers scans), else MQTT, else the API.
A LAN or MQTT command counts only once the light reports the new value; otherwise it goes
the next way, and repeated misses pause that way for the device.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import logging
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from . import ble_codec, mapping, scenes
from .api import (
    AccountClient,
    GoveeError,
    GoveeKeyRejected,
    GoveeTokenExpired,
    PlatformClient,
)
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_TOPIC,
    CONF_BLE,
    CONF_CLIENT_ID,
    CONF_IOT,
    CONF_LAN,
    CONF_POLL_MINUTES,
    CONF_TOKEN,
    CONFIRM_QUERY_S,
    CONFIRM_TIMEOUT_S,
    DEFAULT_POLL_MINUTES,
    DISCOVERY_MAX_AGE_S,
    DOMAIN,
    FAN_REFRESH_BLE_S,
    FAN_REFRESH_S,
    FLASH_S,
    IOT_MISSES_TO_API,
    IOT_RETRY_S,
    KIND_FAN,
    KIND_LIGHT,
    LAN_CONFIRM_S,
    LAN_MISSES_OFF,
    LAN_OFF_S,
    LAN_READS,
    LAN_REREAD_S,
    LAN_SCAN_S,
    LAN_STALE_S,
    LAN_TIMEOUT_S,
    LAN_TRUST_S,
    MODE_LEARN_MAX_S,
    MODE_LEARN_MIN_S,
    MODE_QUERY_S,
    PROBE_WAIT_S,
    QUERY_ANSWER_S,
    QUIET_S,
    SCENES_RETRY_S,
    STATUS_ANSWERS_TO_TRUST,
    STATUS_QUERY_S,
    STORAGE_VERSION,
    TYPE_KIND,
)
from .iot import IotClient, tls_context
from .lan import LanClient

if TYPE_CHECKING:
    from .ble import BleClient

_LOGGER = logging.getLogger(__name__)

type GoveeConfigEntry = ConfigEntry[GoveeCoordinator]

# Colour and colour temperature are one setting on the light: a command for one replaces the other.
_PARTNER = {"color": "colorTemInKelvin", "colorTemInKelvin": "color"}


def _overlap(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two commands' expected values touch the same setting."""
    keys = set(b) | {_PARTNER[k] for k in b if k in _PARTNER}
    return bool(set(a) & keys)


@dataclass
class GoveeDevice:
    """One light or fan on the account, with what the coordinator keeps for it in memory."""

    id: str
    sku: str
    name: str
    kind: str
    topic: str | None = None
    caps: dict[str, Any] = field(default_factory=dict)
    state: dict[str, Any] = field(default_factory=dict)
    online: bool | None = None
    transport: str | None = None
    scenes: list[list[Any]] = field(default_factory=list)
    # When it last reported (MQTT or LAN), when it was asked since, and status answers counted.
    last_iot: float | None = None
    probed: float | None = None
    answers: int = 0
    answers_probe: float | None = None
    last_mode: str | None = None
    mode_intent: dict[str, Any] | None = None
    # Unconfirmed LAN/MQTT commands, and the latest value sent per key.
    pending: list[dict[str, Any]] = field(default_factory=list)
    intent: dict[str, Any] = field(default_factory=dict)
    # Optimistic per-zone state for multi-zone lights (H60B0 side/ripple): the device reports only
    # aggregate state, so what each zone was last set to is tracked here (keyed by zone name).
    zones: dict[str, dict[str, Any]] = field(default_factory=dict)
    iot_misses: int = 0
    lan_misses: int = 0
    lan_off: float | None = None
    flash_task: asyncio.Task[None] | None = None

    @property
    def short_id(self) -> str:
        return "..." + self.id[-5:]

    def merge(self, changes: dict[str, Any]) -> None:
        self.state.update(changes)


class GoveeCoordinator(DataUpdateCoordinator[None]):
    """Holds the account's devices. Pushes call async_update_listeners; the poll reads quiet devices."""

    config_entry: GoveeConfigEntry

    def __init__(self, hass: HomeAssistant, entry: GoveeConfigEntry, account: AccountClient, platform: PlatformClient | None) -> None:
        minutes = int(entry.options.get(CONF_POLL_MINUTES, DEFAULT_POLL_MINUTES))
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}", update_interval=timedelta(minutes=minutes))
        self.account = account
        self.platform = platform
        if platform:
            platform.on_key_rejected = self.async_update_listeners
        self.lan_enabled = bool(entry.options.get(CONF_LAN, True))
        self.ble_enabled = bool(entry.options.get(CONF_BLE, False))
        self.devices: dict[str, GoveeDevice] = {}
        self.unsupported: list[str] = []
        self.needs_sign_in = False
        self.iot: IotClient | None = None
        self.lan: LanClient | None = None
        self.ble: BleClient | None = None
        self._ble_macs: dict[str, str] = {}  # BLE MAC -> device id
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self._data: dict[str, Any] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._lan_ips: dict[str, str] = {}
        self._libs: dict[str, dict[str, Any]] = {}
        self._lib_fetching: dict[str, float] = {}
        # While a BLE command reads state back, the keys its notifications confirm (so an API-fallback
        # failure in the same command can't roll those confirmed values back). None outside a command.
        # Per-command BLE read-back collectors, keyed by device MAC, so concurrent BLE commands to
        # different devices don't clobber each other's confirmed-key sets (see _send_ble / _report).
        self._ble_readback: dict[str, set[str]] = {}
        self._scenes_tried: dict[str, float] = {}
        self._health_from: float | None = None
        self._unsub: list[Callable[[], None]] = []
        self._lib_failed: dict[str, float] = {}
        self._closing = False
        self._now: Callable[[], float] = time.time

    # ================================================================ persisted data

    def _saved(self, key: str) -> dict[str, Any]:
        return self._data.setdefault(key, {})  # type: ignore[no-any-return]

    def _save(self) -> None:
        self._store.async_delay_save(lambda: self._data, 10)

    # ================================================================ setup and shutdown

    async def _async_setup(self) -> None:
        self._data = await self._store.async_load() or {}
        for dev_id, d in self._saved("devices").items():
            self.devices[dev_id] = self._make_device(dev_id, d)
        try:
            await self.async_discover()
        except GoveeTokenExpired:
            self._token_expired()
        except GoveeError as err:
            if not self.devices:
                raise ConfigEntryNotReady(f"Govee's device list failed: {err}") from err
            _LOGGER.warning("Govee: the device list failed (%s); using the devices found before", err)
        self._health_from = self._now()
        await self._start_iot()
        if self.lan_enabled:
            await self._start_lan()
        if self.ble_enabled:
            await self._start_ble()
        self._unsub.append(async_track_time_interval(self.hass, self._hourly, timedelta(hours=1)))
        self._unsub.append(async_track_time_interval(self.hass, self._status_query_all, timedelta(seconds=STATUS_QUERY_S)))
        self._spawn(self._load_scenes(), "scenes")

    def _make_device(self, dev_id: str, d: dict[str, Any]) -> GoveeDevice:
        dev = GoveeDevice(dev_id, d.get("sku") or "", d.get("name") or d.get("sku") or dev_id, d["kind"], d.get("topic"), d.get("caps") or {})
        dev.scenes = mapping.combine_scene_lists(self._saved("scenes").get(dev_id) or {})
        return dev

    async def _start_iot(self) -> None:
        data = self.config_entry.data
        iot = data.get(CONF_IOT) or {}
        topic = data.get(CONF_ACCOUNT_TOPIC)
        if not topic or not (iot.get("p12") or iot.get("cert_pem")):
            _LOGGER.warning("Govee: no device certificate; there's no live connection until you sign in again")
            return
        try:
            ctx = await self.hass.async_add_executor_job(tls_context, iot)
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Govee: couldn't read the device certificate: %s", err)
            return
        account_id = data.get(CONF_ACCOUNT_ID)
        client_id = f"AP/{account_id}/{data[CONF_CLIENT_ID]}" if account_id else data[CONF_CLIENT_ID]
        self.iot = IotClient(str(iot.get("endpoint") or ""), client_id, topic, ctx, self._iot_message, self._iot_connection)
        self.iot.start()

    async def _start_lan(self) -> None:
        if self.hass.config_entries.async_entries("govee_light_local"):
            _LOGGER.warning(
                "Govee: Home Assistant's Govee lights local integration also listens on UDP port 4002; on Linux "
                "each direct reply reaches only one of them, so some lights may not be found or confirmed on the LAN. "
                "Use one of the two for LAN control"
            )
        self.lan = LanClient(self._lan_found, self._lan_status)
        try:
            await self.lan.start()
        except OSError as err:
            _LOGGER.warning("Govee: couldn't open the LAN socket (port 4002): %s", err)
            self.lan = None
            return
        self.lan.scan()
        self._unsub.append(async_track_time_interval(self.hass, self._scan_lan, timedelta(seconds=LAN_SCAN_S)))

    @callback
    def _scan_lan(self, _now: Any = None) -> None:
        if self.lan:
            self.lan.scan()

    async def _start_ble(self) -> None:
        """Start BLE discovery over Home Assistant's Bluetooth stack, if it's available. Optional:
        a missing/unset Bluetooth stack just leaves BLE off (lights/fans still work on LAN/IoT/API)."""
        try:
            from .ble import BleClient
        except ImportError as err:
            _LOGGER.warning("Govee: BLE is enabled but the Bluetooth stack isn't available: %s", err)
            return
        client = BleClient(self.hass, self._ble_status, self._ble_found)
        # Set the address match set BEFORE start(): HA replays its already-known adverts to the callback
        # the moment it's registered, so if `watch()` ran afterwards we'd miss every device HA already saw.
        client.watch(*self._ble_watch_macs())
        if not await client.start():
            _LOGGER.warning("Govee: BLE is enabled but no connectable Bluetooth adapter/proxy is set up")
            return
        self.ble = client
        _LOGGER.debug("Govee: BLE discovery started")

    def _ble_watch_macs(self) -> tuple[list[str], list[str]]:
        """(all device BLE addresses, the fan subset). Fans advertise on their base MAC + 1, so the
        client only applies the +1 tolerance to them."""
        macs = [ble_codec.mac_of(d.id) for d in self.devices.values()]
        fans = [ble_codec.mac_of(d.id) for d in self.devices.values() if d.kind == KIND_FAN]
        return macs, fans

    def _watch_ble(self) -> None:
        """Tell the BLE client which addresses are ours, so it registers their adverts by MAC even when
        the advert carries no name/service (the usual case through proxies). Refreshed after discovery."""
        if self.ble:
            self.ble.watch(*self._ble_watch_macs())

    def _dev_by_mac(self, mac: str) -> GoveeDevice | None:
        mac = mac.upper()
        dev = self.devices.get(self._ble_macs.get(mac, ""))
        if dev is None:
            for d in self.devices.values():
                if ble_codec.mac_of(d.id) == mac:
                    self._ble_macs[mac] = d.id
                    return d
            return None
        return dev

    @callback
    def _ble_found(self, mac: str, sku: str | None) -> None:
        dev = self._dev_by_mac(mac)
        if dev is not None:
            _LOGGER.debug("Govee: %s reachable over BLE (%s)", dev.name, mac)
        else:
            # Heard a Govee device a proxy can reach, but its BLE address doesn't match any configured
            # device's id prefix — a device-id -> MAC mismatch (vs. simply out of range = no line at all).
            _LOGGER.debug("Govee: BLE heard %s (%s) but it matches no configured device", mac, sku or "?")

    @callback
    def _ble_status(self, mac: str, state: dict[str, Any]) -> None:
        dev = self._dev_by_mac(mac)
        if dev is not None:
            self._report(dev, state, "ble")

    async def async_shutdown(self) -> None:
        # The transports first: a report arriving while they stop must not set new timers.
        self._closing = True
        if self.lan:
            self.lan.stop()
        if self.ble:
            self.ble.stop()
        if self.iot:
            await self.iot.stop()
        for unsub in self._unsub:
            unsub()
        self._unsub.clear()
        for handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        for dev in self.devices.values():
            if dev.flash_task:
                dev.flash_task.cancel()
        await super().async_shutdown()
        await self._store.async_save(self._data)

    def _spawn(self, coro: Coroutine[Any, Any, Any], name: str) -> None:
        if self._closing:
            coro.close()
            return
        self.config_entry.async_create_background_task(self.hass, coro, f"{DOMAIN} {name}")

    def _later(self, name: str, delay: float, func: Callable[[], Any]) -> None:
        """Run `func` after `delay` seconds, replacing any timer of the same name (Hubitat's overwrite)."""
        old = self._timers.pop(name, None)
        if old:
            old.cancel()
        if self._closing:
            return

        def fire() -> None:
            self._timers.pop(name, None)
            func()

        self._timers[name] = self.hass.loop.call_later(delay, fire)

    # ================================================================ discovery

    def _token_expired(self) -> None:
        if not self.needs_sign_in:
            _LOGGER.warning("Govee: the sign-in token has expired; devices keep working, sign in again to pick up new ones")
        self.needs_sign_in = True
        self.config_entry.async_start_reauth(self.hass)

    async def async_discover(self) -> None:
        """The account's device list (topics) plus, with an API key, the Platform API's capabilities."""
        found = await self.account.devices(self.config_entry.data[CONF_TOKEN])
        api: dict[str, dict[str, Any]] = {}
        if self.platform and not self.platform.key_rejected:
            try:
                api = {d["device"]: d for d in await self.platform.devices() if d.get("device")}
            except GoveeError as err:
                _LOGGER.warning("Govee: the API device list failed (%s); fan controls need it", err)
        saved = self._saved("devices")
        unsupported = []
        seen = set()
        for d in found:
            a = api.get(d["id"])
            # Without the API's answer, the kind it gave before beats a guess from the model number.
            kind = TYPE_KIND.get(a.get("type", "")) if a else (saved.get(d["id"]) or {}).get("kind") or mapping.guess_kind(d["sku"])
            if not kind:
                unsupported.append(f"{d['name']} ({d['sku']})")
                continue
            seen.add(d["id"])
            entry = {"sku": d["sku"], "name": d["name"], "topic": d["topic"], "kind": kind}
            entry["caps"] = mapping.capability_summary(a.get("capabilities") or []) if a else (saved.get(d["id"]) or {}).get("caps") or {}
            saved[d["id"]] = entry
            dev = self.devices.get(d["id"])
            if dev is None:
                dev = self.devices[d["id"]] = self._make_device(d["id"], entry)
            else:
                dev.sku, dev.name, dev.topic, dev.caps = entry["sku"], entry["name"], entry["topic"], entry["caps"]
                dev.kind = kind
            # Govee's own online flag from the account list seeds health (a live report still wins:
            # health_of weighs the cloud hint last). Offline devices are then skipped by the poll.
            cloud = d.get("online")
            online = self.health_of(dev, cloud if isinstance(cloud, bool) else None)
            if online is not None:
                dev.online = online
        for gone in [i for i in self.devices if i not in seen]:
            _LOGGER.info("Govee: %s is no longer on the account", self.devices[gone].name)
            self.devices.pop(gone)
            saved.pop(gone, None)
        self.unsupported = unsupported
        self.needs_sign_in = False
        self._data["discovered_at"] = self._now()
        self._watch_ble()  # devices may have changed: refresh the BLE address match set
        self._save()
        _LOGGER.info("Govee: found %d device(s)%s", len(self.devices), f", {len(unsupported)} not supported yet" if unsupported else "")

    async def _hourly(self, _now: Any = None) -> None:
        if self.needs_sign_in or self._now() - float(self._data.get("discovered_at") or 0) < DISCOVERY_MAX_AGE_S:
            return
        try:
            await self.async_discover()
        except GoveeTokenExpired:
            self._token_expired()
            return
        except GoveeError as err:
            _LOGGER.warning("Govee: rediscovery failed: %s", err)
            return
        self.async_update_listeners()
        await self._load_scenes(force=True)

    # ================================================================ scenes

    async def _load_scenes(self, force: bool = False) -> None:
        """Each light's scene and DIY scene lists (API key needed); without `force`, only those over a day old."""
        if not self.platform or self.platform.paused:
            return
        at = self._saved("scenes_at")
        jobs = []
        for dev in self.devices.values():
            inst = dev.caps.get("instances") or []
            if dev.kind != KIND_LIGHT or not ({"lightScene", "diyScene"} & set(inst)):
                continue
            if not force and self._now() - float(at.get(dev.id) or 0) < DISCOVERY_MAX_AGE_S:
                continue
            tried = self._scenes_tried.get(dev.id)
            if not force and tried and self._now() - tried < SCENES_RETRY_S:
                continue
            self._scenes_tried[dev.id] = self._now()
            jobs.append(self._load_device_scenes(dev, [k for k, i in (("scene", "lightScene"), ("diy", "diyScene")) if i in inst]))
        if jobs:
            await asyncio.gather(*jobs)
            self.async_update_listeners()

    async def _load_device_scenes(self, dev: GoveeDevice, kinds: list[str]) -> None:
        assert self.platform
        lists = dict(self._saved("scenes").get(dev.id) or {})
        ok = True
        for kind in kinds:
            try:
                parsed = mapping.parse_scene_options(await self.platform.scenes(dev.sku, dev.id, kind), kind)
            except (GoveeError, ValueError, TypeError, AttributeError, KeyError) as err:
                parsed = None
                _LOGGER.warning("Govee: %s: reading its %s failed (%s)", dev.name, "DIY scenes" if kind == "diy" else "scenes", err)
            if parsed is None:
                ok = False
                continue
            lists[kind] = parsed
        self._saved("scenes")[dev.id] = lists
        dev.scenes = mapping.combine_scene_lists(lists)
        if ok:
            self._saved("scenes_at")[dev.id] = self._now()
        self._save()

    def _ensure_library(self, sku: str) -> None:
        """Fetch Govee's scene library for a model, once (it needs no sign-in); a failed fetch waits
        SCENES_RETRY_S before the next try."""
        if not sku or sku in self._libs or self._now() - self._lib_fetching.get(sku, 0) < 60:
            return
        if self._now() - self._lib_failed.get(sku, -SCENES_RETRY_S) < SCENES_RETRY_S:
            return
        self._lib_fetching[sku] = self._now()

        async def fetch() -> None:
            try:
                lib = scenes.scene_library(await self.account.scene_library(sku))
            except (GoveeError, ValueError, TypeError, AttributeError, KeyError) as err:
                self._lib_failed[sku] = self._now()
                _LOGGER.warning("Govee: couldn't fetch the scene library for %s (%s); its scenes use the cloud", sku, err)
                return
            finally:
                self._lib_fetching.pop(sku, None)
            self._lib_failed.pop(sku, None)
            self._libs[sku] = lib
            _LOGGER.info("Govee: scene library for %s: %d scenes can run over the LAN", sku, len(lib["p"]))

        self._spawn(fetch(), f"library {sku}")

    # ================================================================ incoming reports

    @callback
    def _iot_connection(self, up: bool) -> None:
        if up:
            self._spawn(self._status_query_all(), "status query")
        self.async_update_listeners()

    async def _status_query_all(self, _now: Any = None) -> None:
        """Refresh every device over its free channel, LAN-first like command routing: the LAN when it's
        usable (lowest latency, and it works with no internet), otherwise the live MQTT link. This keeps
        the Platform API poll to the devices that can't be read any other way."""
        live = bool(self.iot and self.iot.connected)
        for dev in list(self.devices.values()):
            lan = self._saved("lan").get(dev.id) if self.lan_usable(dev) else None
            if lan and self.lan:
                self.lan.query(lan["ip"])
            elif live and self.iot and dev.topic:
                await self.iot.query_status(dev.topic)

    @callback
    def _iot_message(self, d: dict[str, Any]) -> None:
        dev = self.devices.get(str(d.get("device")))
        if dev is None:
            return
        st = d.get("state") if isinstance(d.get("state"), dict) else None
        _LOGGER.debug("Govee: %s %s %s: %s", d.get("sku"), dev.short_id, d.get("cmd"), st or d.get("data") or "")
        if st:
            st = self._settle_pending(dev, st)
        self._report(dev, st or {}, "iot")

    @callback
    def _lan_status(self, ip: str, data: dict[str, Any]) -> None:
        dev_id = self._lan_ips.get(ip)
        if not dev_id:
            self._rebuild_lan_ips()
            dev_id = self._lan_ips.get(ip)
        dev = self.devices.get(dev_id or "")
        if dev is None:
            return
        _LOGGER.debug("Govee: LAN %s devStatus: %s", ip, data)
        self._report(dev, self._settle_pending(dev, data), "lan")

    def _report(self, dev: GoveeDevice, st: dict[str, Any], via: str) -> None:
        """A report over MQTT, the LAN (Hubitat's iotMessage) or BLE."""
        # A BLE report means the device is reachable over Bluetooth now; it must NOT refresh the
        # network "last heard" (last_iot), or a Wi-Fi/cloud outage would be masked and silent_since
        # cleared. Over BLE the device is simply reachable; otherwise health is the network verdict.
        if via != "ble":
            dev.last_iot = self._now()
        if via == "iot":
            self._note_status_answer(dev)
        s = mapping.normalize_iot(st)
        # Govee's own connected: false wins; otherwise the device was just heard from — over BLE that
        # just means "reachable now", elsewhere it's the network health verdict.
        online: bool | None
        if s.pop("online", None) is False:
            online = False
        elif via == "ble":
            online = True
        else:
            online = self.health_of(dev)
        dev.transport = via
        if online is not None:
            dev.online = online
        if s:
            if s.get("mode") is not None and dev.kind == KIND_LIGHT:
                before, dev.last_mode = dev.last_mode, str(s["mode"])
                s.update(self._scene_from_mode(dev, s["mode"], before))
            power_changed = "onOff" in s and s["onOff"] != dev.state.get("onOff")
            dev.merge(s)
            if via == "ble":
                bucket = self._ble_readback.get(ble_codec.mac_of(dev.id))
                if bucket is not None:
                    bucket.update(s)  # confirmed over BLE this command: don't roll back on fallback error
            # Fans report only power live: read speed and mode (from the API alone) once power changes.
            if dev.kind == KIND_FAN and power_changed and self.platform:
                self._later(f"fan {dev.id}", FAN_REFRESH_S, lambda: self._spawn(self.async_refresh_device(dev), "fan read"))
        self.async_update_listeners()

    # ================================================================ light modes

    def _scene_from_mode(self, dev: GoveeDevice, mode: Any, before: str | None) -> dict[str, Any]:
        """What a reported mode number says about scenes: {scene: True} while one runs, {scene: False,
        effect: None} once back to a plain colour, nothing while the number isn't known. Learns the
        number first when this integration just set a colour or scene."""
        m = str(mode)
        intent = dev.mode_intent
        age = self._now() - intent["at"] if intent else float("inf")
        if intent and MODE_LEARN_MIN_S <= age <= MODE_LEARN_MAX_S:
            dev.mode_intent = None
            self._learn_mode(dev, intent["kind"], m)
        # Our own recent command already says what the light is doing.
        if age < MODE_LEARN_MIN_S:
            return {}
        known = self._saved("modes").get(dev.id) or {}
        if m in (known.get("scene") or []):
            return {"scene": True}
        if m in (known.get("plain") or []):
            return {"scene": False, "effect": None}
        # Left a scene for a mode not learned yet: whatever it is, the scene is over.
        if before is not None and before != m and before in (known.get("scene") or []):
            return {"scene": False, "effect": None}
        return {}

    def _learn_mode(self, dev: GoveeDevice, kind: str, mode: str) -> None:
        """Record that `mode` means `kind` for this light; a number seen as both is dropped."""
        known = self._saved("modes").setdefault(dev.id, {"plain": [], "scene": []})
        other = "plain" if kind == "scene" else "scene"
        if mode in known.setdefault(kind, []):
            return
        if mode in known.setdefault(other, []):
            known[other].remove(mode)
            _LOGGER.debug("Govee: %s: mode %s seen for both plain and scene; forgetting it", dev.name, mode)
        else:
            known[kind].append(mode)
            _LOGGER.debug("Govee: %s: mode %s means %s", dev.name, mode, kind)
        self._save()

    # ================================================================ commands

    def api_only(self, dev: GoveeDevice) -> bool:
        """True while a device's commands skip MQTT because it ignored them there."""
        since = self._saved("api_only").get(dev.id)
        return since is not None and self._now() - since < IOT_RETRY_S

    def lan_usable(self, dev: GoveeDevice) -> bool:
        if not self.lan_enabled or not self.lan:
            return False
        lan = self._saved("lan").get(dev.id)
        if not lan or not lan.get("ip") or self._now() - float(lan.get("at") or 0) > LAN_STALE_S:
            return False
        return dev.lan_off is None or self._now() - dev.lan_off > LAN_OFF_S

    def ble_usable(self, dev: GoveeDevice) -> str | None:
        """The device's BLE MAC if BLE is enabled, running and the device is in range now, else None."""
        if not self.ble_enabled or not self.ble or not self.ble.running:
            return None
        mac = ble_codec.mac_of(dev.id)
        return mac if self.ble.known(mac) else None

    def ble_prefers(self, dev: GoveeDevice) -> bool:
        """The user flagged this device "prefer Bluetooth" (its switch): route it BLE-first when it's
        in range, instead of only as the LAN/live fallback."""
        return dev.id in self._saved("ble_prefer")

    def set_ble_prefer(self, dev: GoveeDevice, on: bool) -> None:
        """Turn the per-device Bluetooth preference on or off, and remember it across restarts."""
        saved = self._saved("ble_prefer")
        if on:
            saved[dev.id] = True
        elif saved.pop(dev.id, None) is None:
            return
        self._save()
        self.async_update_listeners()

    def route(self, dev: GoveeDevice) -> tuple[bool, str | None]:
        """(MQTT usable, LAN address or None) for this device's commands now."""
        live = bool(self.iot and self.iot.connected and dev.topic and not (self.platform and self.api_only(dev)))
        ip = self._saved("lan")[dev.id]["ip"] if self.lan_usable(dev) else None
        return live, ip

    def _ble_mac(self, dev: GoveeDevice, live: bool, ip: str | None) -> str | None:
        """The device's BLE MAC when a command should take Bluetooth now: a "prefer Bluetooth" device
        while it's in range, or any in-range device when neither the LAN nor the live cloud is up.
        Otherwise None. command_route() and async_command() both route through this one policy."""
        usable = self.ble_usable(dev)
        return usable if usable and (self.ble_prefers(dev) or (not ip and not live)) else None

    def command_route(self, dev: GoveeDevice) -> str:
        """The transport a command would take now: a "prefer Bluetooth" device goes BLE-first when in
        range; otherwise LAN -> IoT (live) -> BLE -> API."""
        live, ip = self.route(dev)
        if self._ble_mac(dev, live, ip):
            return "ble"
        if ip:
            return "lan"
        if live:
            return "iot"
        return "api"

    def _device_transports(self, dev: GoveeDevice) -> dict[str, str]:
        """Each transport's status for this device right now (for diagnostics): LAN (only once the
        device has answered a LAN scan), Bluetooth, the live cloud link (MQTT) and the cloud API."""
        t = self._now()
        lan = self._saved("lan").get(dev.id)
        if not self.lan_enabled:
            lan_status = "disabled"
        elif not lan or not lan.get("ip"):
            lan_status = "unsupported"  # never answered a LAN scan (LAN control off on the device, or no WiFi)
        elif dev.lan_off is not None and t - dev.lan_off <= LAN_OFF_S:
            lan_status = "paused"
        elif self.lan_usable(dev):
            lan_status = "ready"
        else:
            lan_status = "stale"  # had an address, but no scan answer within LAN_STALE_S

        if not self.ble_enabled:
            ble_status = "disabled"
        elif not (self.ble and self.ble.running):
            ble_status = "starting"
        elif self.ble_usable(dev):
            ble_status = "preferred" if self.ble_prefers(dev) else "ready"
        else:
            ble_status = "out of range"

        if not self.iot:
            live_status = "disabled"
        elif not dev.topic:
            live_status = "unsupported"
        elif not self.iot.connected:
            live_status = "disconnected"
        elif self.platform and self.api_only(dev):
            live_status = "ignored"  # the device ignored live commands, so they go to the API for now
        else:
            live_status = "ready"

        if not self.platform:
            api_status = "no key"
        elif self.platform.key_rejected:
            api_status = "rejected"
        elif self.platform.pause_left() > 0:
            api_status = "paused"
        else:
            api_status = "ready"

        return {"lan": lan_status, "ble": ble_status, "cloud_live": live_status, "cloud_api": api_status}

    async def async_command(self, dev: GoveeDevice, build: Callable[[], mapping.Plan], *, stepping: bool = False) -> None:
        """Plan a command with a mapping function, show it at once, and send it. A ValueError from the
        mapping is the user's mistake (HomeAssistantError); so is an API failure."""
        if not stepping and dev.flash_task:
            dev.flash_task.cancel()
            dev.flash_task = None
        try:
            plan = build()
        except ValueError as err:
            raise HomeAssistantError(f"{dev.name}: {err}") from err
        live, ip = self.route(dev)
        # BLE normally sits between the live cloud link and the API (tried only when LAN and MQTT are
        # both unavailable), but a device flagged "prefer Bluetooth" goes BLE-first while it's in range.
        mac = self._ble_mac(dev, live, ip)
        was_on = dev.state.get("onOff") == 1
        before = {k: dev.state.get(k) for k in plan.optimistic}
        # Shown at once; put back if a send fails.
        dev.merge(plan.optimistic)
        self.async_update_listeners()
        error: str | None = None
        ble_drove = False  # did BLE physically drive the device (so the cloud's state is briefly stale)?
        ble_kept: set[str] = set()  # optimistic keys BLE applied (frames sent, or a read-back confirmed)
        if mac:
            error, ble_drove, ble_kept = await self._send_ble(dev, mac, plan, was_on, live=live, ip=ip)
        else:
            error = await self._send_items(dev, plan.send, live=live, ip=ip, was_on=was_on)
        if error:
            # A send failed, so put optimistic values back — except ones BLE already applied on the
            # device (rolling those to the pre-command state would revert the truth). This keeps a
            # BLE-driven change (e.g. brightness) when a *separate* item fell back to the API and failed.
            for k, v in before.items():
                if k not in ble_kept and dev.state.get(k) == plan.optimistic[k]:
                    dev.state[k] = v
        elif dev.kind == KIND_FAN and self.platform and "onOff" in plan.optimistic and before.get("onOff") != plan.optimistic["onOff"]:
            # Fans report only power live (BLE reads power back too, but not speed/mode), so a power
            # change schedules an API re-read of speed/mode. When BLE physically drove the fan the cloud
            # is briefly stale and an immediate read would revert the just-set power, so wait for the
            # device to auto-report to the cloud first (FAN_REFRESH_BLE_S); otherwise read promptly.
            delay = FAN_REFRESH_BLE_S if ble_drove else FAN_REFRESH_S
            self._later(f"fan {dev.id}", delay, lambda: self._spawn(self.async_refresh_device(dev), "fan read"))
        if "scene" in plan.optimistic and dev.topic:
            dev.mode_intent = {"kind": "scene" if plan.optimistic["scene"] else "plain", "at": self._now()}
            self._later(f"mode {dev.id}", MODE_QUERY_S, lambda: self._spawn(self._query(dev), "mode query"))
        self.async_update_listeners()
        if error:
            raise HomeAssistantError(f"{dev.name}: {error}")

    async def async_zone_frames(
        self, dev: GoveeDevice, frames: list[bytes], updates: dict[str, dict[str, Any]], *, label: str
    ) -> None:
        """Send raw zone-control frames (the same transport-agnostic 20-byte frames) for a multi-zone
        light. These have NO cloud-API equivalent, so they go over the LAN (ptReal) or Bluetooth only,
        never the Platform API; if neither is reachable the command fails cleanly. `updates` maps each
        affected dev.zones key to its new optimistic state (one zone normally; the whole-side entity
        touches the "side" master and every "side<n>" segment at once), applied together and rolled back
        together on failure (the device reports only aggregate state, so per-zone state is optimistic)."""
        before = {k: dict(dev.zones.get(k, {})) for k in updates}
        for key, state in updates.items():
            dev.zones.setdefault(key, {}).update(state)
        self.async_update_listeners()
        _live, ip = self.route(dev)
        mac = self.ble_usable(dev)
        # By default the LAN is tried first (fast, no connect), falling back to Bluetooth. A device the
        # user flagged "prefer Bluetooth" takes BLE first instead, matching how the normal command path
        # routes it through _ble_mac (see command_route).
        ble_first = bool(mac and self.ble and self.ble_prefers(dev))
        over_lan = False
        over_ble = False
        if ble_first:
            assert mac and self.ble  # ble_first implies both
            over_ble = bool(await self.ble.command(mac, frames, read_back=False))
        if not over_ble and ip and self.lan:
            over_lan = bool(self.lan.command(ip, "ptReal", {"command": [base64.b64encode(f).decode() for f in frames]}))
        if not (over_lan or over_ble) and mac and self.ble:
            over_ble = bool(await self.ble.command(mac, frames, read_back=False))
        if not (over_lan or over_ble):
            for key, prev in before.items():  # roll back every optimistic change together
                dev.zones[key] = prev
            self.async_update_listeners()
            how = "Bluetooth or the LAN" if self.ble_enabled else "the LAN"
            raise HomeAssistantError(f"{dev.name}: couldn't send {label} control over {how}")
        _LOGGER.debug("Govee: %s: %s over %s", dev.name, label, "LAN" if over_lan else "BLE")

    async def _send_items(
        self, dev: GoveeDevice, items: list[dict[str, Any]], *, live: bool, ip: str | None, was_on: bool
    ) -> str | None:
        """Send each plan item over the best transport available to it: a library scene or a live
        ("iot") command prefers the LAN, then the live MQTT link, then the Platform API; an API-only
        item goes to the API. Returns the reason an API send failed, or None. Shared by the normal
        command path and the BLE fallback, so a BLE failure drops to LAN/IoT before spending API quota."""
        error: str | None = None
        for item in items:
            api = item.get("api") or {}
            is_scene = api.get("instance") == "lightScene"
            lib = scenes.library_scene(self._libs.get(dev.sku), api.get("value")) if is_scene and ip else None
            if is_scene and ip and lib is None:
                self._ensure_library(dev.sku)
            frames = scenes.lan_scene_frames(dev.sku, lib) if lib else None
            if frames and ip and self.lan:
                # A scene over the LAN: turn the light on first if it's off.
                if not was_on:
                    self._publish_lan(dev, ip, "turn", {"val": 1}, mapping.power(1)["api"], {"onOff": 1})
                self.lan.command(ip, "ptReal", {"command": frames})
                _LOGGER.debug("Govee: %s: scene over the LAN (code %s)", dev.name, lib[0] if lib else "?")
            elif item["via"] == "iot" and ip:
                self._publish_lan(dev, ip, item["cmd"], item["data"], api, mapping.expect_for(item["cmd"], item["data"]))
            elif item["via"] == "iot" and live:
                await self._publish_iot(dev, item["cmd"], item["data"], api, mapping.expect_for(item["cmd"], item["data"]))
            elif api:
                if item["via"] == "iot":
                    why = "ignores live commands" if self.platform and self.api_only(dev) else "no live connection"
                    _LOGGER.debug("Govee: %s: %s, sending %s over the API", dev.name, why, item["cmd"])
                    # The newest value for these keys: an older LAN/MQTT command still waiting must not overwrite it.
                    expect = mapping.expect_for(item["cmd"], item["data"])
                    self._note_intent(dev, expect)
                    dev.pending = [e for e in dev.pending if not _overlap(e["expect"], expect)]
                error = error or await self._send_api(dev, api)
        return error

    async def _send_ble(
        self, dev: GoveeDevice, mac: str, plan: mapping.Plan, was_on: bool, *, live: bool, ip: str | None
    ) -> tuple[str | None, bool, set[str]]:
        """Send a whole plan over BLE in one connection. A library scene becomes BLE scene frames
        (power-on first if the light was off), the rest go through the codec; items BLE can't do on
        this model (RGBIC/DIY colour, fan modes, oscillation) go over the API instead, as does
        everything if the BLE link fails. Reads state back. Returns (reason a fallback send failed or
        None, whether BLE physically drove the device, the optimistic keys BLE applied — the keys of the
        items it sent as frames, plus any a read-back confirmed — which must NOT be rolled back if a
        separate fallback item fails)."""
        if not self.ble:
            return None, False, set()
        ic = 1 if mapping.is_rgbic(dev.caps) else 0
        frames: list[bytes] = []
        fallback: list[dict[str, Any]] = []
        driven_keys: set[str] = set()  # optimistic keys owned by the items that became BLE frames
        powered_on = was_on
        for item in plan.send:
            api = item.get("api") or {}
            if api.get("instance") == "lightScene":
                lib = scenes.library_scene(self._libs.get(dev.sku), api.get("value"))
                if lib is None:
                    self._ensure_library(dev.sku)
                sframes = ble_codec.scene_frames(dev.sku, lib) if lib else None
                if sframes is not None:
                    if not powered_on:
                        frames.append(ble_codec.power(True))
                        powered_on = True
                    frames.extend(sframes)
                    driven_keys.update(item.get("keys", ()))
                    continue
                fallback.append(item)  # DIY/unknown scene: let the API handle it
                continue
            try:
                encoded = ble_codec.encode_command(item, dev.sku, ic, dev.caps)
            except ble_codec.BleUnsupported:
                if api:
                    fallback.append(item)
                continue
            frames.extend(encoded)
            driven_keys.update(item.get("keys", ()))
            self._clear_overlapping_pending(dev, item)  # BLE-sent items clear stale LAN/MQTT pending too
        # Fans (and any encrypted model without the …fe00 service) need the V1 handshake; without the
        # hint their plaintext frames would be silently ignored yet reported as sent.
        self._ble_readback[mac] = set()  # collect the keys this command's read-back (via _report) confirms
        try:
            sent = await self.ble.command(mac, frames, encrypted_hint=(dev.kind == KIND_FAN)) if frames else True
        finally:
            confirmed = self._ble_readback.pop(mac, set())
        drove = bool(frames) and sent
        if not sent:
            # The whole BLE link failed: nothing was applied, so fall the entire plan back (not just the
            # BLE-unsupported items) and keep no keys — they all revert to their pre-command values.
            _LOGGER.debug("Govee: %s: BLE send failed; falling back to another transport", dev.name)
            fallback = [item for item in plan.send if item.get("api")]
            driven_keys = set()
        elif frames:
            _LOGGER.debug("Govee: %s: %d frame(s) over BLE", dev.name, len(frames))
        # Fallback items (BLE-unsupported, or everything on a link failure) take the normal LAN -> IoT ->
        # API routing, so a BLE miss drops to the LAN/live link when it's up instead of burning API quota.
        error = await self._send_items(dev, fallback, live=live, ip=ip, was_on=was_on) if fallback else None
        return error, drove, driven_keys | confirmed

    def _clear_overlapping_pending(self, dev: GoveeDevice, item: dict[str, Any]) -> None:
        """Note a sent live (iot-via) item's intent and drop any overlapping pending entry, so a stale
        LAN/MQTT confirmation can't later revert it (matches the normal LAN/API send path)."""
        if item.get("via") != "iot":
            return
        expect = mapping.expect_for(item["cmd"], item.get("data") or {})
        self._note_intent(dev, expect)
        dev.pending = [e for e in dev.pending if not _overlap(e["expect"], expect)]

    async def _query(self, dev: GoveeDevice) -> None:
        if self.iot and dev.topic:
            await self.iot.query_status(dev.topic)

    async def _send_api(self, dev: GoveeDevice, cap: dict[str, Any]) -> str | None:
        """Send over the Platform API; the reason it failed, or None. A failure reads the real state back."""
        if not self.platform:
            return f"{cap.get('instance')} needs the Govee API key (or the live connection)"
        try:
            await self.platform.control(dev.sku, dev.id, cap)
        except GoveeKeyRejected:
            return f"{cap.get('instance')} not sent: Govee rejected the API key"
        except GoveeError as err:
            _LOGGER.warning("Govee: %s: %s failed (%s)", dev.name, cap.get("instance"), err)
            # The new value is already shown: read what the device really has.
            wait = self.platform.pause_left()
            self._later(f"reread {dev.id}", wait + 5 if wait else 0.1, lambda: self._spawn(self.async_refresh_device(dev), "reread"))
            return f"{cap.get('instance')} failed: {err}"
        dev.transport = "api"
        return None

    def _send_api_later(self, dev: GoveeDevice, cap: dict[str, Any]) -> None:
        async def go() -> None:
            await self._send_api(dev, cap)
            self.async_update_listeners()

        self._spawn(go(), "api fallback")

    # ---------------------------------------------------------------- MQTT commands

    async def _publish_iot(self, dev: GoveeDevice, cmd: str, data: dict[str, Any], api: dict[str, Any], expect: dict[str, Any]) -> None:
        assert self.iot and dev.topic
        self._note_intent(dev, expect)
        if not await self.iot.command(dev.topic, cmd, data):
            # It never went out (the connection is down): not the device's fault, so not a miss.
            if api and self.platform:
                _LOGGER.debug("Govee: %s: MQTT publish failed, sending %s over the API", dev.name, cmd)
                self._send_api_later(dev, api)
            elif api:
                _LOGGER.warning("Govee: %s: %s couldn't be sent: the live connection is down and there's no API key", dev.name, cmd)
            return
        # A newer command for the same value replaces the older one (a slider being dragged).
        dev.pending = [e for e in dev.pending if not _overlap(e["expect"], expect)]
        dev.pending.append({"api": api, "cmd": cmd, "data": data, "expect": expect, "at": self._now(), "via": "iot"})
        self._later("confirm_query", CONFIRM_QUERY_S, self._confirm_query)
        self._later("check_pending", CONFIRM_TIMEOUT_S, self._check_pending)

    def _confirm_query(self) -> None:
        """Devices often report a change on their own; a status query makes sure."""
        t = self._now()
        for dev in self.devices.values():
            iot = [e for e in dev.pending if e["via"] != "lan"]
            if iot and dev.topic:
                for e in iot:
                    if e.get("queried_at") is None:
                        e["queried_at"] = t
                self._spawn(self._query(dev), "confirm query")

    def _iot_unconfirmed(self, dev: GoveeDevice, apis: list[dict[str, Any]]) -> None:
        """MQTT commands the device didn't carry out: send them over the API, and after a few misses
        in a row stop using MQTT for this device's commands for a while."""
        if not self.platform:
            _LOGGER.warning("Govee: %s didn't carry out a command sent over the live connection, and there's no API key to retry it with", dev.name)
            return
        dev.iot_misses += 1
        if dev.iot_misses >= IOT_MISSES_TO_API and not self.api_only(dev):
            self._saved("api_only")[dev.id] = self._now()
            self._save()
            _LOGGER.info("Govee: %s reports over the live connection but ignores commands there; using the API for its commands", dev.name)
        else:
            _LOGGER.info("Govee: %s didn't carry out %s over the live connection; sending it over the API", dev.name, ", ".join(str(a.get("instance")) for a in apis))
        for api in apis:
            self._send_api_later(dev, api)

    def _iot_confirmed(self, dev: GoveeDevice) -> None:
        dev.iot_misses = 0
        if self._saved("api_only").pop(dev.id, None) is not None:
            self._save()

    # ---------------------------------------------------------------- LAN commands

    def _publish_lan(self, dev: GoveeDevice, ip: str, cmd: str, data: dict[str, Any], api: dict[str, Any], expect: dict[str, Any]) -> None:
        self._note_intent(dev, expect)
        if not self.lan or not self.lan.command(ip, cmd, mapping.lan_data(data)):
            self._lan_unconfirmed(dev, [{"cmd": cmd, "data": data, "api": api}])
            return
        self._lan_ips[ip] = dev.id
        dev.pending = [e for e in dev.pending if not _overlap(e["expect"], expect)]
        dev.pending.append({"api": api, "cmd": cmd, "data": data, "expect": expect, "at": self._now(), "ip": ip, "via": "lan"})
        self._later("lan_confirm", LAN_CONFIRM_S, self._lan_confirm)
        self._later("check_pending", LAN_TIMEOUT_S, self._check_pending)

    def _lan_confirm(self) -> None:
        """Read devStatus from every device with an unconfirmed LAN command."""
        t = self._now()
        ips = set()
        for dev in self.devices.values():
            for e in dev.pending:
                if e["via"] == "lan":
                    if e.get("queried_at") is None:
                        e["queried_at"] = t
                    ips.add(e["ip"])
        for ip in ips:
            if self.lan:
                self.lan.query(ip)

    def _rebuild_lan_ips(self) -> None:
        """Address -> device from the scans: only addresses seen lately, the latest claim to each winning."""
        t = self._now()
        fresh = sorted(
            ((v.get("at") or 0, v["ip"], k) for k, v in self._saved("lan").items() if k in self.devices and v.get("ip") and t - float(v.get("at") or 0) <= LAN_TRUST_S),
        )
        self._lan_ips = {ip: k for _, ip, k in fresh}

    def _lan_found(self, dev_id: str, ip: str, sku: str | None) -> None:
        lan = self._saved("lan")
        old = lan.get(dev_id)
        lan[dev_id] = {"ip": ip, "at": self._now()}
        # The address is this device's now: drop its old one, and any other device's claim to this one.
        for other, entry in list(lan.items()):
            if other != dev_id and entry.get("ip") == ip:
                lan.pop(other)
        self._lan_ips = {a: d for a, d in self._lan_ips.items() if d != dev_id and a != ip}
        if dev_id in self.devices:
            self._lan_ips[ip] = dev_id
        self._save()
        dev = self.devices.get(dev_id)
        if dev is None:
            return
        if not old or old.get("ip") != ip:
            _LOGGER.info("Govee: %s found on the LAN at %s", dev.name, ip)
        online = self.health_of(dev)
        if online is not None and online != dev.online:
            dev.online = online
            self.async_update_listeners()
        if dev.kind == KIND_LIGHT and "lightScene" in (dev.caps.get("instances") or []):
            self._ensure_library(dev.sku)

    def _lan_unconfirmed(self, dev: GoveeDevice, items: list[dict[str, Any]]) -> None:
        """LAN commands the device didn't confirm: send them over MQTT or the API, and after a few
        misses in a row pause LAN for this device for an hour."""
        dev.lan_misses += 1
        if dev.lan_misses >= LAN_MISSES_OFF:
            dev.lan_off = self._now()
            dev.lan_misses = 0
            _LOGGER.info("Govee: %s isn't answering on the LAN; using the cloud for it for an hour", dev.name)
        else:
            _LOGGER.info("Govee: %s didn't confirm %s on the LAN; sending it through the cloud", dev.name, ", ".join(i["cmd"] for i in items))
        live, _ = self.route(dev)
        for item in items:
            if live:
                self._spawn(self._publish_iot(dev, item["cmd"], item["data"], item["api"], mapping.expect_for(item["cmd"], item["data"])), "iot fallback")
            elif item.get("api"):
                self._send_api_later(dev, item["api"])

    # ---------------------------------------------------------------- confirmation

    def _note_intent(self, dev: GoveeDevice, expect: dict[str, Any]) -> None:
        for k in expect:
            # A colour replaces a colour temperature and the other way round.
            dev.intent.pop(_PARTNER.get(k, ""), None)
        dev.intent.update(expect)

    def _superseded(self, dev: GoveeDevice, e: dict[str, Any]) -> bool:
        """True when a newer command has set a different value for any of this entry's keys (a colour
        temperature sent after a colour counts as a different value for it)."""
        newer = any(
            (k in dev.intent and not mapping.report_matches({k: v}, {k: dev.intent[k]})) or (k not in dev.intent and _PARTNER.get(k) in dev.intent)
            for k, v in e["expect"].items()
        )
        if newer:
            _LOGGER.debug("Govee: dropping a superseded %s for %s", e.get("cmd") or (e.get("api") or {}).get("instance"), dev.short_id)
        return newer

    def _settle_pending(self, dev: GoveeDevice, st: dict[str, Any]) -> dict[str, Any]:
        """Check a report against the device's unconfirmed commands. A command is confirmed when the
        report shows the value it set. Values that contradict a command still waiting are left out of
        the report, so the switch doesn't flick back while the command is retried."""
        if not dev.pending:
            return st
        now = self._now()
        open_ = [e for e in dev.pending if not mapping.report_matches(e["expect"], st)]
        done = [e for e in dev.pending if all(e is not o for o in open_)]
        if any(e["via"] == "lan" for e in done):
            dev.lan_misses = 0
        if any(e["via"] != "lan" for e in done):
            self._iot_confirmed(dev)
        # The answer to our confirm query still shows the old value. Over MQTT, give up now; over
        # the LAN, read again a couple of times (the light may be fading), then resend once.
        answered = [
            e for e in open_
            if e.get("queried_at") is not None
            and now - e["queried_at"] >= (0 if e["via"] == "lan" else QUERY_ANSWER_S)
            and all(k in st for k in e["expect"])
        ]
        failed = []
        for e in answered:
            if e["via"] != "lan":
                failed.append(e)
                continue
            e["reads"] = e.get("reads", 0) + 1
            e["queried_at"] = None
            if e["reads"] < LAN_READS:
                continue
            if not e.get("resent"):
                # The light answers but still disagrees: it's reachable, so send it once more.
                e.update(resent=True, reads=0, at=now)
                if self.lan:
                    self.lan.command(e["ip"], e["cmd"], mapping.lan_data(e["data"]))
                _LOGGER.debug("Govee: LAN %s: resending %s", e["ip"], e["cmd"])
                continue
            failed.append(e)
        if len(answered) > len(failed):
            self._later("lan_confirm", LAN_REREAD_S, self._lan_confirm)
        dev.pending = [e for e in open_ if all(e is not f for f in failed)]
        self._give_up(dev, failed)
        out = dict(st)
        for e in open_:
            for k in e["expect"]:
                out.pop(k, None)
                # Colour and colour temperature move together.
                if k in ("color", "colorTemInKelvin"):
                    out.pop("color", None)
                    out.pop("colorTemInKelvin", None)
        return out

    def _check_pending(self) -> None:
        now = self._now()
        any_left = False
        lan_left = False
        for dev in self.devices.values():
            expired = [e for e in dev.pending if now - e["at"] >= (LAN_TIMEOUT_S if e["via"] == "lan" else CONFIRM_TIMEOUT_S) - 0.2]
            if expired:
                dev.pending = [e for e in dev.pending if all(e is not x for x in expired)]
                self._give_up(dev, expired)
            any_left = any_left or bool(dev.pending)
            lan_left = lan_left or any(e["via"] == "lan" for e in dev.pending)
        if any_left:
            self._later("check_pending", LAN_TIMEOUT_S if lan_left else CONFIRM_TIMEOUT_S, self._check_pending)

    def _give_up(self, dev: GoveeDevice, entries: list[dict[str, Any]]) -> None:
        """Hand unconfirmed commands on: LAN ones and MQTT ones go different ways."""
        entries = [e for e in entries if not self._superseded(dev, e)]
        lan = [{"cmd": e["cmd"], "data": e["data"], "api": e["api"]} for e in entries if e["via"] == "lan"]
        apis = [e["api"] for e in entries if e["via"] != "lan" and e.get("api")]
        if lan:
            self._lan_unconfirmed(dev, lan)
        if apis:
            self._iot_unconfirmed(dev, apis)

    # ================================================================ flash

    async def async_flash(self, dev: GoveeDevice, times: int) -> None:
        """Blink `times` times, ending as it started; any other command stops it."""
        if self.command_route(dev) == "api":
            raise HomeAssistantError(f"{dev.name}: can't flash: its commands go through the Govee API, which is too slow and rate-limited for that")
        if dev.flash_task:
            dev.flash_task.cancel()
        on = dev.state.get("onOff") == 1

        async def run() -> None:
            state = on
            for _ in range(times * 2):
                state = not state
                await self.async_command(dev, functools.partial(mapping.plan_power, state), stepping=True)
                await asyncio.sleep(FLASH_S)

        dev.flash_task = self.config_entry.async_create_background_task(self.hass, run(), f"{DOMAIN} flash")

    # ================================================================ health

    def _last_heard(self, dev: GoveeDevice) -> float | None:
        lan = self._saved("lan").get(dev.id) if self.lan_enabled else None
        times = [t for t in (dev.last_iot, (lan or {}).get("at")) if t is not None]
        return max(times) if times else None

    def health_of(self, dev: GoveeDevice, cloud: bool | None = None) -> bool | None:
        """Online if it reported (MQTT or LAN, a scan answer counts) within LAN_STALE_S; offline if it
        was asked since and stayed silent where silence means something, and still offline until it's
        heard again (kept over a restart); otherwise `cloud`, Govee's own flag, which has said online
        for a light that was off Wi-Fi, so it comes last."""
        t = self._now()
        heard = self._last_heard(dev)
        silent_map = self._saved("silent_since")
        silent = silent_map.get(dev.id)
        if heard is not None and t - heard <= LAN_STALE_S:
            if silent is not None:
                silent_map.pop(dev.id)
                self._save()
            return True
        asked = dev.probed
        unanswered = asked is not None and (heard is None or heard < asked) and t - asked >= PROBE_WAIT_S
        if unanswered and self._probe_counts(dev):
            if silent is None:
                silent_map[dev.id] = t
                self._save()
            return False
        if silent is not None and (heard is None or heard < silent):
            return False
        return cloud

    def _probe_counts(self, dev: GoveeDevice) -> bool:
        """Whether no answer to a status request means offline (not a route that's down, or a device that never answers)."""
        lan = self._saved("lan").get(dev.id) if self.lan_enabled else None
        if lan and self._now() - float(lan.get("at") or 0) <= LAN_TRUST_S and self._lan_scans_work():
            return True
        return self.answers_status(dev) and bool(self.iot and self.iot.connected)

    def answers_status(self, dev: GoveeDevice) -> bool:
        return dev.answers >= STATUS_ANSWERS_TO_TRUST or dev.id in (self._data.get("answers_status") or [])

    def _lan_scans_work(self) -> bool:
        t = self._now()
        return any(t - float(v.get("at") or 0) <= LAN_STALE_S for v in self._saved("lan").values())

    def _note_status_answer(self, dev: GoveeDevice) -> None:
        """An MQTT message soon after a status request: once that happens for enough requests, its silence counts."""
        asked = dev.probed
        if asked is None or self._now() - asked > PROBE_WAIT_S or dev.answers_probe == asked:
            return
        dev.answers += 1
        dev.answers_probe = asked
        if dev.answers == STATUS_ANSWERS_TO_TRUST:
            _LOGGER.debug("Govee: %s answers MQTT status requests", dev.name)
            trusted = self._data.setdefault("answers_status", [])
            if dev.id not in trusted:
                trusted.append(dev.id)
                self._save()

    def check_health(self) -> None:
        """Every poll: judge the devices asked last time, then ask the ones gone quiet (judged PROBE_WAIT_S later)."""
        self.judge_health()
        t = self._now()
        if self._health_from is None or t - self._health_from < LAN_STALE_S:
            return
        lan = self._saved("lan") if self.lan_enabled else {}
        live = bool(self.iot and self.iot.connected)
        asked_any = False
        for dev in self.devices.values():
            heard = self._last_heard(dev)
            if heard is not None and t - heard <= LAN_STALE_S:
                continue
            ip = (lan.get(dev.id) or {}).get("ip")
            topic = dev.topic if live else None
            if ip and self.lan:
                self.lan.query(ip)
            if topic:
                self._spawn(self._query(dev), "health query")
            # Asking again doesn't restart the wait: the first unanswered request stands.
            if (ip or topic) and (dev.probed is None or (heard is not None and heard >= dev.probed)):
                dev.probed = t
            asked_any = asked_any or bool(ip or topic)
        if asked_any:
            self._later("judge_health", PROBE_WAIT_S + 2, self.judge_health)

    def judge_health(self) -> None:
        """Mark offline the devices that were asked and didn't answer."""
        changed = False
        for dev in self.devices.values():
            if self.health_of(dev) is False and dev.online is not False:
                _LOGGER.info("Govee: %s didn't answer when asked directly; marking it offline", dev.name)
                dev.online = False
                changed = True
        if changed:
            self.async_update_listeners()

    # ================================================================ polling

    async def _async_update_data(self) -> None:
        """Read the state of quiet devices: those with no live report lately, and fans (MQTT gives only their power)."""
        self.check_health()
        if not self.platform or self.platform.paused:
            return
        await self._load_scenes()
        cutoff = self._now() - QUIET_S
        # Offline devices (per the account list or a missed probe) aren't read over the API: MQTT push
        # or the next discovery brings them back.
        quiet = [
            d
            for d in self.devices.values()
            if d.online is not False and (d.last_iot is None or d.last_iot < cutoff or d.kind == KIND_FAN)
        ]
        await asyncio.gather(*(self.async_refresh_device(d, notify=False) for d in quiet))

    async def async_refresh_device(self, dev: GoveeDevice, notify: bool = True) -> None:
        """Read a device's state from the API (never over MQTT: a fan's answer would ask again)."""
        if not self.platform or self.platform.paused:
            return
        try:
            s = mapping.normalize_api(await self.platform.state(dev.sku, dev.id))
        except (GoveeError, ValueError, TypeError, AttributeError) as err:
            _LOGGER.debug("Govee: %s: state read failed (%s)", dev.name, err)
            return
        online = self.health_of(dev, s.pop("online", None))
        if online is not None:
            dev.online = online
        dev.merge(s)
        dev.transport = "api"
        if notify:
            self.async_update_listeners()

    # ================================================================ diagnostics

    def diagnostics(self) -> dict[str, Any]:
        t = self._now()
        return {
            "live": {"connected": bool(self.iot and self.iot.connected), "failures": self.iot.failures if self.iot else None,
                     "last_error": self.iot.last_error if self.iot else None},
            "lan": {"enabled": self.lan_enabled, "running": bool(self.lan and self.lan.running)},
            "api": {"key": bool(self.platform), "rejected": bool(self.platform and self.platform.key_rejected),
                    "paused_s": round(self.platform.pause_left()) if self.platform else None,
                    "rate": self.platform.rate if self.platform else None},
            "needs_sign_in": self.needs_sign_in,
            "unsupported": self.unsupported,
            "light_modes": self._saved("modes"),
            "devices": {
                dev.short_id: {
                    "sku": dev.sku, "kind": dev.kind, "caps": dev.caps, "state": dev.state, "online": dev.online,
                    "transport": dev.transport, "route": self.command_route(dev), "transports": self._device_transports(dev),
                    "scenes": len(dev.scenes),
                    "heard_s_ago": round(t - h) if (h := self._last_heard(dev)) else None,
                    "api_only": self.api_only(dev), "lan_paused": dev.lan_off is not None and t - dev.lan_off <= LAN_OFF_S,
                    "answers_status": self.answers_status(dev),
                }
                for dev in self.devices.values()
            },
        }
