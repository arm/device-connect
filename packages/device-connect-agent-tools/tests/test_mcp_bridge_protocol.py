# Copyright (c) 2024-2026, Arm Limited and Contributors. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Event subscriptions through a real MCP client, on whichever fastmcp is installed."""

from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("fastmcp")

from fastmcp import Client, FastMCP

from device_connect_agent_tools.mcp.bridge import MCPBridgeServer
from device_connect_agent_tools.mcp.config import BridgeConfig
from device_connect_agent_tools.mcp.event_subscriptions import EventSubscriptionManager

URI = "events://devices/pi-desk/latest"
HAS_LISTEN = hasattr(Client, "listen")


class _FabricSub:
    def __init__(self, fabric, callback):
        self._fabric, self.callback = fabric, callback

    async def unsubscribe(self):
        self._fabric.subs.remove(self)


class _Fabric:
    """In-memory messaging client."""

    def __init__(self):
        self.subs = []

    async def subscribe_with_subject(self, subject, callback):
        sub = _FabricSub(self, callback)
        self.subs.append(sub)
        return sub

    async def fire(self):
        data = json.dumps({"method": "work_done", "params": {}}).encode()
        for sub in list(self.subs):
            await sub.callback(data, "device-connect.default.pi-desk.event.work_done", "")


def _bridge():
    bridge = MCPBridgeServer(BridgeConfig())
    fabric = _Fabric()
    bridge._mcp = FastMCP("test")
    bridge._event_subs = EventSubscriptionManager(fabric, "default")
    bridge._register_event_resource()
    bridge._register_subscription_handlers()
    bridge._enable_subscribe_capability()
    return bridge, fabric


async def _until(condition):
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_resources_subscribe():
    bridge, fabric = _bridge()
    updates = []

    async def on_message(message):
        message = getattr(message, "root", message)
        if getattr(message, "method", None) == "notifications/resources/updated":
            updates.append(str(message.params.uri))

    kwargs = {"mode": "legacy"} if HAS_LISTEN else {}
    async with Client(bridge._mcp, message_handler=on_message, **kwargs) as client:
        assert client.initialize_result.capabilities.resources.subscribe is True

        await client.session.subscribe_resource(URI)
        await fabric.fire()
        await _until(lambda: updates)
        assert updates == [URI]

        await client.session.unsubscribe_resource(URI)
        assert fabric.subs == []


@pytest.mark.skipif(not HAS_LISTEN, reason="needs fastmcp 4")
@pytest.mark.asyncio
async def test_subscriptions_listen():
    bridge, fabric = _bridge()
    async with Client(bridge._mcp) as client:
        async with client.listen(resource_subscriptions=[URI]) as first:
            async with client.listen(resource_subscriptions=[URI]) as second:
                await _until(lambda: fabric.subs)
                assert len(fabric.subs) == 1
                await fabric.fire()
                async with asyncio.timeout(5):
                    assert (await anext(aiter(first))).uri == URI
                    assert (await anext(aiter(second))).uri == URI
            await asyncio.sleep(0.1)
            assert len(fabric.subs) == 1  # the first stream is still open
        await _until(lambda: not fabric.subs)
