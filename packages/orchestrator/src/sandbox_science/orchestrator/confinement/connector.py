# SPDX-License-Identifier: MIT
"""A project's connector: the one process of its connector sandbox (docs/specs/
connector-sandboxes.md, CS-2). Run this entrypoint inside that sandbox.

It makes its project's MCP requests and nothing else: the direct client
(``mcp_direct.DirectClient``), one for each relay control gives it (``mcp_request``), and a
new one for each canary listing and availability check (``list_mcp_tools``), through its
sandbox's OpenShell proxy, where the native rules compiled from its project's policy and
the policy middleware bound to its project's revision decide each request. It holds no
model key, worker token or control token, only its connector token, and it serves its
control connection alone: it exits when that ends (CS-35), and its owner attaches it again.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from functools import partial
from pathlib import Path

import aiohttp
from pydantic import Field, JsonValue, TypeAdapter, field_validator

from sandbox_science.contracts.logs import configure_logging
from sandbox_science.contracts.model import Contract, Identifier

from .canaries import DirectServerSettings, DirectSettings, RuntimeListings
from .connector_calls import RuntimeConnectorCalls
from .connector_hub import CONNECTOR_CALLS, CONNECTOR_HEADER
from .endpoints import client_tls, control_endpoint, control_trace
from .listings import ControlListingReports
from .server import private_token
from .transport import (
    CONTROL_HEADER,
    CONTROL_PROTOCOL,
    MAX_FRAME_BYTES,
    Capability,
    Channel,
    TransportError,
)
from .wire import Attempt, ConnectorHello, ConnectorReady, payload, typed


class ConnectorSettings(Contract):
    """``connector.json``, which the connector's owner writes for its project (CS-7)."""

    control_url: str = Field(min_length=1, max_length=2048)
    """Control's connector listener, as the sandbox reaches it: ``…/connector``."""
    control_ca_file: Path | None = None
    token_file: Path
    project: Identifier
    servers: dict[Identifier, DirectServerSettings] = Field(min_length=1, max_length=64)
    image_record: Path = Path("/usr/share/sandbox-science/image.json")

    @field_validator("control_url")
    @classmethod
    def valid_control_url(cls, value: str) -> str:
        return control_endpoint(value, route="/connector")

    def direct(self) -> DirectSettings:
        return DirectSettings(project=self.project, servers=self.servers)


def image_revision(record: Path) -> str:
    """The orchestrator image's source revision, which control's handshake checks."""
    found = TypeAdapter(dict[str, JsonValue]).validate_json(record.read_bytes())
    revision = found.get("revision")
    if found.get("profile") != "orchestrator":
        raise ValueError("a connector runs from the orchestrator image")
    if not isinstance(revision, str) or not revision or revision == "unknown":
        raise ValueError("the connector's image has no qualified source revision")
    return revision


async def serve(settings: ConnectorSettings) -> None:
    """Serve control's requests for the project until the connection ends; never retry."""
    revision = image_revision(settings.image_record)
    direct = settings.direct()
    session = aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(sock_connect=10), trace_configs=[control_trace()]
    )
    calls: RuntimeConnectorCalls | None = None
    slots = asyncio.Semaphore(CONNECTOR_CALLS)
    try:
        async with session.ws_connect(
            settings.control_url,
            headers={
                "Authorization": "Bearer " + private_token(settings.token_file),
                CONTROL_HEADER: str(CONTROL_PROTOCOL),
                CONNECTOR_HEADER: settings.project,
            },
            max_msg_size=MAX_FRAME_BYTES,
            ssl=client_tls(settings.control_ca_file),
            heartbeat=15,
            autoping=True,
        ) as socket:
            listings = RuntimeListings(None, frozenset(settings.servers))

            async def handle(kind: Capability, value: JsonValue) -> JsonValue:
                if kind is Capability.MCP_REQUEST and calls is not None:
                    async with slots:
                        return await calls.request(value)
                if kind is Capability.LIST_MCP_TOOLS:
                    async with slots:
                        return await listings.list(value)
                if kind is Capability.MCP_RELEASE and calls is not None:
                    await calls.release(typed(Attempt, value).attempt)
                    return None
                raise TransportError("denied", "control requested a capability no connector has")

            channel = Channel(socket.send_str, handle)
            listings.clients = partial(direct.client, ControlListingReports(channel, None))
            calls = RuntimeConnectorCalls(direct, channel)

            async def read() -> None:
                try:
                    async for frame in socket:
                        if frame.type is aiohttp.WSMsgType.TEXT:
                            await channel.receive(frame.data)
                        elif frame.type is aiohttp.WSMsgType.BINARY:
                            raise TransportError("invalid_request", "binary control frame refused")
                        elif frame.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSED):
                            break
                finally:
                    await channel.close()

            reader = asyncio.create_task(read())
            try:
                typed(
                    ConnectorReady,
                    await channel.request(
                        Capability.HANDSHAKE,
                        payload(
                            ConnectorHello(
                                image_revision=revision,
                                project=settings.project,
                                servers=tuple(sorted(settings.servers)),
                            )
                        ),
                        timeout=30,
                    ),
                )
                print("connector ready", flush=True)
                await reader
                raise TransportError("unavailable", "control connection ended")
            finally:
                await channel.close()
                await socket.close()
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await reader
    finally:
        await session.close()
        if calls is not None:
            await calls.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, required=True)
    args = parser.parse_args()
    configure_logging("connector")
    settings = ConnectorSettings.model_validate_json(args.settings.read_text(encoding="utf-8"))
    try:
        asyncio.run(serve(settings))
    except (TransportError, aiohttp.ClientError, OSError) as error:
        # Its control connection ended, or never opened: said in one line, as its owner
        # attaches it again (CS-35), with no traceback.
        print(f"connector stopped: {error}", file=sys.stderr, flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
