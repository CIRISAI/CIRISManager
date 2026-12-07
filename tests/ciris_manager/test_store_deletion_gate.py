"""A release that deletes an agent's store is installed only by name, with the operator's word."""

from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ciris_manager.deployment import DeploymentOrchestrator, store_deletion
from ciris_manager.models import AgentInfo, UpdateNotification

IMAGE_3 = "ghcr.io/cirisai/ciris-agent:3.0.0-stable"
IMAGE_2 = "ghcr.io/cirisai/ciris-agent:2.24.5-stable"
LATEST = "ghcr.io/cirisai/ciris-agent:latest"
ACCEPTED = {"single_agent_deployment": True, "accept_store_deletion": True}


def _agent(version="2.18.0-stable", occurrence_id=None, server_id="main", status="running"):
    return AgentInfo(
        agent_id="scout",
        agent_name="Scout",
        api_port=8080,
        container_name="ciris-scout",
        version=version,
        occurrence_id=occurrence_id,
        server_id=server_id,
        status=status,
    )


class TestMajorOf:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("2.18.0-stable", 2),
            ("v3.0.0", 3),
            ("3.0.0-stable", 3),
            ("10.1", 10),
            (IMAGE_3, 3),
            ("registry.example:5000/ciris-agent:2.9.38", 2),
            (LATEST, None),
            ("ghcr.io/cirisai/ciris-agent", None),
            ("ghcr.io/cirisai/ciris-agent@sha256:abcdef", None),
            ("ghcr.io/cirisai/ciris-agent:3.0.0@sha256:abcdef", None),
            ("78500ea1234567890abcdef", None),
            ("latest", None),
            ("", None),
            (None, None),
        ],
    )
    def test_major_of(self, text, expected):
        assert store_deletion.major_of(text) == expected


class TestDeletesStore:
    def test_two_to_three_deletes(self):
        assert store_deletion.deletes_store("2.18.0-stable", None, IMAGE_3)
        assert store_deletion.deletes_store("2.18.0-stable", "3.0.0-stable", LATEST)

    def test_two_to_two_does_not(self):
        assert not store_deletion.deletes_store("2.18.0-stable", None, IMAGE_2)
        assert not store_deletion.deletes_store("2.18.0-stable", "2.24.5-stable", LATEST)

    def test_an_agent_already_on_three_has_nothing_to_delete(self):
        assert not store_deletion.deletes_store("3.0.0-stable", None, IMAGE_3)
        assert not store_deletion.deletes_store("3.0.0-stable", None, LATEST)
        assert not store_deletion.deletes_store("3.1.0", "4.0.0", None)

    def test_unknown_counts_as_deleting(self):
        """`latest` on a 2.x agent may be 3.0; an agent that did not answer may be 2.x."""
        assert store_deletion.deletes_store("2.18.0-stable", None, LATEST)
        assert store_deletion.deletes_store("2.18.0-stable", "78500ea", LATEST)
        assert store_deletion.deletes_store(None, None, IMAGE_3)
        assert store_deletion.deletes_store(None, None, LATEST)

    def test_unknown_agent_and_a_known_two_target_does_not(self):
        assert not store_deletion.deletes_store(None, None, IMAGE_2)

    def test_the_stated_version_wins_over_the_tag(self):
        assert store_deletion.deletes_store("2.18.0", "3.0.0", IMAGE_2)


class TestAcceptance:
    def test_only_the_single_agent_flag_as_literal_true(self):
        assert store_deletion.accepted(ACCEPTED)
        assert not store_deletion.accepted({"accept_store_deletion": True})
        assert not store_deletion.accepted({**ACCEPTED, "accept_store_deletion": "true"})
        assert not store_deletion.accepted({**ACCEPTED, "accept_store_deletion": 1})
        assert not store_deletion.accepted({"single_agent_deployment": True})
        assert not store_deletion.accepted({})
        assert not store_deletion.accepted(None)

    def test_outside_metadata_cannot_carry_it(self):
        cleaned = store_deletion.without_acceptance({**ACCEPTED, "source": "cd"})
        assert cleaned == {"single_agent_deployment": True, "source": "cd"}
        assert store_deletion.without_acceptance(None) == {}


class TestRefusal:
    def test_no_refusal_when_nothing_is_deleted(self):
        assert store_deletion.refusal(_agent(), None, IMAGE_2, {}, None) is None

    def test_refused_without_the_operators_word(self):
        reason = store_deletion.refusal(_agent(), None, IMAGE_3, {}, [_agent()])
        assert reason and "--accept-store-deletion" in reason and "2.18.0-stable" in reason

    def test_unknown_image_says_why(self):
        reason = store_deletion.refusal(_agent(), None, LATEST, {}, [_agent()])
        assert reason and "no version tag" in reason

    def test_accepted_and_alone_goes_ahead(self):
        agent = _agent()
        assert store_deletion.refusal(agent, None, IMAGE_3, ACCEPTED, [agent]) is None

    def test_accepted_but_a_sibling_is_running(self):
        """Occurrences share one database; the first 3.0 start drops it under the other."""
        first = _agent(server_id="scout1")
        second = _agent(occurrence_id="002", server_id="scout2")
        reason = store_deletion.refusal(first, None, IMAGE_3, ACCEPTED, [first, second])
        assert reason and "scout2/002" in reason and "Stop them first" in reason

    def test_a_stopped_sibling_does_not_block(self):
        first = _agent(server_id="scout1")
        second = _agent(occurrence_id="002", server_id="scout2", status="exited")
        assert store_deletion.refusal(first, None, IMAGE_3, ACCEPTED, [first, second]) is None

    def test_another_agent_does_not_block(self):
        agent = _agent()
        other = _agent()
        other.agent_id = "datum"
        assert store_deletion.refusal(agent, None, IMAGE_3, ACCEPTED, [agent, other]) is None

    def test_occurrences_that_cannot_be_listed_block(self):
        reason = store_deletion.refusal(_agent(), None, IMAGE_3, ACCEPTED, None)
        assert reason and "could not list" in reason


class TestOrchestrator:
    @pytest.fixture
    def orchestrator(self):
        manager = Mock()
        manager.agent_registry = Mock()
        manager.agent_registry.get_agent = Mock(return_value=Mock(service_token="t"))
        return DeploymentOrchestrator(manager)

    @pytest.mark.asyncio
    async def test_a_staged_rollout_never_installs_it(self, orchestrator):
        """The canary path carries no acceptance, so the agent is never asked to shut down."""
        notification = UpdateNotification(
            agent_image=LATEST, version="3.0.0-stable", strategy="canary"
        )
        with patch("httpx.AsyncClient") as http:
            result = await orchestrator._update_single_agent("dep-1", notification, _agent())
        assert result.decision == "reject"
        assert "deletes the agent's existing store" in result.reason
        http.assert_not_called()

    @pytest.mark.asyncio
    async def test_accepted_with_a_running_sibling_is_refused(self, orchestrator):
        first = _agent(server_id="scout1")
        second = _agent(occurrence_id="002", server_id="scout2")
        notification = UpdateNotification(agent_image=IMAGE_3, metadata=dict(ACCEPTED))
        with (
            patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery,
            patch("httpx.AsyncClient") as http,
        ):
            discovery.return_value.discover_agents.return_value = [first, second]
            result = await orchestrator._update_single_agent("dep-1", notification, first)
        assert result.decision == "reject"
        assert "scout2/002" in result.reason
        http.assert_not_called()

    @pytest.mark.asyncio
    async def test_discovery_failure_is_a_refusal(self, orchestrator):
        notification = UpdateNotification(agent_image=IMAGE_3, metadata=dict(ACCEPTED))
        with patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery:
            discovery.return_value.discover_agents.side_effect = RuntimeError("scout2 unreachable")
            refused = await orchestrator._store_deletion_refusal(notification, _agent())
        assert refused and "could not list" in refused

    @pytest.mark.asyncio
    async def test_accepted_and_alone_is_not_refused(self, orchestrator):
        agent = _agent()
        notification = UpdateNotification(agent_image=IMAGE_3, metadata=dict(ACCEPTED))
        with patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery:
            discovery.return_value.discover_agents.return_value = [agent]
            assert await orchestrator._store_deletion_refusal(notification, agent) is None

    @pytest.mark.asyncio
    async def test_a_two_x_update_is_untouched(self, orchestrator):
        notification = UpdateNotification(agent_image=IMAGE_2, strategy="canary")
        with patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery:
            assert await orchestrator._store_deletion_refusal(notification, _agent()) is None
        discovery.assert_not_called()


class TestRoutes:
    @pytest.fixture
    def client(self):
        from ciris_manager.api.routes import deployment
        from ciris_manager.api.routes.dependencies import (
            get_deployment_orchestrator,
            get_manager,
        )

        self.agents = [_agent()]
        self.orchestrator = Mock()
        self.orchestrator.start_single_agent_deployment = AsyncMock(
            return_value=Mock(deployment_id="dep-1", status="in_progress", message="started")
        )
        self.orchestrator.evaluate_and_stage = AsyncMock(return_value="dep-2")
        self.orchestrator.pending_deployments = {
            "dep-2": Mock(message="Agent update", agents_total=1)
        }
        manager = Mock()

        app = FastAPI()
        app.include_router(deployment.router)
        app.dependency_overrides[get_manager] = lambda: manager
        app.dependency_overrides[get_deployment_orchestrator] = lambda: self.orchestrator
        for route in app.routes:
            for dep in getattr(getattr(route, "dependant", None), "dependencies", []):
                if dep.call not in (get_manager, get_deployment_orchestrator):
                    app.dependency_overrides[dep.call] = lambda: {
                        "email": "op@example.org",
                        "source_repo": "agent",
                    }
        with (
            patch("ciris_manager.api.routes.deployment.resolve_agent"),
            patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as discovery,
        ):
            discovery.return_value.discover_agents.side_effect = lambda: self.agents
            yield TestClient(app)

    def _deploy(self, client, **body):
        return client.post(
            "/updates/deploy-single", json={"agent_id": "scout", "agent_image": IMAGE_3, **body}
        )

    def test_refused_without_the_flag(self, client):
        response = self._deploy(client)
        assert response.status_code == 409
        assert "--accept-store-deletion" in response.json()["detail"]
        self.orchestrator.start_single_agent_deployment.assert_not_called()

    def test_the_flag_in_metadata_does_not_count(self, client):
        response = self._deploy(client, metadata=dict(ACCEPTED))
        assert response.status_code == 409
        self.orchestrator.start_single_agent_deployment.assert_not_called()

    def test_refused_while_a_sibling_runs(self, client):
        self.agents = [
            _agent(server_id="scout1"),
            _agent(occurrence_id="002", server_id="scout2"),
        ]
        response = self._deploy(
            client, accept_store_deletion=True, server_id="scout1", occurrence_id=None
        )
        assert response.status_code == 409
        assert "scout2/002" in response.json()["detail"]

    def test_accepted_and_alone_starts(self, client):
        response = self._deploy(client, accept_store_deletion=True)
        assert response.status_code == 200, response.text
        notification = self.orchestrator.start_single_agent_deployment.call_args.args[0]
        assert store_deletion.accepted(notification.metadata)

    def test_a_two_x_deploy_needs_no_flag(self, client):
        response = client.post(
            "/updates/deploy-single", json={"agent_id": "scout", "agent_image": IMAGE_2}
        )
        assert response.status_code == 200, response.text
        notification = self.orchestrator.start_single_agent_deployment.call_args.args[0]
        assert not store_deletion.accepted(notification.metadata)

    def test_cd_cannot_accept(self, client):
        response = client.post(
            "/updates/notify",
            json={"agent_image": IMAGE_3, "metadata": dict(ACCEPTED), "strategy": "canary"},
        )
        assert response.status_code == 200, response.text
        staged = self.orchestrator.evaluate_and_stage.call_args.args[0]
        assert "accept_store_deletion" not in staged.metadata


def test_a_recreate_without_a_new_image_does_not_pull():
    """
    A config update recreates the container. If that pulled a moving tag such as
    `latest`, it would install agent 3.0 on a 2.x agent with no gate in the way.
    """
    import inspect

    src = inspect.getsource(DeploymentOrchestrator._recreate_agent_container)
    pull = src.index("docker_client.images.pull(target_image)")
    guard = src.rindex("if new_image:", 0, pull)
    between = src[guard:pull]
    # The pull sits directly under the guard, not after an else or a dedent.
    assert "else:" not in between
    assert between.count("\n") <= 3
    assert src.count("docker_client.images.pull(") == 1
