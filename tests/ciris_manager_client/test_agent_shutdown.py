"""`agent shutdown` goes through the manager and reports whether the agent took it."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ciris_manager_client.commands.agent import AgentCommands
from ciris_manager_sdk import CIRISManagerClient


def _run(result):
    client = MagicMock()
    client.shutdown_agent.return_value = result
    ctx = SimpleNamespace(client=client, output_format="table", quiet=False, verbose=False)
    args = SimpleNamespace(
        agent_id="echo-core", message="disk", occurrence_id="002", server_id="main"
    )
    return AgentCommands.shutdown(ctx, args), client


def test_shutdown_targets_one_occurrence_through_the_sdk():
    code, client = _run({"status": "success"})
    assert code == 0
    client.shutdown_agent.assert_called_once_with(
        "echo-core", reason="disk", occurrence_id="002", server_id="main"
    )


@pytest.mark.parametrize("status", ["accepted", "unreachable"])
def test_shutdown_fails_when_the_agent_did_not_take_it(status, capsys):
    code, _ = _run({"status": status, "message": "use force stop"})
    assert code != 0
    assert "use force stop" in capsys.readouterr().err


def test_sdk_posts_to_the_manager_endpoint():
    client = CIRISManagerClient(base_url="https://manager.example", token="t")
    client._request = MagicMock()
    client.shutdown_agent("echo-core", reason="disk", server_id="main")
    client._request.assert_called_once_with(
        "POST",
        "/manager/v1/agents/echo-core/shutdown",
        json={"reason": "disk"},
        params={"server_id": "main"},
    )
