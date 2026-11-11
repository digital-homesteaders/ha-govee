"""Govee's two cloud APIs, with no Home Assistant imports.

- `AccountClient`: the Govee Home app's own API (app2.govee.com): sign-in with the emailed
  verification code, the AWS IoT certificate, the device list with MQTT topics, and the
  per-model scene library (which needs no sign-in).
- `PlatformClient`: the official Platform API (needs the user's API key): capabilities, state,
  control and scene lists. At most four requests are open at once, commands ahead of reads.
  After an HTTP 429 reads wait (a minute, doubling to 30 while it repeats); after a rejected key
  (401) everything waits an hour, warned once.

Protocol from lasswellt/govee-homeassistant and wez/govee2mqtt (MIT; see NOTICE), as in
hubitat-govee's app.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import aiohttp

_LOGGER = logging.getLogger(__name__)

APP2 = "https://app2.govee.com"
OPENAPI = "https://openapi.api.govee.com/router/api/v1"
# The Govee app version the sign-in must claim (as govee-homeassistant does).
APP_VERSION = "7.4.10"
USER_AGENT = "GoveeHome/7.4.10 (com.ihoment.GoVeeSensor; build:2; iOS 18.4.0) Alamofire/5.10.2"
DEFAULT_ENDPOINT = "aqm3wd1qlc3dy-ats.iot.us-east-1.amazonaws.com"
TIMEOUT = aiohttp.ClientTimeout(total=20)

API_MAX_OPEN = 4
API_BACKOFF_MIN_S = 60.0
API_BACKOFF_MAX_S = 30 * 60.0
API_KEY_RETRY_S = 3600.0


class GoveeError(Exception):
    """Anything that went wrong talking to Govee."""


class GoveeConnectionError(GoveeError):
    """No answer, or an answer that isn't JSON."""


class GoveeAuthError(GoveeError):
    """Govee didn't accept the email and password."""


class GoveeNeedsCode(GoveeError):
    """Govee wants the code it emails (status 454)."""


class GoveeBadCode(GoveeError):
    """Govee didn't accept the emailed code."""


class GoveeTokenExpired(GoveeError):
    """The sign-in token has expired (the device list comes back empty). The certificate still works."""


class GoveeApiError(GoveeError):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class GoveeKeyRejected(GoveeApiError):
    """Govee rejected the API key."""


class GoveeRateLimited(GoveeApiError):
    """The API's reads are waiting after an HTTP 429."""


def _json(text: str) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


# ---------------------------------------------------------------- the account API


class AccountClient:
    """app2.govee.com: what the Govee Home app itself uses."""

    def __init__(self, session: aiohttp.ClientSession, client_id: str) -> None:
        self._session = session
        self.client_id = client_id

    def _headers(self, token: str | None = None) -> dict[str, str]:
        h = {
            "Accept": "application/json",
            "appVersion": APP_VERSION,
            "clientId": self.client_id,
            "clientType": "1",
            "iotVersion": "0",
            "timestamp": str(int(time.time() * 1000)),
            "User-Agent": USER_AGENT,
        }
        if token:
            h["Authorization"] = f"Bearer {token}"
        return h

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None, token: str | None = None,
        params: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        try:
            async with self._session.request(
                method, APP2 + path, json=body, headers=self._headers(token), params=params, timeout=TIMEOUT
            ) as resp:
                return resp.status, _json(await resp.text())
        except (aiohttp.ClientError, TimeoutError) as err:
            raise GoveeConnectionError(f"{path}: {type(err).__name__}") from err

    async def login(self, email: str, password: str, code: str | None = None) -> dict[str, Any]:
        """Sign in; returns {token, accountId, topic}. Raises GoveeNeedsCode when Govee wants the
        emailed code (call request_code, then login again with it)."""
        body: dict[str, Any] = {"email": email, "password": password, "client": self.client_id, "clientType": "1"}
        if code:
            body["code"] = code
        http, answer = await self._request("POST", "/account/rest/account/v2/login", body)
        js: dict[str, Any] = answer if isinstance(answer, dict) else {}
        status = js.get("status")
        client: dict[str, Any] = js["client"] if isinstance(js.get("client"), dict) else {}
        if http == 200 and status == 200 and client.get("token"):
            return {"token": client["token"], "accountId": str(client.get("accountId") or ""), "topic": client.get("topic")}
        if status == 454:
            raise GoveeBadCode("Govee didn't accept that code") if code else GoveeNeedsCode("Govee emailed a code")
        if http == 401 or status == 401:
            raise GoveeAuthError("Govee didn't accept that email and password")
        raise GoveeApiError(f"sign-in failed (HTTP {http}, status {status}: {js.get('message') or ''})", http)

    async def request_code(self, email: str) -> None:
        http, _ = await self._request("POST", "/account/rest/account/v1/verification", {"type": 8, "email": email})
        if http != 200:
            raise GoveeApiError(f"Govee couldn't send a verification code (HTTP {http})", http)

    async def iot_key(self, token: str) -> dict[str, Any]:
        """The account's AWS IoT certificate: {endpoint, p12, p12Pass} or {certificatePem, privateKey}."""
        http, js = await self._request("GET", "/app/v1/account/iot/key", token=token)
        d = (js or {}).get("data") if isinstance(js, dict) else None
        if http != 200 or not isinstance(d, dict) or not (d.get("p12") or d.get("certificatePem")):
            raise GoveeApiError(f"Govee didn't send the device certificate (HTTP {http})", http)
        return {
            "endpoint": d.get("endpoint") or DEFAULT_ENDPOINT,
            "p12": d.get("p12"),
            "p12_pass": d.get("p12Pass") or d.get("p12_pass") or "",
            "cert_pem": d.get("certificatePem"),
            "key_pem": d.get("privateKey"),
        }

    async def devices(self, token: str) -> list[dict[str, Any]]:
        """The account's devices: [{id, sku, name, topic, online}]. `online` is Govee's own flag from
        the list (True/False, or None when absent). An expired token comes back as HTTP 200 with no
        list (GoveeTokenExpired)."""
        http, js = await self._request("POST", "/device/rest/devices/v1/list", {}, token=token)
        devices = js.get("devices") if isinstance(js, dict) else None
        if http == 401 or (isinstance(js, dict) and js.get("status") == 401) or (http == 200 and not isinstance(devices, list)):
            raise GoveeTokenExpired("Govee's sign-in has expired")
        if http != 200 or not isinstance(devices, list):
            raise GoveeApiError(f"Govee's device list failed (HTTP {http})", http)
        out = []
        for dv in devices:
            if not isinstance(dv, dict) or not dv.get("device"):
                continue
            ext = _jsonish(dv.get("deviceExt"))
            ds = _jsonish(ext.get("deviceSettings"))
            # Govee's own online flag from the account list: a free, fleet-wide health hint.
            online = _jsonish(ext.get("lastDeviceData")).get("online")
            out.append({"id": dv["device"], "sku": dv.get("sku"), "name": dv.get("deviceName") or dv.get("sku"),
                        "topic": ds.get("topic"), "online": online if isinstance(online, bool) else None})
        return out

    async def scene_library(self, sku: str) -> list[dict[str, Any]]:
        """Govee's scene library for a model (categories), for running scenes over the LAN. No sign-in needed."""
        http, js = await self._request("GET", "/appsku/v1/light-effect-libraries", params={"sku": sku})
        cats = ((js or {}).get("data") or {}).get("categories") if isinstance(js, dict) else None
        if http != 200 or not isinstance(cats, list):
            raise GoveeApiError(f"no scene library for {sku} (HTTP {http})", http)
        return cats


def _jsonish(v: Any) -> dict[str, Any]:
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v:
        o = _json(v)
        return o if isinstance(o, dict) else {}
    return {}


# ---------------------------------------------------------------- the Platform API


class _Gate:
    """At most `size` holders at once; waiters are served by priority (lower first), then in order."""

    def __init__(self, size: int) -> None:
        self._free = size
        self._waiting: list[tuple[int, int, asyncio.Future[None]]] = []
        self._seq = itertools.count()

    async def acquire(self, priority: int) -> None:
        if self._free > 0 and not self._waiting:
            self._free -= 1
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiting, (priority, next(self._seq), fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                # Handed the slot just as it was cancelled: pass it on.
                self.release()
            raise

    def release(self) -> None:
        while self._waiting:
            _, _, fut = heapq.heappop(self._waiting)
            if not fut.done():
                fut.set_result(None)
                return
        self._free += 1

    @property
    def waiting(self) -> int:
        return sum(1 for _, _, f in self._waiting if not f.done())


class PlatformClient:
    """The official Govee Platform API."""

    def __init__(self, session: aiohttp.ClientSession, api_key: str, now: Callable[[], float] = time.monotonic) -> None:
        self._session = session
        # A copy from Govee's email can bring spaces or a line break.
        self.api_key = (api_key or "").strip()
        self._now = now
        self._gate = _Gate(API_MAX_OPEN)
        self._reads: dict[tuple[str, str], asyncio.Future[Any]] = {}
        self._backoff_until = 0.0
        self._backoff_wait = 0.0
        self._key_bad_until = 0.0
        self.rate: dict[str, str | None] = {}
        self.on_key_rejected: Callable[[], None] | None = None

    # ------------------------------------------------ pauses

    @property
    def key_rejected(self) -> bool:
        return self._now() < self._key_bad_until

    def pause_left(self) -> float:
        """How long reads still wait after a 429 or a rejected key, in seconds."""
        return max(0.0, self._backoff_until - self._now(), self._key_bad_until - self._now())

    @property
    def paused(self) -> bool:
        return self.pause_left() > 0

    def _note_rate_limited(self) -> None:
        if self._now() < self._backoff_until:
            return  # requests sent before the first 429 are still answering
        wait = min(self._backoff_wait * 2, API_BACKOFF_MAX_S) if self._backoff_wait else API_BACKOFF_MIN_S
        self._backoff_wait = wait
        self._backoff_until = self._now() + wait
        _LOGGER.warning("Govee: the API rate limit was reached; polls and refreshes wait %d minute(s), commands still go", wait // 60)

    def _note_key_rejected(self) -> None:
        if self.key_rejected:
            return
        self._key_bad_until = self._now() + API_KEY_RETRY_S
        _LOGGER.warning(
            "Govee: the API key was rejected; the API waits an hour (or until the key changes or the integration reloads). "
            "Check the key in the integration's options, or request a new one in the Govee Home app"
        )
        if self.on_key_rejected:
            self.on_key_rejected()

    # ------------------------------------------------ requests

    async def _request(self, method: str, path: str, body: dict[str, Any] | None, command: bool) -> Any:
        if self.key_rejected:
            raise GoveeKeyRejected("Govee rejected the API key", 401)
        if not command and self.paused:
            raise GoveeRateLimited("the API asked us to slow down", 429)
        await self._gate.acquire(0 if command else 1)
        try:
            # It may have been rejected or limited while waiting.
            if self.key_rejected:
                raise GoveeKeyRejected("Govee rejected the API key", 401)
            if not command and self.paused:
                raise GoveeRateLimited("the API asked us to slow down", 429)
            _LOGGER.debug("Govee API %s %s", method, path)
            try:
                async with self._session.request(
                    method, OPENAPI + path, json=body, timeout=TIMEOUT,
                    headers={"Govee-API-Key": self.api_key, "Accept": "application/json", "Content-Type": "application/json"},
                ) as resp:
                    http = resp.status
                    self._note_headers(resp.headers)
                    js = _json(await resp.text())
            except (aiohttp.ClientError, TimeoutError) as err:
                raise GoveeConnectionError(f"{path}: {type(err).__name__}") from err
        finally:
            self._gate.release()
        code = js.get("code") if isinstance(js, dict) else None
        if http == 429:
            self._note_rate_limited()
            raise GoveeRateLimited("the API rate limit was reached", 429)
        if http == 401 or code == 401:
            # A rejection can arrive as HTTP 200 with code 401 in the body.
            self._note_key_rejected()
            raise GoveeKeyRejected("Govee rejected the API key", 401)
        if http == 200:
            self._backoff_until = 0.0
            self._backoff_wait = 0.0
            self._key_bad_until = 0.0
        if http != 200 or (code and code != 200) or not isinstance(js, dict):
            msg = (js or {}).get("msg") or (js or {}).get("message") if isinstance(js, dict) else None
            raise GoveeApiError(f"{path} failed (HTTP {http}{', ' + msg if msg else ''})", http)
        return js

    def _note_headers(self, headers: Any) -> None:
        day = headers.get("X-RateLimit-Remaining")
        minute = headers.get("API-RateLimit-Remaining")
        if day is not None or minute is not None:
            self.rate = {"day": day, "minute": minute}

    async def _read(self, key: tuple[str, str], path: str, body: dict[str, Any] | None, method: str = "POST") -> Any:
        """A read; one already waiting for the same thing brings the same answer."""
        fut = self._reads.get(key)
        if fut is not None:
            return await asyncio.shield(fut)
        fut = asyncio.get_running_loop().create_future()
        self._reads[key] = fut
        try:
            result = await self._request(method, path, body, command=False)
        except BaseException as err:
            fut.set_exception(err)
            fut.exception()  # mark retrieved: nobody else may be waiting
            raise
        else:
            fut.set_result(result)
            return result
        finally:
            self._reads.pop(key, None)

    @staticmethod
    def _body(payload: dict[str, Any]) -> dict[str, Any]:
        return {"requestId": f"ha-{int(time.time() * 1000)}", "payload": payload}

    async def devices(self) -> list[dict[str, Any]]:
        # Discovery is waited on (during setup), so it goes with the commands.
        js = await self._request("GET", "/user/devices", None, command=True)
        data = js.get("data")
        if not isinstance(data, list):
            raise GoveeApiError("the API device list was empty")
        return data

    async def state(self, sku: str, device: str) -> list[dict[str, Any]]:
        js = await self._read(("state", device), "/device/state", self._body({"sku": sku, "device": device}))
        caps = (js.get("payload") or {}).get("capabilities")
        if not isinstance(caps, list):
            raise GoveeApiError("the state read had no capabilities")
        return caps

    async def control(self, sku: str, device: str, capability: dict[str, Any]) -> None:
        await self._request("POST", "/device/control", self._body({"sku": sku, "device": device, "capability": capability}), command=True)

    async def scenes(self, sku: str, device: str, kind: str) -> dict[str, Any]:
        """kind "scene" or "diy": the raw payload (see mapping.parse_scene_options)."""
        path = "/device/diy-scenes" if kind == "diy" else "/device/scenes"
        js = await self._read((kind, device), path, self._body({"sku": sku, "device": device}))
        return js.get("payload") or {}
