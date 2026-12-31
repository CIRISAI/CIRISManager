"""The manager add-on of a CIRIS node: who gets through, and what comes out."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from fastapi.testclient import TestClient

import ciris_manager_client.node_addon as node_addon

OWNER = {"Authorization": "Bearer sess:owner"}
WHO = {
    "Bearer sess:owner": (200, {"role": "SYSTEM_ADMIN", "active": True}),
    "Bearer sess:admin": (200, {"role": "ADMIN", "active": True}),
    "Bearer sess:inactive": (200, {"role": "SYSTEM_ADMIN", "active": False}),
    "Bearer dgrant:owner": (200, {"role": "SYSTEM_ADMIN", "active": True}),
    "Bearer sess:odd": (200, ["SYSTEM_ADMIN"]),
    "Bearer sess:broken": (503, {"error": "store"}),
}
AGENT = {
    "agent_id": "datum",
    "status": "running",
    "service_token": "PLAIN-service",
    "health": {"cognitive_state": "WORK"},
}
CONFIG = {
    "services": {
        "datum": {
            "image": "ciris-agent:1",
            "environment": {"DISCORD_BOT_TOKEN": "PLAIN-discord", "EMPTY": ""},
        },
        "other": {"environment": ["CIRIS_DB_URL=PLAIN-db", "UNSET"]},
    },
    "database_url": "PLAIN-url",
}


def serve(answer):
    """A real HTTP server; `seen` holds (method, path, authorization)."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def _any(self):
            seen.append((self.command, self.path, self.headers.get("Authorization")))
            status, body = answer(self.command, self.path, self.headers.get("Authorization"))
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = do_PUT = _any

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", seen


@pytest.fixture
def world(monkeypatch):
    replies = {}

    def manager(method, path, auth):
        path = path.split("?")[0]
        if path in replies:
            return replies[path]
        if path == "/manager/v1/agents":
            return 200, {"agents": [AGENT]}
        if path == "/manager/v1/agents/datum/config":
            return 200, CONFIG
        return 200, {"done": path}

    node, node_url, node_seen = serve(lambda m, p, a: WHO.get(a, (401, {"error": "no"})))
    mgr, mgr_url, mgr_seen = serve(manager)
    monkeypatch.setattr(node_addon, "load_token", lambda: "manager-token")
    monkeypatch.setattr(node_addon, "get_api_url", lambda: mgr_url)

    class World:
        client = TestClient(node_addon.create_app(node_url))
        node_requests = node_seen
        manager_requests = mgr_seen
        manager_replies = replies

    yield World
    for server in (node, mgr):
        server.shutdown()
        server.server_close()


ROUTES = [
    ("GET", "/v1/manager/status"),
    ("GET", "/v1/manager/agents"),
    ("GET", "/v1/manager/agents/datum/config"),
    ("GET", "/v1/manager/agents/datum/logs"),
    ("GET", "/v1/manager/deployments"),
    ("POST", "/v1/manager/agents/datum/stop"),
]


def test_the_list_above_is_every_route(world):
    paths = {
        (method, r.path)
        for r in world.client.app.routes
        for method in getattr(r, "methods", ())
        if method != "HEAD"
    }
    named = {(m, p.replace("datum", "{agent_id}").replace("/stop", "/{act}")) for m, p in ROUTES}
    assert paths == named


@pytest.mark.parametrize("method,path", ROUTES)
@pytest.mark.parametrize(
    "auth,status",
    [
        (None, 401),
        ("Basic b3duZXI6cHc=", 401),
        ("Bearer sess:unknown", 401),
        ("Bearer dgrant:owner", 403),
        ("Bearer service:owner", 403),
        ("Bearer sess:admin", 403),
        ("Bearer sess:inactive", 403),
        ("Bearer sess:odd", 503),
        ("Bearer sess:broken", 503),
    ],
)
def test_only_the_owner_gets_through(world, method, path, auth, status):
    r = world.client.request(method, path, headers={"Authorization": auth} if auth else {})
    assert r.status_code == status
    assert r.json()["reason_id"].startswith("manager.")
    assert world.manager_requests == []


def test_a_node_that_does_not_answer_lets_nobody_in(world, monkeypatch):
    client = TestClient(node_addon.create_app("http://127.0.0.1:9"))
    assert client.get("/v1/manager/agents", headers=OWNER).status_code == 503
    assert world.manager_requests == []


def test_the_owner_is_asked_for_every_time(world):
    for _ in range(3):
        assert world.client.get("/v1/manager/agents", headers=OWNER).status_code == 200
    assert len(world.node_requests) == 3


@pytest.mark.parametrize("method,path", ROUTES)
def test_the_node_session_never_reaches_the_manager(world, method, path):
    assert world.client.request(method, path, headers=OWNER).status_code == 200
    assert world.manager_requests
    assert {auth for _, _, auth in world.manager_requests} == {"Bearer manager-token"}


@pytest.mark.parametrize("path", ["/v1/manager/agents", "/v1/manager/agents/datum/config"])
def test_no_secret_value_comes_out(world, path):
    text = world.client.get(path, headers=OWNER).text
    assert "PLAIN" not in text
    assert "datum" in text


def test_config_names_what_is_set(world):
    got = world.client.get("/v1/manager/agents/datum/config", headers=OWNER).json()
    assert got["services"]["datum"]["environment"] == {"DISCORD_BOT_TOKEN": True, "EMPTY": False}
    assert got["services"]["datum"]["image"] == "ciris-agent:1"
    assert got["services"]["other"]["environment"] == {"CIRIS_DB_URL": True, "UNSET": False}


@pytest.mark.parametrize("act", ["start", "stop", "restart"])
def test_an_act_names_its_occurrence(world, act):
    r = world.client.post(
        f"/v1/manager/agents/scout/{act}?occurrence_id=002&server_id=scout2", headers=OWNER
    )
    assert r.status_code == 200
    method, path, _ = world.manager_requests[-1]
    assert method == "POST"
    assert path == f"/manager/v1/agents/scout/{act}?occurrence_id=002&server_id=scout2"


@pytest.mark.parametrize(
    "path,status",
    [
        ("/v1/manager/agents/datum/delete", 404),
        ("/v1/manager/agents/a%20b/stop", 422),
        ("/v1/manager/agents/datum/stop?server_id=../x", 422),
    ],
)
def test_nothing_else_is_passed_on(world, path, status):
    assert world.client.post(path, headers=OWNER).status_code == status
    assert world.manager_requests == []


def test_the_managers_401_is_not_the_nodes_401(world):
    world.manager_replies["/manager/v1/agents"] = (401, {"detail": "expired"})
    r = world.client.get("/v1/manager/agents", headers=OWNER)
    assert r.status_code == 409
    assert r.json()["reason_id"] == "manager.sign_in_ended"


def test_without_a_manager_token_it_says_so(world, monkeypatch):
    monkeypatch.setattr(node_addon, "load_token", lambda: None)
    assert world.client.get("/v1/manager/agents", headers=OWNER).status_code == 409
    got = world.client.get("/v1/manager/status", headers=OWNER).json()
    assert got["signed_in"] is False
    assert got["problem"]["reason_id"] == "manager.not_signed_in"
    assert world.manager_requests == []


def test_a_manager_error_and_a_dead_manager_are_told_apart(world, monkeypatch):
    world.manager_replies["/manager/v1/agents"] = (500, {"detail": "boom"})
    r = world.client.get("/v1/manager/agents", headers=OWNER)
    assert (r.status_code, r.json()["reason_id"]) == (502, "manager.refused")
    monkeypatch.setattr(node_addon, "get_api_url", lambda: "http://127.0.0.1:9")
    r = world.client.get("/v1/manager/agents", headers=OWNER)
    assert (r.status_code, r.json()["reason_id"]) == (502, "manager.not_reached")


def test_the_addon_serves_on_loopback_and_stops():
    addon = node_addon.ManagerAddon("http://127.0.0.1:9")
    (route,) = addon.proxy_routes()
    assert route["prefix"] == "/v1/manager"
    assert route["upstream"].startswith("http://127.0.0.1:")
    addon.start()
    try:
        assert requests.get(route["upstream"] + "/v1/manager/status", timeout=5).status_code == 401
    finally:
        addon.stop()
    with pytest.raises(requests.ConnectionError):
        requests.get(route["upstream"] + "/v1/manager/status", timeout=2)
