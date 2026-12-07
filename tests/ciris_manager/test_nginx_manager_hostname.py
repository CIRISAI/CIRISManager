"""The manager's own hostname: everything under /manager/ and nothing else."""

import re

import pytest
from pydantic import ValidationError

from ciris_manager.config.settings import ServerConfig
from ciris_manager.models import AgentInfo
from ciris_manager.nginx_manager import NginxManager

MANAGER_HOST = "manager.example.org"


def _agents():
    return [
        AgentInfo(
            agent_id="datum",
            agent_name="Datum",
            container_name="ciris-datum",
            api_port=8001,
            status="running",
        )
    ]


def _config(tmp_path, **kwargs):
    kwargs.setdefault("hostname", "agents.ciris.ai")
    return NginxManager(
        config_dir=str(tmp_path), manager_address="10.10.0.3:8888", **kwargs
    ).generate_config(_agents())


def _server_blocks(config: str, server_name: str):
    """The text of each server block that names `server_name`."""
    blocks = re.split(r"\n    server \{\n", config)[1:]
    return [b for b in blocks if f"server_name {server_name};" in b]


def _braces_balance(config: str) -> bool:
    return config.count("{") == config.count("}")


def test_unset_changes_nothing(tmp_path):
    config = _config(tmp_path)
    assert "=== MANAGER (" not in config
    assert config.rstrip().endswith("}")
    assert _braces_balance(config)


def test_manager_hostname_serves_only_manager_routes(tmp_path):
    config = _config(tmp_path, manager_hostname=MANAGER_HOST)
    assert _braces_balance(config)

    http, https = _server_blocks(config, MANAGER_HOST)
    assert "listen 80;" in http
    assert "listen 443 ssl http2;" in https
    assert f"/etc/letsencrypt/live/{MANAGER_HOST}/fullchain.pem" in https
    assert f"/etc/letsencrypt/live/{MANAGER_HOST}/privkey.pem" in https

    assert "location /manager/v1/ {" in https
    assert "proxy_pass http://manager/manager/v1/;" in https
    assert "location /manager/oauth/callback {" in https
    assert "location /manager/ {" in https
    assert 'return 404 "Manager API only\\n";' in https

    # Nothing of the GUI, the agents or the lens is reachable through it.
    for other in ("agent_gui", "agent_datum", "/api/datum", "/lens", "jailbreaker", "/agent/"):
        assert other not in https, other


def test_acme_challenge_is_plain_http_and_above_the_redirect(tmp_path):
    """A renewal that is redirected to HTTPS hits the certificate it is replacing."""
    config = _config(tmp_path, manager_hostname=MANAGER_HOST)
    http = _server_blocks(config, MANAGER_HOST)[0]
    acme = http.index("location ^~ /.well-known/acme-challenge/")
    redirect = http.index("return 301 https://$server_name$request_uri;")
    assert acme < redirect
    assert "root /etc/letsencrypt/acme-webroot;" in http


def test_main_hostname_keeps_its_own_block_and_routes(tmp_path):
    config = _config(tmp_path, manager_hostname=MANAGER_HOST)
    http, https = _server_blocks(config, "agents.ciris.ai")
    assert "location /manager/v1/ {" in https
    assert "location /manager/ {" in https
    assert "proxy_pass http://agent_gui;" in https
    assert "location ~ ^/api/datum/v1/(.*)$" in https
    # The manager's block comes after it and inside http.
    assert config.index("=== MANAGER (") > config.index("=== MAIN SERVER (")
    assert config.rstrip().endswith("}")


def test_without_ssl_one_plain_block(tmp_path):
    config = _config(tmp_path, manager_hostname=MANAGER_HOST, use_ssl=False)
    assert _braces_balance(config)
    (block,) = _server_blocks(config, MANAGER_HOST)
    assert "listen 80;" in block
    assert "ssl_certificate" not in block
    assert "location /manager/v1/ {" in block
    assert "location ^~ /.well-known/acme-challenge/" in block


def test_api_only_server_ignores_it(tmp_path):
    """Only the main server's nginx has the manager upstream."""
    config = _config(tmp_path, hostname="scoutapilb.ciris.ai", manager_hostname=MANAGER_HOST)
    assert MANAGER_HOST not in config
    assert _braces_balance(config)


@pytest.mark.parametrize(
    "value",
    [
        "manager.example.org; return 200",
        "https://manager.example.org",
        "manager.example.org/path",
        "Manager.Example.org",
        "localhost",
        "manager..example.org",
        "-manager.example.org",
        "",
    ],
)
def test_config_refuses_anything_but_a_plain_hostname(value):
    with pytest.raises(ValidationError):
        ServerConfig(server_id="main", hostname="agents.ciris.ai", manager_hostname=value)


def test_config_accepts_a_hostname_and_defaults_to_none():
    assert ServerConfig(server_id="main", hostname="agents.ciris.ai").manager_hostname is None
    server = ServerConfig(
        server_id="main", hostname="agents.ciris.ai", manager_hostname="manager.ciris-services-1.ai"
    )
    assert server.manager_hostname == "manager.ciris-services-1.ai"
