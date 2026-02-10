"""Unit tests for MCP server helpers."""

import asyncio

from unittest.mock import Mock, patch

import pytest

from cli_agent_orchestrator.mcp_server.server import _create_terminal, _handoff_impl


def _mock_response(payload, status_code=200):
    resp = Mock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.raise_for_status.return_value = None
    return resp


@patch("cli_agent_orchestrator.mcp_server.server.requests.post")
@patch("cli_agent_orchestrator.mcp_server.server.requests.get")
def test_create_terminal_uses_conductor_provider_and_session(mock_get, mock_post):
    mock_get.side_effect = [
        _mock_response({"provider": "codex", "session_name": "cao-s1"}),
        _mock_response({"working_directory": "/tmp/work"}),
    ]
    mock_post.return_value = _mock_response({"id": "worker123"})

    with patch.dict("os.environ", {"CAO_TERMINAL_ID": "abc123"}, clear=True):
        terminal_id, provider = _create_terminal("codex_reviewer")

    assert terminal_id == "worker123"
    assert provider == "codex"
    mock_post.assert_called_once_with(
        "http://localhost:9889/sessions/cao-s1/terminals",
        params={
            "provider": "codex",
            "agent_profile": "codex_reviewer",
            "working_directory": "/tmp/work",
        },
    )


def test_create_terminal_requires_cao_terminal_id():
    with patch.dict("os.environ", {}, clear=True):
        with pytest.raises(ValueError, match="CAO_TERMINAL_ID not set"):
            _create_terminal("codex_reviewer")


@patch("cli_agent_orchestrator.mcp_server.server.requests.post")
@patch("cli_agent_orchestrator.mcp_server.server.requests.get")
@patch("cli_agent_orchestrator.mcp_server.server.wait_until_terminal_status")
@patch("cli_agent_orchestrator.mcp_server.server._send_direct_input")
@patch("cli_agent_orchestrator.mcp_server.server._create_terminal")
def test_handoff_codex_idle_fallback_uses_output(
    mock_create_terminal,
    mock_send_direct_input,
    mock_wait_status,
    mock_get,
    mock_post,
):
    mock_create_terminal.return_value = ("worker123", "codex")
    # Ready(IDLE) -> COMPLETED wait fails -> IDLE fallback succeeds
    mock_wait_status.side_effect = [True, False, True]
    mock_get.return_value = _mock_response({"output": "HANDOFF_OK"})
    mock_post.return_value = _mock_response({"success": True})

    result = asyncio.run(_handoff_impl("codex_developer", "Respond exactly with HANDOFF_OK", timeout=1))

    assert result.success is True
    assert result.output == "HANDOFF_OK"
    assert result.terminal_id == "worker123"
    mock_send_direct_input.assert_called_once_with("worker123", "Respond exactly with HANDOFF_OK")
