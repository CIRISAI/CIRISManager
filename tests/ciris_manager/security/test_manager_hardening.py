"""Login hardening: dev mode, signing secret, login returns, debug routes, webhook, token command."""

import os
from unittest.mock import Mock, patch

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from ciris_manager.api import auth_routes
from ciris_manager.api.auth_routes import (
    _get_redirect_uri,
    _is_allowed_redirect,
    dev_mode_allowed,
    get_jwt_secret,
    init_auth_service,
    is_loopback_host,
)
from ciris_manager.api.auth_service import MockOAuthProvider, UnconfiguredOAuthProvider

LONG = "x" * 40


class TestDevMode:
    @pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost", "127.0.0.2"])
    def test_honoured_on_loopback(self, host):
        with patch.dict(os.environ, {"CIRIS_DEV_MODE": "true"}):
            assert dev_mode_allowed(host)

    @pytest.mark.parametrize("host", ["0.0.0.0", "10.10.0.3", "::", "", None, "agents.ciris.ai"])
    def test_refused_off_loopback(self, host):
        with patch.dict(os.environ, {"CIRIS_DEV_MODE": "true"}):
            assert not dev_mode_allowed(host)

    def test_off_without_the_variable(self):
        with patch.dict(os.environ, {"CIRIS_DEV_MODE": "false"}):
            assert not dev_mode_allowed("127.0.0.1")

    def test_load_config_never_mocks_a_public_manager(self, tmp_path):
        from ciris_manager.api.auth import load_oauth_config

        env = {"CIRIS_DEV_MODE": "true", "MANAGER_AUTH_SECRET": LONG}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("pathlib.Path.home", return_value=tmp_path),
        ):
            assert load_oauth_config(bind_host="0.0.0.0") is False
            svc = auth_routes.get_auth_service()
            assert isinstance(svc.oauth_provider, UnconfiguredOAuthProvider)

    def test_load_config_mocks_a_loopback_manager(self, tmp_path):
        from ciris_manager.api.auth import load_oauth_config

        env = {"CIRIS_DEV_MODE": "true", "MANAGER_AUTH_SECRET": LONG, "HOME": str(tmp_path)}
        with (
            patch.dict(os.environ, env, clear=True),
            patch("pathlib.Path.home", return_value=tmp_path),
        ):
            assert load_oauth_config(bind_host="127.0.0.1") is True
            svc = auth_routes.get_auth_service()
            assert isinstance(svc.oauth_provider, MockOAuthProvider)

    def test_mock_client_id_is_not_a_backdoor(self, tmp_path):
        with patch.dict(os.environ, {"CIRIS_DEV_MODE": "true"}, clear=True):
            svc = init_auth_service(
                google_client_id="mock-local-testing",
                google_client_secret="x",
                jwt_secret=LONG,
                db_path=tmp_path / "a.db",
            )
        assert isinstance(svc.oauth_provider, UnconfiguredOAuthProvider)

    def test_dev_token_route_absent_unless_allowed(self):
        app = FastAPI()
        app.include_router(auth_routes.create_auth_routes(), prefix="/manager/v1")
        with patch.dict(os.environ, {"CIRIS_DEV_MODE": "true"}):
            assert TestClient(app).post("/manager/v1/dev/token").status_code == 404

    def test_dev_token_refuses_proxied_loopback(self):
        """A proxy on the host relays from 127.0.0.1; a forwarding header refuses it."""
        app = FastAPI()
        svc = Mock()
        app.dependency_overrides[auth_routes.get_auth_service] = lambda: svc
        app.include_router(auth_routes.create_auth_routes(allow_dev_token=True), prefix="/m")
        client = TestClient(app, client=("127.0.0.1", 5000))
        r = client.post("/m/dev/token", headers={"X-Forwarded-For": "203.0.113.9"})
        assert r.status_code == 403
        svc.create_jwt_token.assert_not_called()


class TestNoGoogle:
    def test_login_says_not_configured_and_minted_tokens_work(self, tmp_path):
        svc = init_auth_service(jwt_secret="k" * 40, db_path=tmp_path / "a.db")
        assert isinstance(svc.oauth_provider, UnconfiguredOAuthProvider)
        app = FastAPI()
        app.dependency_overrides[auth_routes.get_auth_service] = lambda: svc
        app.include_router(auth_routes.create_auth_routes(), prefix="/m")
        r = TestClient(app).get("/m/oauth/login", follow_redirects=False)
        assert r.status_code == 503
        svc.user_store.create_or_update_user("user@ciris.ai", {"name": "E"})
        token = svc.create_jwt_token({"email": "user@ciris.ai"})
        assert svc.get_current_user(f"Bearer {token}")["email"] == "user@ciris.ai"


class TestSigningSecret:
    def test_no_builtin_default(self):
        with patch.dict(os.environ, {}, clear=True):
            assert get_jwt_secret() is None

    def test_short_secret_refused(self):
        with patch.dict(os.environ, {"MANAGER_AUTH_SECRET": "short"}, clear=True):
            assert get_jwt_secret() is None

    def test_auth_secret_preferred_over_jwt_secret(self):
        env = {"MANAGER_AUTH_SECRET": "a" * 40, "MANAGER_JWT_SECRET": "b" * 40}
        with patch.dict(os.environ, env, clear=True):
            assert get_jwt_secret() == "a" * 40

    def test_falls_back_to_jwt_secret(self):
        with patch.dict(os.environ, {"MANAGER_JWT_SECRET": "b" * 40}, clear=True):
            assert get_jwt_secret() == "b" * 40

    def test_init_without_secret_disables_login(self, tmp_path):
        with patch.dict(os.environ, {}, clear=True):
            assert (
                init_auth_service(
                    google_client_id="id", google_client_secret="s", db_path=tmp_path / "a.db"
                )
                is None
            )

    def test_token_signed_with_old_secret_is_refused(self, tmp_path):
        svc = init_auth_service(
            google_client_id="id",
            google_client_secret="s",
            jwt_secret="n" * 40,
            db_path=tmp_path / "a.db",
        )
        svc.user_store.create_or_update_user("user@ciris.ai", {"name": "E"})
        old = jwt.encode({"email": "user@ciris.ai", "exp": 9999999999}, "o" * 40, "HS256")
        assert svc.get_current_user(f"Bearer {old}") is None
        new = svc.create_jwt_token({"email": "user@ciris.ai"})
        assert svc.get_current_user(f"Bearer {new}")["email"] == "user@ciris.ai"


class TestLoginReturn:
    @pytest.fixture(autouse=True)
    def hosts(self):
        with patch.object(auth_routes, "_allowed_redirect_hosts", frozenset({"agents.ciris.ai"})):
            yield

    @pytest.mark.parametrize(
        "uri",
        [
            "/manager/",
            "/manager/v1/device?code=ABCD",
            "https://agents.ciris.ai/manager/v1/device?code=ABCD",
            "https://AGENTS.ciris.ai/manager/",
        ],
    )
    def test_allowed(self, uri):
        assert _is_allowed_redirect(uri)

    @pytest.mark.parametrize(
        "uri",
        [
            "https://evil.example/steal",
            "//evil.example/steal",
            "/\\evil.example",
            "http://agents.ciris.ai/manager/",
            "https://agents.ciris.ai.evil.example/",
            "https://agents.ciris.ai@evil.example/",
            "https://user@agents.ciris.ai/",
            "javascript:alert(1)",
            "http://localhost/",
            "/ok\r\nSet-Cookie: x",
        ],
    )
    def test_refused(self, uri):
        assert not _is_allowed_redirect(uri)

    def test_login_refuses_foreign_return(self):
        with pytest.raises(HTTPException) as e:
            _get_redirect_uri(Mock(), "https://evil.example/")
        assert e.value.status_code == 400

    def test_http_loopback_only_when_listed(self):
        with patch.object(
            auth_routes, "_allowed_redirect_hosts", frozenset({"localhost", "agents.ciris.ai"})
        ):
            assert _is_allowed_redirect("http://localhost:8888/manager/")
            assert not _is_allowed_redirect("http://agents.ciris.ai/")

    def test_loopback_helper(self):
        assert is_loopback_host("127.0.0.1") and is_loopback_host("::1")
        assert not is_loopback_host("10.10.0.3") and not is_loopback_host("0.0.0.0")


class TestDebugRoutes:
    @pytest.fixture
    def app(self):
        from ciris_manager.api.debug_routes import create_debug_routes

        manager = Mock()
        app = FastAPI()
        app.include_router(create_debug_routes(manager), prefix="/manager/v1")
        return app, manager

    @pytest.mark.parametrize(
        "method,path",
        [
            ("get", "/manager/v1/debug/agents/datum/tasks"),
            ("get", "/manager/v1/debug/agents/datum/tasks/t1"),
            ("get", "/manager/v1/debug/agents/datum/thoughts"),
            ("get", "/manager/v1/debug/agents/datum/thoughts/t1"),
            ("get", "/manager/v1/debug/agents/datum/schema"),
            ("post", "/manager/v1/debug/agents/datum/query"),
        ],
    )
    def test_every_route_needs_login(self, app, method, path):
        app, manager = app
        client = TestClient(app)
        kwargs = {"json": {"query": "SELECT 1"}} if method == "post" else {}
        r = getattr(client, method)(path, **kwargs)
        assert r.status_code in (401, 503)
        manager.docker_client.get_client.assert_not_called()

    def test_query_never_goes_through_a_shell(self, app):
        from ciris_manager.api.routes.dependencies import _get_auth_dependency_runtime

        app, manager = app
        app.dependency_overrides[_get_auth_dependency_runtime] = lambda: {"email": "a@ciris.ai"}
        container = Mock()
        container.attrs = {"Config": {"Env": []}}
        container.exec_run.return_value = Mock(exit_code=0, output=b"[]")
        docker = Mock()
        docker.containers.get.return_value = container
        manager.docker_client.get_client.return_value = docker
        agent = Mock(agent_id="datum", occurrence_id=None, server_id="main", container_name="c")
        evil = 'SELECT 1" ; touch /tmp/pwned ; "'
        with patch("ciris_manager.docker_discovery.DockerAgentDiscovery") as disc:
            disc.return_value.discover_agents.return_value = [agent]
            r = TestClient(app).post("/manager/v1/debug/agents/datum/query", json={"query": evil})
        assert r.status_code == 200, r.text
        argv = container.exec_run.call_args[0][0]
        assert argv[0] == "sqlite3" and "sh" not in argv and "-c" not in argv
        assert argv[-1] == evil and "-readonly" in argv and "-safe" in argv


class TestWebhook:
    def test_webhook_needs_a_deploy_token(self):
        from ciris_manager.api.v2.deployments import router

        app = FastAPI()
        tm = Mock()
        tm.get_all_tokens.return_value = {"agent": "good-token", "gui": None, "legacy": None}
        app.state.token_manager = tm
        app.include_router(router, prefix="/manager/v2")
        client = TestClient(app)
        body = {"message": "m", "agent_image": "x:latest"}
        with patch("ciris_manager.api.v2.deployments.get_deployment_orchestrator") as orch:
            assert client.post("/manager/v2/deployments/webhook", json=body).status_code == 401
            r = client.post(
                "/manager/v2/deployments/webhook",
                json=body,
                headers={"Authorization": "Bearer wrong"},
            )
            assert r.status_code == 401
            orch.assert_not_called()


class TestMintToken:
    def _env(self, tmp_path, **extra):
        env = tmp_path / "environment"
        lines = [f'MANAGER_JWT_SECRET="{"j" * 40}"'] + [f"{k}={v}" for k, v in extra.items()]
        env.write_text("\n".join(lines) + "\n")
        return env

    def _db(self, tmp_path):
        from ciris_manager.api.auth_service import SQLiteUserStore

        db = tmp_path / "auth.db"
        SQLiteUserStore(db)
        return db

    def test_mints_a_token_the_manager_accepts(self, tmp_path, capsys):
        from ciris_manager import mint_token

        env, db = self._env(tmp_path, MANAGER_AUTH_SECRET="a" * 40), self._db(tmp_path)
        assert mint_token.main(["User@ciris.ai", "--env-file", str(env), "--auth-db", str(db)]) == 0
        token = capsys.readouterr().out.strip()
        svc = init_auth_service(
            google_client_id="id", google_client_secret="s", jwt_secret="a" * 40, db_path=db
        )
        assert svc.get_current_user(f"Bearer {token}")["email"] == "user@ciris.ai"

    def test_refuses_other_domains(self, tmp_path):
        from ciris_manager import mint_token

        with pytest.raises(SystemExit):
            mint_token.main(["x@evil.example", "--env-file", str(self._env(tmp_path))])

    def test_respects_a_revoked_account(self, tmp_path):
        import sqlite3

        from ciris_manager import mint_token

        env, db = self._env(tmp_path), self._db(tmp_path)
        c = sqlite3.connect(db)
        c.execute("INSERT INTO users (email, is_authorized) VALUES ('dev@ciris.ai', 0)")
        c.commit()
        c.close()
        with pytest.raises(SystemExit, match="not authorized"):
            mint_token.main(["dev@ciris.ai", "--env-file", str(env), "--auth-db", str(db)])

    def test_refuses_without_a_database(self, tmp_path):
        from ciris_manager import mint_token

        with pytest.raises(SystemExit, match="No login database"):
            mint_token.main(
                [
                    "e@ciris.ai",
                    "--env-file",
                    str(self._env(tmp_path)),
                    "--auth-db",
                    str(tmp_path / "n.db"),
                ]
            )


class TestNginxSnippets:
    def _mgr(self, tmp_path, server_id, snippet_dir, hostname="scoutapilb.ciris.ai"):
        from ciris_manager.nginx_manager import NginxManager

        cfg = tmp_path / "nginx"
        cfg.mkdir(exist_ok=True)
        return NginxManager(
            config_dir=str(cfg), hostname=hostname, server_id=server_id, snippet_dir=snippet_dir
        )

    def test_sections_inlined_in_http_and_public_server(self, tmp_path):
        snip = tmp_path / "snips"
        snip.mkdir()
        (snip / "scout1.http.conf").write_text("    map $a $guard_x { default 0; }\n")
        (snip / "scout1.server.conf").write_text("        if ($guard_x) { return 403; }\n")
        conf = self._mgr(tmp_path, "scout1", str(snip)).generate_config([])
        http_at = conf.index("map $a $guard_x")
        assert conf.index("http {") < http_at < conf.index("# === UPSTREAMS")
        https = conf.index("listen 443")
        assert https < conf.index("if ($guard_x)")
        assert conf.count("if ($guard_x)") == 1

    def test_other_servers_unaffected(self, tmp_path):
        snip = tmp_path / "snips"
        snip.mkdir()
        (snip / "scout1.server.conf").write_text("        if ($guard_x) { return 403; }\n")
        conf = self._mgr(tmp_path, "scout2", str(snip)).generate_config([])
        assert "guard_x" not in conf

    def test_unreadable_section_fails_generation(self, tmp_path):
        snip = tmp_path / "snips"
        snip.mkdir()
        (snip / "main.server.conf").mkdir()  # exists, cannot be read as a file
        with pytest.raises(OSError):
            self._mgr(tmp_path, "main", str(snip), "agents.ciris.ai").generate_config([])

    def test_no_dir_no_sections(self, tmp_path):
        conf = self._mgr(tmp_path, "scout1", None).generate_config([])
        assert "operator section" not in conf
