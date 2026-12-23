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
        for route in deployment.router.routes:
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

    def test_fresh_data_alone_is_refused(self, client):
        assert self._deploy(client, fresh_data=True).status_code == 400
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


class TestFreshData:
    BINDS = [
        "datum_datum_config:/app/config:rw",
        "datum_datum_data:/app/data:rw",
        "datum_datum_data_archive:/app/data_archive:rw",
        "/opt/ciris/agents/datum/identity:/app/identity",
    ]
    ENV = ["DATABASE_URL=sqlite:////app/data/ciris_engine.db"]

    def test_only_data_and_identity_change(self):
        got = store_deletion.with_fresh_data(self.BINDS, self.ENV, "ciris-datum", "1", "/new/id")
        assert got == [
            "datum_datum_config:/app/config:rw",
            "ciris-datum-data-1:/app/data:rw",
            "datum_datum_data_archive:/app/data_archive:rw",
            "/new/id:/app/identity",
        ]

    @pytest.mark.parametrize("key", ["DATABASE_URL", "CIRIS_DB_URL"])
    def test_a_postgres_agent_is_refused(self, key):
        with pytest.raises(ValueError, match="Postgres"):
            store_deletion.with_fresh_data(
                self.BINDS, [f"{key}=postgresql://u:p@db/ciris"], "c", "1", "/new/id"
            )

    def test_no_data_mount_is_refused(self):
        with pytest.raises(ValueError, match="/app/data"):
            store_deletion.with_fresh_data(["a:/app/data_archive"], self.ENV, "c", "1", "/i")

    def test_it_needs_the_acceptance_and_cannot_come_from_outside(self):
        assert store_deletion.fresh_data({**ACCEPTED, "fresh_data": True})
        assert not store_deletion.fresh_data({"fresh_data": True})
        assert not store_deletion.fresh_data({**ACCEPTED, "fresh_data": "true"})
        assert store_deletion.without_acceptance({"fresh_data": True, "x": 1}) == {"x": 1}

    async def _recreate(self, tmp_path, env, prepare=None):
        from ciris_manager.deployment import DeploymentOrchestrator

        container = Mock()
        container.name = "ciris-datum"
        container.status = "running"
        container.image.tags = ["ghcr.io/cirisai/ciris-agent:2.18.0-stable"]
        container.attrs = {
            "Config": {"Env": ["CIRIS_AGENT_ID=datum", *env], "Labels": {}},
            "HostConfig": {"Binds": list(self.BINDS), "PortBindings": {}, "RestartPolicy": {}},
            "NetworkSettings": {"Networks": {"n": {}}},
        }
        docker_client = Mock()
        docker_client.containers.get.return_value = container
        docker_client.containers.create.return_value.status = "running"
        manager = Mock()
        manager.docker_client.get_client.return_value = docker_client
        manager.docker_client.get_server_config.return_value = Mock(is_local=False)
        manager.agent_registry.get_agent.return_value = Mock(do_not_autostart=False)
        manager.regenerate_agent_compose = AsyncMock(side_effect=RuntimeError("no compose"))
        with patch.object(DeploymentOrchestrator, "__init__", return_value=None):
            orchestrator = DeploymentOrchestrator()
        orchestrator.manager = manager
        orchestrator.agent_registry = manager.agent_registry
        orchestrator._sync_compose_to_remote_server = AsyncMock()
        self.prepare = prepare or Mock()
        with (
            patch("ciris_manager.deployment.orchestrator.asyncio.sleep", AsyncMock()),
            patch("ciris_manager.identity_volume.prepare_identity_dir", self.prepare),
        ):
            ok = await orchestrator._recreate_agent_container(
                "datum", "main", IMAGE_3, fresh_data=True
            )
        return ok, container, docker_client

    @pytest.mark.asyncio
    async def test_the_new_container_gets_it_and_no_volume_is_removed(self, tmp_path):
        ok, container, docker_client = await self._recreate(tmp_path, self.ENV)
        assert ok is True
        volumes = docker_client.containers.create.call_args.kwargs["volumes"]
        assert [v for v in volumes if v.split(":")[1] == "/app/data"][0].startswith(
            "ciris-datum-data-"
        )
        new_identity = self.prepare.call_args.args[2]
        assert new_identity.startswith("/opt/ciris/agents/datum/identity-")
        assert [v for v in volumes if v.split(":")[1] == "/app/identity"] == [
            f"{new_identity}:/app/identity"
        ]
        container.remove.assert_called_once_with()
        docker_client.volumes.get.assert_not_called()
        docker_client.volumes.prune.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_refusal_leaves_the_running_container_alone(self, tmp_path):
        ok, container, docker_client = await self._recreate(
            tmp_path, ["DATABASE_URL=postgresql://u:p@db/ciris"]
        )
        assert ok is False
        container.stop.assert_not_called()
        container.remove.assert_not_called()
        docker_client.containers.create.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_failed_identity_folder_leaves_the_running_container_alone(self, tmp_path):
        ok, container, docker_client = await self._recreate(
            tmp_path, self.ENV, prepare=Mock(side_effect=RuntimeError("disk full"))
        )
        assert ok is False
        container.stop.assert_not_called()
        docker_client.containers.create.assert_not_called()
