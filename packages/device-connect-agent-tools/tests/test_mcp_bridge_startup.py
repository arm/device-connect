# Copyright (c) 2026, Arm Limited and Contributors. All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0

"""Check registration against the installed MCP SDK without a live device."""

from unittest.mock import AsyncMock

import pytest

from device_connect_agent_tools.mcp import BridgeConfig, MCPBridgeServer


@pytest.mark.asyncio
async def test_bridge_reaches_stdio_with_subscriptions(monkeypatch: pytest.MonkeyPatch) -> None:
    fastmcp = pytest.importorskip("fastmcp")
    bridge = MCPBridgeServer(BridgeConfig(discovery_mode="infra"))
    monkeypatch.setattr(bridge, "_connect_messaging", AsyncMock())
    monkeypatch.setattr(bridge, "_init_discovery", AsyncMock())
    serve = AsyncMock()
    monkeypatch.setattr(fastmcp.FastMCP, "run_stdio_async", serve)

    await bridge.start()

    serve.assert_awaited_once()
