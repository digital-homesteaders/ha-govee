"""The live connection: AWS IoT MQTT with the account's client certificate (no HA imports).

Govee devices report changes on the account topic by themselves and answer "status"
queries; commands go to each device's own topic. Reconnects with back-off (5 s doubling to
5 minutes). Port of hubitat-govee's Govee Cloud Connection driver; protocol from
lasswellt/govee-homeassistant and wez/govee2mqtt (MIT; see NOTICE).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import re
import ssl
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import aiomqtt
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, pkcs12

_LOGGER = logging.getLogger(__name__)

PORT = 8883
KEEPALIVE = 120
RECONNECT_MIN_S = 5
RECONNECT_MAX_S = 300

# Amazon Root CA 1, which signs Govee's AWS IoT endpoint.
AMAZON_ROOT_CA1 = """-----BEGIN CERTIFICATE-----
MIIDQTCCAimgAwIBAgITBmyfz5m/jAo54vB4ikPmljZbyjANBgkqhkiG9w0BAQsF
ADA5MQswCQYDVQQGEwJVUzEPMA0GA1UEChMGQW1hem9uMRkwFwYDVQQDExBBbWF6
b24gUm9vdCBDQSAxMB4XDTE1MDUyNjAwMDAwMFoXDTM4MDExNzAwMDAwMFowOTEL
MAkGA1UEBhMCVVMxDzANBgNVBAoTBkFtYXpvbjEZMBcGA1UEAxMQQW1hem9uIFJv
b3QgQ0EgMTCCASIwDQYJKoZIhvcNAQEBBQADggEPADCCAQoCggEBALJ4gHHKeNXj
ca9HgFB0fW7Y14h29Jlo91ghYPl0hAEvrAIthtOgQ3pOsqTQNroBvo3bSMgHFzZM
9O6II8c+6zf1tRn4SWiw3te5djgdYZ6k/oI2peVKVuRF4fn9tBb6dNqcmzU5L/qw
IFAGbHrQgLKm+a/sRxmPUDgH3KKHOVj4utWp+UhnMJbulHheb4mjUcAwhmahRWa6
VOujw5H5SNz/0egwLX0tdHA114gk957EWW67c4cX8jJGKLhD+rcdqsq08p8kDi1L
93FcXmn/6pUCyziKrlA4b9v7LWIbxcceVOF34GfID5yHI9Y/QCB/IIDEgEw+OyQm
jgSubJrIqg0CAwEAAaNCMEAwDwYDVR0TAQH/BAUwAwEB/zAOBgNVHQ8BAf8EBAMC
AYYwHQYDVR0OBBYEFIQYzIU07LwMlJQuCFmcx7IQTgoIMA0GCSqGSIb3DQEBCwUA
A4IBAQCY8jdaQZChGsV2USggNiMOruYou6r4lK5IpDB/G/wkjUu0yKGX9rbxenDI
U5PMCCjjmCXPI6T53iHTfIUJrU6adTrCC2qJeHZERxhlbI1Bjjt/msv0tadQ1wUs
N+gDS63pYaACbvXy8MWy7Vu33PqUXHeeE6V/Uq2V8viTO96LXFvKWlJbYK8U90vv
o/ufQJVtMVT8QtPHRh8jrdkPSHCa2XV4cdFyQzR1bldZwgJcJmApzyMZFo6IQ6XU
5MsI+yMRQ+hDKXJioaldXgjUkK642M4UwtBV8ob2xJNDd2ZhwLnoQdeXeGADbkpy
rqXRfboQnoZsG4q5WTP468SQvvG5
-----END CERTIFICATE-----
"""

_CONTROL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f�]")


def pem_from_p12(p12_b64: str, password: str) -> tuple[str, str]:
    """(certificate PEM, PKCS#8 key PEM) from Govee's base64 PKCS#12 file (legacy RC2/3DES works)."""
    data = base64.b64decode(re.sub(r"\s", "", p12_b64))
    key, cert, _ = pkcs12.load_key_and_certificates(data, (password or "").encode())
    if key is None or cert is None:
        raise ValueError("no private key in Govee's certificate")
    return (
        cert.public_bytes(Encoding.PEM).decode(),
        key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode(),
    )


def tls_context(iot: dict[str, Any]) -> ssl.SSLContext:
    """Mutual-TLS context for AWS IoT. Blocking: run it in an executor."""
    if iot.get("cert_pem") and iot.get("key_pem"):
        cert, key = iot["cert_pem"], iot["key_pem"]
    else:
        cert, key = pem_from_p12(iot["p12"], iot.get("p12_pass") or "")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cadata=AMAZON_ROOT_CA1)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # load_cert_chain needs files: they live only until the context has read them.
    with tempfile.TemporaryDirectory() as tmp:
        cp, kp = Path(tmp) / "c.pem", Path(tmp) / "k.pem"
        cp.write_text(cert)
        kp.write_text(key)
        cp.chmod(0o600)
        kp.chmod(0o600)
        ctx.load_cert_chain(cp, kp)
    return ctx


def mqtt_json(payload: bytes | str) -> Any:
    """An MQTT payload as JSON. Some lights (H6117) send bytes that aren't valid UTF-8: those are
    dropped and it's read again. None if it still isn't JSON."""
    text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        pass
    clean = _CONTROL.sub("", text)
    if clean == text:
        return None
    try:
        return json.loads(clean)
    except ValueError:
        return None


class IotClient:
    """One MQTT session per account."""

    def __init__(
        self,
        endpoint: str,
        client_id: str,
        account_topic: str,
        context: ssl.SSLContext,
        on_message: Callable[[dict[str, Any]], None],
        on_connection: Callable[[bool], None],
    ) -> None:
        self.endpoint = endpoint
        self.client_id = client_id
        self.account_topic = account_topic
        self._context = context
        self._on_message = on_message
        self._on_connection = on_connection
        self._client: aiomqtt.Client | None = None
        self._task: asyncio.Task[None] | None = None
        self.connected = False
        self.failures = 0
        self.last_error: str | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="govee_connect iot")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._set_connected(False)

    def _set_connected(self, up: bool) -> None:
        if up != self.connected:
            self.connected = up
            self._on_connection(up)

    async def _run(self) -> None:
        while True:
            started: float | None = None
            try:
                async with aiomqtt.Client(
                    hostname=self.endpoint,
                    port=PORT,
                    identifier=self.client_id,
                    tls_context=self._context,
                    keepalive=KEEPALIVE,
                    clean_session=True,
                    timeout=15,
                ) as client:
                    self._client = client
                    await client.subscribe(self.account_topic, qos=1)
                    started = time.monotonic()
                    self.last_error = None
                    _LOGGER.info("Govee: live connection up")
                    self._set_connected(True)
                    async for message in client.messages:
                        if self.failures and time.monotonic() - started > 60:
                            self.failures = 0
                        self._dispatch(message.payload)
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - any failure means reconnect
                self.last_error = f"{type(err).__name__}: {err}"
            finally:
                self._client = None
            self._set_connected(False)
            # A session that lived a while was a drop, not a failure streak.
            if started is not None and time.monotonic() - started > 60:
                self.failures = 0
            self.failures += 1
            wait = min(RECONNECT_MAX_S, RECONNECT_MIN_S * (1 << min(self.failures - 1, 6)))
            _LOGGER.log(
                logging.WARNING if self.failures == 1 else logging.DEBUG,
                "Govee: live connection %s (%s); reconnecting in %d s",
                "lost" if started is not None else "failed",
                self.last_error,
                wait,
            )
            await asyncio.sleep(wait)

    def _dispatch(self, payload: Any) -> None:
        js = mqtt_json(payload if isinstance(payload, (bytes, str)) else b"")
        if not isinstance(js, dict):
            _LOGGER.debug("Govee: MQTT message not understood")
            return
        d = js["msg"] if isinstance(js.get("msg"), dict) else js
        if not d.get("device"):
            return
        try:
            self._on_message(d)
        except Exception:
            _LOGGER.exception("Govee: handling an MQTT message failed")

    async def publish(self, topic: str, payload: dict[str, Any], qos: int = 0) -> bool:
        client = self._client
        if not topic or client is None or not self.connected:
            return False
        try:
            await client.publish(topic, json.dumps(payload, separators=(",", ":")), qos=qos)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Govee: MQTT publish failed: %s", err)
            return False

    async def command(self, topic: str, cmd: str, data: dict[str, Any]) -> bool:
        return await self.publish(
            topic, {"msg": {"cmd": cmd, "data": data, "cmdVersion": 0, "transaction": f"v_{int(time.time() * 1000)}", "type": 1}}, 1
        )

    async def query_status(self, topic: str) -> bool:
        return await self.publish(
            topic, {"msg": {"cmd": "status", "cmdVersion": 2, "transaction": f"v_{int(time.time() * 1000)}", "type": 0}}, 0
        )
