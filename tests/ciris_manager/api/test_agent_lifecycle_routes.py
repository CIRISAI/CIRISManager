"""Tests for agent lifecycle route resolution.

Both behaviours here were found on 2026-07-30 while trying to recover the
scout2 agent, which had been down for four weeks. Every recovery attempt
returned HTTP 200 "Agent is starting" and did nothing at all:

1. `agent_id` is not unique. The same agent runs as multiple occurrences across
   servers, and the routes took the first match, so a request aimed at the dead
   scout2 instance was serviced by the healthy scout1 one.
2. Even when correctly targeted, `start_agent` checked
   `Path(registry_agent.compose_file).exists()` on the MANAGER's filesystem.
   For a remote agent that file lives on the agent's host, so the check always
   failed - and with no `else` branch, control fell through to the success
   return without touching the container.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import docker
import pytest
from fastapi import HTTPException

from ciris_manager.api.routes.agents import _resolve_unique_agent


def _agent(agent_id, server_id, occurrence_id, container_name=None):
    return SimpleNamespace(
        agent_id=agent_id,
        server_id=server_id,
        occurrence_id=occurrence_id,
        container_name=container_name or f"ciris-{agent_id}",
    )


SCOUT1 = _agent("scout-remote-test-dahrb9", "scout1", "default")
SCOUT2 = _agent("scout-remote-test-dahrb9", "scout2", "002", "ciris-scout-remote-test-dahrb9-002")
DATUM = _agent("datum", "main", None)


class TestResolveUniqueAgent:
    def test_unique_agent_resolves(self):
        assert _resolve_unique_agent([DATUM, SCOUT1], "datum") is DATUM

    def test_missing_agent_is_404(self):
        with pytest.raises(HTTPException) as exc:
            _resolve_unique_agent([DATUM], "nope")
        assert exc.value.status_code == 404

    def test_ambiguous_agent_id_is_409_not_a_silent_guess(self):
        """The scout2 bug: two instances share an agent_id.

        Returning either one is worse than failing - the caller believes the
        instance they named was acted on.
        """
        with pytest.raises(HTTPException) as exc:
            _resolve_unique_agent([SCOUT1, SCOUT2], "scout-remote-test-dahrb9")
        assert exc.value.status_code == 409
        detail = exc.value.detail
        # The error must tell the operator how to disambiguate.
        assert "scout1" in detail and "scout2" in detail
        assert "server_id" in detail

    def test_server_id_disambiguates(self):
        got = _resolve_unique_agent(
            [SCOUT1, SCOUT2], "scout-remote-test-dahrb9", server_id="scout2"
        )
        assert got is SCOUT2

    def test_occurrence_id_disambiguates(self):
        got = _resolve_unique_agent(
            [SCOUT1, SCOUT2], "scout-remote-test-dahrb9", occurrence_id="002"
        )
        assert got is SCOUT2

    def test_both_selectors_together(self):
        got = _resolve_unique_agent(
            [SCOUT1, SCOUT2],
            "scout-remote-test-dahrb9",
            occurrence_id="default",
            server_id="scout1",
        )
        assert got is SCOUT1

    def test_selector_matching_nothing_is_404_not_a_fallback(self):
        """A selector that matches nothing must not fall back to another instance."""
        with pytest.raises(HTTPException) as exc:
            _resolve_unique_agent([SCOUT1, SCOUT2], "scout-remote-test-dahrb9", server_id="scout99")
        assert exc.value.status_code == 404


class TestStartActsOnTheAgentsOwnHost:
    """2026-12-23: starting datum ran compose on the manager host.

    Datum's server is called "main", but it is a remote host. The manager keeps
    a copy of its compose file, so "the file exists here" was taken for "the
    agent lives here": a second ciris-datum was created on the manager host and
    the real one stayed down, while the API answered "is starting".
    """

    @staticmethod
    def _manager(tmp_path, is_local):
        compose = tmp_path / "docker-compose.yml"
        compose.write_text("services: {}\n")
        manager = Mock()
        manager.agent_registry.get_agent = Mock(
            return_value=SimpleNamespace(compose_file=str(compose))
        )
        manager.docker_client.get_server_config = Mock(
            return_value=SimpleNamespace(is_local=is_local)
        )
        return manager

    @staticmethod
    async def _start(manager):
        from ciris_manager.api.routes.agents import start_agent

        proc = Mock(returncode=0, communicate=AsyncMock(return_value=(b"", b"")))
        with patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery:
            discovery.return_value.discover_agents.return_value = [DATUM]
            with patch(
                "ciris_manager.api.routes.agents.compose_cmd", return_value=["docker", "compose"]
            ):
                with patch("asyncio.create_subprocess_exec", return_value=proc) as compose:
                    try:
                        result = await start_agent(
                            "datum", manager=manager, user={"email": "t@example.com"}
                        )
                    except HTTPException as e:
                        result = e
        return result, compose

    @pytest.mark.asyncio
    async def test_remote_agent_is_started_there_and_compose_never_runs(self, tmp_path):
        manager = self._manager(tmp_path, is_local=False)
        container = manager.docker_client.get_client.return_value.containers.get.return_value
        container.status = "exited"
        result, compose = await self._start(manager)
        assert result["status"] == "success"
        container.start.assert_called_once_with()
        compose.assert_not_called()

    @pytest.mark.asyncio
    async def test_remote_agent_without_a_container_is_an_error_not_a_local_compose(self, tmp_path):
        manager = self._manager(tmp_path, is_local=False)
        containers = manager.docker_client.get_client.return_value.containers
        containers.get.side_effect = docker.errors.NotFound("gone")
        result, compose = await self._start(manager)
        assert isinstance(result, HTTPException)
        compose.assert_not_called()

    @pytest.mark.asyncio
    async def test_local_agent_still_uses_its_compose_file(self, tmp_path):
        manager = self._manager(tmp_path, is_local=True)
        container = manager.docker_client.get_client.return_value.containers.get.return_value
        container.status = "exited"
        result, compose = await self._start(manager)
        assert result["status"] == "success"
        compose.assert_called_once()
        container.start.assert_not_called()
