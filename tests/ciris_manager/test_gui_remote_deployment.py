"""
GUI deployment runs against the GUI server's Docker API (server "main").

Regression: the manager host has no GUI image or container, so the old local
`docker inspect` saw two Nones, logged "GUI/nginx image unchanged" and marked
the deployment completed without touching the GUI.
"""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import docker.errors
import pytest

from ciris_manager.deployment import DeploymentOrchestrator
from ciris_manager.models import UpdateNotification

NEW_ID = "sha256:" + "a" * 64
OLD_ID = "sha256:" + "b" * 64
GUI_IMAGE = "ghcr.io/cirisai/ciris-gui:latest"


def _container(image_id, statuses=("running",), health=("healthy",), env=None):
    c = MagicMock()
    c.attrs = {
        "Image": image_id,
        "Config": {"Env": env or []},
        "HostConfig": {
            "NetworkMode": "bridge",
            "PortBindings": {"3000/tcp": [{"HostIp": "", "HostPort": "3000"}]},
            "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
            "Binds": None,
        },
        "State": {"Status": statuses[0], "Health": {"Status": health[0]}},
    }
    seq = iter(list(zip(statuses, health)))

    def reload():
        try:
            st, h = next(seq)
        except StopIteration:
            return
        c.attrs["State"] = {"Status": st, "Health": {"Status": h} if h else None}

    c.reload.side_effect = reload
    return c


def _client(old=None, new=None, pull_id=NEW_ID, old_image_env=None):
    client = MagicMock()
    image = MagicMock()
    image.id = pull_id
    image.attrs = {"RepoDigests": [f"ghcr.io/cirisai/ciris-gui@{pull_id}"]}
    client.api.pull.return_value = iter([{"status": "Pull complete"}])
    old_image = MagicMock()
    old_image.attrs = {"Config": {"Env": old_image_env or []}}
    client.images.get.side_effect = lambda ref: old_image if ref.startswith("sha256:") else image

    def get(name):
        if name == "ciris-gui" and old is not None:
            return old
        raise docker.errors.NotFound(name)

    client.containers.get.side_effect = get
    client.containers.run.return_value = new
    return client


@pytest.fixture
def orchestrator():
    manager = Mock()
    manager.agent_registry = Mock()
    o = DeploymentOrchestrator(manager=manager)
    o._store_container_version = AsyncMock()
    return o


def _use(orchestrator, client):
    orchestrator.manager.docker_client.get_client = Mock(return_value=client)


@pytest.mark.asyncio
async def test_check_uses_gui_server_and_detects_change(orchestrator):
    client = _client(old=_container(OLD_ID))
    _use(orchestrator, client)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")

    _, nginx_needs_update = await orchestrator._check_agents_need_update(note, [])

    assert nginx_needs_update is True
    orchestrator.manager.docker_client.get_client.assert_called_with("main")
    client.api.pull.assert_called_once_with(
        "ghcr.io/cirisai/ciris-gui", tag="latest", stream=True, decode=True
    )


@pytest.mark.asyncio
async def test_check_unchanged_when_same_image(orchestrator):
    _use(orchestrator, _client(old=_container(NEW_ID)))
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")
    _, nginx_needs_update = await orchestrator._check_agents_need_update(note, [])
    assert nginx_needs_update is False


@pytest.mark.asyncio
async def test_check_unknown_is_not_unchanged(orchestrator):
    """The b0441029 case: nothing readable must not read as 'unchanged'."""
    orchestrator.manager.docker_client.get_client = Mock(side_effect=RuntimeError("unreachable"))
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")
    _, nginx_needs_update = await orchestrator._check_agents_need_update(note, [])
    assert nginx_needs_update is True


@pytest.mark.asyncio
async def test_update_fails_when_gui_server_unreachable(orchestrator):
    orchestrator.manager.docker_client.get_client = Mock(side_effect=RuntimeError("unreachable"))
    assert await orchestrator._update_gui_container(GUI_IMAGE) is False
    orchestrator._store_container_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_swap_preserves_config_and_drops_baked_env(orchestrator):
    old = _container(
        OLD_ID,
        env=["PATH=/usr/bin", "NEXT_PUBLIC_GIT_HASH=old", "OPERATOR_SET=1"],
    )
    new = _container(NEW_ID, statuses=("running", "running"), health=("starting", "healthy"))
    client = _client(old=old, new=new, old_image_env=["PATH=/usr/bin", "NEXT_PUBLIC_GIT_HASH=old"])
    _use(orchestrator, client)

    with patch("time.sleep"):
        assert await orchestrator._update_gui_container(GUI_IMAGE) is True

    _, kwargs = client.containers.run.call_args
    assert kwargs["name"] == "ciris-gui"
    assert kwargs["ports"] == {"3000/tcp": 3000}
    assert kwargs["network_mode"] == "bridge"
    assert kwargs["restart_policy"]["Name"] == "unless-stopped"
    assert kwargs["environment"] == ["OPERATOR_SET=1"]
    assert "healthcheck" not in kwargs
    assert kwargs["log_config"]["Config"] == {"max-size": "10m", "max-file": "3"}
    old.stop.assert_called_once()
    old.rename.assert_called_once_with("ciris-gui-previous")
    old.remove.assert_called_once()
    orchestrator._store_container_version.assert_awaited_once_with(
        "gui", f"ghcr.io/cirisai/ciris-gui@{NEW_ID}"
    )


@pytest.mark.asyncio
async def test_unhealthy_new_container_restores_old(orchestrator):
    old = _container(OLD_ID)
    new = _container(NEW_ID, statuses=("running",), health=("unhealthy",))
    client = _client(old=old, new=new)
    _use(orchestrator, client)

    with patch("time.sleep"):
        assert await orchestrator._update_gui_container(GUI_IMAGE) is False

    new.remove.assert_called_once_with(force=True)
    assert old.rename.call_args_list[-1].args == ("ciris-gui",)
    old.start.assert_called_once()
    old.remove.assert_not_called()
    orchestrator._store_container_version.assert_not_awaited()


@pytest.mark.asyncio
async def test_already_current_is_noop(orchestrator):
    old = _container(NEW_ID)
    client = _client(old=old)
    _use(orchestrator, client)
    assert await orchestrator._update_gui_container(GUI_IMAGE) is True
    client.containers.run.assert_not_called()
    old.stop.assert_not_called()


# --- GUI-only deployments run in the background ---------------------------
# The pull on the GUI server took ~97s in production; nginx gives a request
# 60s. Running the swap inside the request 504'd and the handler died before
# swapping anything (2026-11-28).


def _bg_orchestrator(tmp_path):
    o = DeploymentOrchestrator(manager=Mock())
    o.state_dir = tmp_path
    o.deployment_state_file = tmp_path / "deployment_state.json"
    o.deployments = {}
    o.pending_deployments = {}
    o.current_deployment = None
    return o


@pytest.mark.asyncio
async def test_notify_returns_before_gui_work(tmp_path):
    import asyncio

    o = _bg_orchestrator(tmp_path)
    gate = asyncio.Event()

    async def slow_check(*_a, **_k):
        await gate.wait()
        return [], True

    o._check_agents_need_update = slow_check
    o._update_nginx_container = AsyncMock(return_value=True)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")

    deployment_id = await asyncio.wait_for(o.evaluate_and_stage(note, []), timeout=1)

    assert o.deployments[deployment_id].status == "in_progress"
    assert o.current_deployment == deployment_id
    gate.set()
    await asyncio.gather(*list(o._background_tasks))
    assert o.deployments[deployment_id].status == "completed"
    assert o.current_deployment is None
    o._update_nginx_container.assert_awaited_once()


@pytest.mark.asyncio
async def test_background_gui_failure_is_recorded(tmp_path):
    import asyncio

    o = _bg_orchestrator(tmp_path)
    o._check_agents_need_update = AsyncMock(return_value=([], True))
    o._update_nginx_container = AsyncMock(return_value=False)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")

    deployment_id = await o.evaluate_and_stage(note, [])
    await asyncio.gather(*list(o._background_tasks))

    assert o.deployments[deployment_id].status == "failed"
    assert o.current_deployment is None


@pytest.mark.asyncio
async def test_unchanged_gui_completes_without_swap(tmp_path):
    import asyncio

    o = _bg_orchestrator(tmp_path)
    o._check_agents_need_update = AsyncMock(return_value=([], False))
    o._update_nginx_container = AsyncMock(return_value=True)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")

    deployment_id = await o.evaluate_and_stage(note, [])
    await asyncio.gather(*list(o._background_tasks))

    assert o.deployments[deployment_id].status == "completed"
    o._update_nginx_container.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_rejected_while_deployment_in_progress(tmp_path):
    o = _bg_orchestrator(tmp_path)
    o.current_deployment = "other"
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")
    with pytest.raises(ValueError):
        await o.evaluate_and_stage(note, [])


@pytest.mark.asyncio
async def test_launch_staged_gui_only_runs_in_background(tmp_path):
    import asyncio

    from ciris_manager.models import DeploymentStatus

    o = _bg_orchestrator(tmp_path)
    o._check_agents_need_update = AsyncMock(return_value=([], True))
    o._update_nginx_container = AsyncMock(return_value=True)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")
    o.pending_deployments["d1"] = DeploymentStatus(
        deployment_id="d1",
        notification=note,
        agents_total=0,
        agents_updated=0,
        agents_deferred=0,
        agents_failed=0,
        started_at=None,
        staged_at="2026-11-28T00:00:00+00:00",
        completed_at=None,
        status="pending",
        message="staged",
        canary_phase=None,
    )

    assert await o.launch_staged_deployment("d1") is True
    assert o.deployments["d1"].status == "in_progress"
    await asyncio.gather(*list(o._background_tasks))
    assert o.deployments["d1"].status == "completed"
    o._update_nginx_container.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_deployment_persists_release_of_current(tmp_path):
    """Finishing a deployment must save current_deployment=None, not just set it."""
    from ciris_manager.models import DeploymentStatus

    o = _bg_orchestrator(tmp_path)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui", strategy="immediate")
    o.deployments["d1"] = DeploymentStatus(
        deployment_id="d1",
        notification=note,
        agents_total=0,
        agents_updated=0,
        agents_deferred=0,
        agents_failed=0,
        started_at="2026-11-28T20:12:16+00:00",
        staged_at=None,
        completed_at=None,
        status="in_progress",
        message="",
        canary_phase=None,
    )
    o.current_deployment = "d1"
    saved = []
    o._save_state = lambda: saved.append(o.current_deployment)

    await o._run_deployment("d1", note, [])

    assert o.current_deployment is None
    assert saved and saved[-1] is None


# --- pulls must not hide failures -------------------------------------------
# main's disk was full on 2026-11-28; docker-py's images.pull() swallowed the
# "no space left on device" error and returned the old local :latest, so the
# manager reported "GUI image unchanged" for a new release.


def test_pull_image_raises_on_stream_error():
    from ciris_manager.utils.docker_images import pull_image

    client = MagicMock()
    client.api.pull.return_value = iter(
        [{"status": "Downloading"}, {"error": "write /var/lib/docker: no space left on device"}]
    )
    with pytest.raises(RuntimeError, match="no space left"):
        pull_image(client, GUI_IMAGE)
    client.images.get.assert_not_called()


def test_pull_image_by_digest():
    from ciris_manager.utils.docker_images import pull_image

    client = MagicMock()
    client.api.pull.return_value = iter([])
    ref = "ghcr.io/cirisai/ciris-gui@sha256:" + "c" * 64
    pull_image(client, ref)
    client.api.pull.assert_called_once_with(
        "ghcr.io/cirisai/ciris-gui", tag="sha256:" + "c" * 64, stream=True, decode=True
    )
    client.images.get.assert_called_once_with(ref)


@pytest.mark.asyncio
async def test_failed_pull_is_not_unchanged(orchestrator):
    client = _client(old=_container(NEW_ID))
    client.api.pull.side_effect = lambda *a, **k: iter([{"error": "no space left on device"}])
    _use(orchestrator, client)
    note = UpdateNotification(gui_image=GUI_IMAGE, message="gui")

    _, nginx_needs_update = await orchestrator._check_agents_need_update(note, [])

    assert nginx_needs_update is True
    assert await orchestrator._update_gui_container(GUI_IMAGE) is False
    client.containers.run.assert_not_called()
