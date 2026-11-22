from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from typer.testing import CliRunner

from harness_bridge.adapter.proxy import MCPBrokerProxy
from harness_bridge.cli.main import app

runner = CliRunner()


def test_adapter_init():
    proxy = MCPBrokerProxy(server_url="http://my-broker:8000/", token="test-token")
    assert proxy.server_url == "http://my-broker:8000"
    assert proxy.sse_url == "http://my-broker:8000/sse"
    assert proxy.token == "test-token"
    headers = proxy._get_headers()
    assert headers["Authorization"] == "Bearer test-token"
    assert "User-Agent" in headers


def test_adapter_cli_help():
    result = runner.invoke(app, ["adapter", "--help"])
    assert result.exit_code == 0
    assert "adapter" in result.output.lower()
    assert "--server" in result.output


@pytest.mark.asyncio
async def test_adapter_call_broker_tool_success():
    proxy = MCPBrokerProxy(server_url="http://localhost:8000")

    mock_content = MagicMock()
    mock_content.text = json.dumps([{"harness": "agy", "installed": True}])

    mock_resp = MagicMock()
    mock_resp.isError = False
    mock_resp.content = [mock_content]

    mock_session = AsyncMock()
    mock_session.initialize = AsyncMock()
    mock_session.call_tool = AsyncMock(return_value=mock_resp)

    mock_sse = MagicMock()
    mock_sse.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    mock_sse.__aexit__ = AsyncMock(return_value=None)

    mock_client_session_ctx = MagicMock()
    mock_client_session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    mock_client_session_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("harness_bridge.adapter.proxy.sse_client", return_value=mock_sse):
        with patch(
            "harness_bridge.adapter.proxy.ClientSession", return_value=mock_client_session_ctx
        ):
            result = await proxy._call_broker_tool("bridge_list_harnesses", {})
            assert isinstance(result, list)
            assert result[0]["harness"] == "agy"


@pytest.mark.asyncio
async def test_adapter_call_broker_tool_error():
    proxy = MCPBrokerProxy(server_url="http://localhost:8000")

    mock_content = MagicMock()
    mock_content.text = "Session not found"

    mock_resp = MagicMock()
    mock_resp.isError = True
    mock_resp.content = [mock_content]

    mock_session = AsyncMock()
    mock_session.initialize = AsyncMock()
    mock_session.call_tool = AsyncMock(return_value=mock_resp)

    mock_sse = MagicMock()
    mock_sse.__aenter__ = AsyncMock(return_value=(MagicMock(), MagicMock()))
    mock_sse.__aexit__ = AsyncMock(return_value=None)

    mock_client_session_ctx = MagicMock()
    mock_client_session_ctx.__aenter__ = AsyncMock(return_value=mock_session)
    mock_client_session_ctx.__aexit__ = AsyncMock(return_value=None)

    with patch("harness_bridge.adapter.proxy.sse_client", return_value=mock_sse):
        with patch(
            "harness_bridge.adapter.proxy.ClientSession", return_value=mock_client_session_ctx
        ):
            with pytest.raises(RuntimeError, match="Broker tool error"):
                await proxy._call_broker_tool("bridge_get_session", {"session_id": "nonexistent"})
