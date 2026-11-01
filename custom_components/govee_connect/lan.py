"""The Govee LAN API (no HA imports): a multicast scan finds lights with LAN Control on, their
replies arrive on port 4002, and commands go to the light on port 4003.

The receive socket joins the multicast group (replies are multicast on some firmware) and binds
port 4002 with SO_REUSEADDR/SO_REUSEPORT, so it can start beside another Govee LAN program (such as
Home Assistant's own govee_light_local). Sharing is only partial: multicast replies reach every
socket, but on Linux each unicast reply goes to just one of them, so with two programs on 4002 some
lights' scan and devStatus replies never arrive here. The coordinator warns when govee_light_local
is set up. Port of hubitat-govee's LAN code; protocol from wez/govee2mqtt and
lasswellt/govee-homeassistant (MIT; see NOTICE).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
from collections.abc import Callable
from typing import Any

_LOGGER = logging.getLogger(__name__)

GROUP = "239.255.255.250"
SCAN_PORT = 4001
REPLY_PORT = 4002
CMD_PORT = 4003


def _socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if hasattr(socket, "SO_REUSEPORT"):
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
    sock.bind(("", REPLY_PORT))
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, socket.inet_aton(GROUP) + socket.inet_aton("0.0.0.0"))
    sock.setblocking(False)
    return sock


class _Protocol(asyncio.DatagramProtocol):
    def __init__(self, owner: LanClient) -> None:
        self.owner = owner

    def datagram_received(self, data: bytes, addr: tuple[str | Any, int]) -> None:
        self.owner.received(data, str(addr[0]))

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Govee LAN socket: %s", exc)


class LanClient:
    """Scan, listen and send."""

    def __init__(
        self,
        on_found: Callable[[str, str, str | None], None],
        on_status: Callable[[str, dict[str, Any]], None],
    ) -> None:
        self._on_found = on_found
        self._on_status = on_status
        self._transport: asyncio.DatagramTransport | None = None

    async def start(self) -> None:
        loop = asyncio.get_running_loop()
        sock = await loop.run_in_executor(None, _socket)
        transport, _ = await loop.create_datagram_endpoint(lambda: _Protocol(self), sock=sock)
        self._transport = transport  # type: ignore[assignment]

    def stop(self) -> None:
        if self._transport:
            self._transport.close()
            self._transport = None

    @property
    def running(self) -> bool:
        return self._transport is not None

    def _send(self, payload: dict[str, Any], addr: tuple[str, int]) -> bool:
        if not self._transport:
            return False
        try:
            self._transport.sendto(json.dumps(payload, separators=(",", ":")).encode(), addr)
            return True
        except OSError as err:
            _LOGGER.warning("Govee: LAN send to %s failed: %s", addr[0], err)
            return False

    def scan(self) -> bool:
        """Ask every Govee device on the LAN to announce itself."""
        return self._send({"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}, (GROUP, SCAN_PORT))

    def command(self, ip: str, cmd: str, data: dict[str, Any]) -> bool:
        return bool(ip) and self._send({"msg": {"cmd": cmd, "data": data}}, (ip, CMD_PORT))

    def query(self, ip: str) -> bool:
        return self.command(ip, "devStatus", {})

    def received(self, data: bytes, ip: str) -> None:
        try:
            msg = json.loads(data.decode("utf-8", errors="replace")).get("msg")
        except (ValueError, AttributeError):
            return
        if not isinstance(msg, dict) or not isinstance(msg.get("data"), dict):
            return
        d = msg["data"]
        if msg.get("cmd") == "scan":
            # Our own scan request comes back too; it carries account_topic.
            if d.get("account_topic") or not d.get("device"):
                return
            self._on_found(str(d["device"]), str(d.get("ip") or ip), d.get("sku"))
        elif msg.get("cmd") == "devStatus":
            self._on_status(ip, d)
