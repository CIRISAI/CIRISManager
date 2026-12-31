"""
The manager as a feature of a CIRIS node.

A node on the operator's own device gets routes under /v1/manager and passes
them to the manager server through the SDK. The CIRIS app shows its Manager
card from these routes.

Rules:
- Only the node's owner gets through, with their own sign-in, never a helper's. The node is asked on every request
  (GET /v1/auth/me); nothing is remembered.
- The owner's session on the node never leaves this device. The manager server
  gets its own token, the one `ciris-manager-client auth login` stores.
- No key is read or kept here. Keys belong to the node.
- A refusal by the manager server is never answered as 401: the app would take
  that for the end of the session on the node.
"""

import argparse
import logging
import re
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import requests
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ciris_manager_client.main import get_api_url, load_token
from ciris_manager_sdk import APIError, AuthenticationError, CIRISManagerClient

logger = logging.getLogger(__name__)

PREFIX = "/v1/manager"
OWNER_ROLE = "SYSTEM_ADMIN"
# The node's own sign-in tokens. A delegated grant ("dgrant:") carries the
# owner's role, so the role alone does not tell a helper from the person.
SESSION = "bearer sess:"
NODE_TIMEOUT = 10.0
MANAGER_TIMEOUT = 60.0
START_TIMEOUT = 10.0
SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class _TimedSession(requests.Session):
    """A session whose requests end: the SDK sets no timeout of its own."""

    def request(self, *args: Any, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", MANAGER_TIMEOUT)
        return super().request(*args, **kwargs)


class Refusal(Exception):
    """An answer the app can show: a stable reason and a plain sentence."""

    def __init__(self, status: int, reason_id: str, error: str):
        super().__init__(error)
        self.status = status
        self.reason_id = reason_id
        self.error = error


def manager_client() -> CIRISManagerClient:
    """The SDK client, signed in with the stored manager token."""
    token = load_token()
    if not token:
        raise Refusal(
            409,
            "manager.not_signed_in",
            "You are not signed in to the manager. Run: ciris-manager-client auth login",
        )
    client = CIRISManagerClient(base_url=get_api_url(), token=token)
    client.session = _TimedSession()
    client.session.headers["Authorization"] = f"Bearer {token}"
    return client


def _call(work: Callable[[CIRISManagerClient], Any]) -> Any:
    """Run one SDK call and turn its failures into refusals."""
    try:
        return work(manager_client())
    except AuthenticationError:
        raise Refusal(
            409,
            "manager.sign_in_ended",
            "The manager did not accept your sign-in. Run: ciris-manager-client auth login",
        )
    except APIError as e:
        status = e.status_code if e.status_code in (400, 403, 404, 409, 422) else 502
        raise Refusal(status, "manager.refused", str(e))
    except ValueError as e:
        raise Refusal(422, "manager.bad_request", str(e))
    except requests.RequestException as e:
        logger.warning("manager server not reached: %s", type(e).__name__)
        raise Refusal(502, "manager.not_reached", "The manager server did not answer.")


def _safe(name: str, value: Optional[str]) -> Optional[str]:
    if value is not None and not SAFE_ID.fullmatch(value):
        raise Refusal(422, "manager.bad_request", f"{name} is not valid")
    return value


def hide_values(config: Any) -> Any:
    """An agent's configuration with every environment value taken out.

    Values can be passwords and tokens under any name, so none is shown; the
    app gets the names and whether each is set.
    """
    if isinstance(config, list):
        return [hide_values(c) for c in config]
    if not isinstance(config, dict):
        return config
    out: Dict[str, Any] = {}
    for key, value in config.items():
        if key in ("environment", "env", "env_file") or re.search(
            r"token|secret|password|key|credential|database|db_url", key, re.IGNORECASE
        ):
            if isinstance(value, dict):
                out[key] = {name: bool(v) for name, v in value.items()}
            elif isinstance(value, list):
                out[key] = {str(v).split("=", 1)[0]: "=" in str(v) for v in value}
            else:
                out[key] = bool(value)
        else:
            out[key] = hide_values(value)
    return out


def create_app(node_url: str) -> FastAPI:
    """The add-on's HTTP service. `node_url` is the node that forwards to it."""

    def owner(request: Request) -> None:
        sent = request.headers.get("authorization", "")
        if not sent.lower().startswith("bearer "):
            raise Refusal(401, "manager.owner_only", "Sign in to this device first.")
        if not sent.lower().startswith(SESSION):
            raise Refusal(403, "manager.owner_only", "Only a person's own sign-in can do this.")
        try:
            me = requests.get(
                f"{node_url}/v1/auth/me", headers={"Authorization": sent}, timeout=NODE_TIMEOUT
            )
        except requests.RequestException:
            raise Refusal(503, "manager.node_not_reached", "This device's node did not answer.")
        if me.status_code == 401:
            raise Refusal(401, "manager.owner_only", "Your sign-in has ended. Sign in again.")
        try:
            who = me.json() if me.status_code == 200 else None
        except ValueError:
            who = None
        if not isinstance(who, dict):
            raise Refusal(
                503, "manager.node_not_reached", "This device's node could not check who you are."
            )
        if who.get("role") != OWNER_ROLE or who.get("active") is not True:
            raise Refusal(
                403, "manager.owner_only", "Only this device's owner can use the manager."
            )

    # The owner check is on the app itself, so no route can be added without it.
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, dependencies=[Depends(owner)])

    @app.exception_handler(Refusal)
    async def refused(_: Request, r: Refusal) -> JSONResponse:
        return JSONResponse({"error": r.error, "reason_id": r.reason_id}, status_code=r.status)

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, e: HTTPException) -> JSONResponse:
        return JSONResponse(
            {"error": str(e.detail), "reason_id": "manager.no_such_route"},
            status_code=e.status_code,
        )

    @app.get(PREFIX + "/status")
    def status() -> Dict[str, Any]:
        answer: Dict[str, Any] = {"server": get_api_url(), "signed_in": False, "problem": None}
        try:
            _call(lambda m: m.get_update_status())
            answer["signed_in"] = True
        except Refusal as r:
            answer["problem"] = {"error": r.error, "reason_id": r.reason_id}
        return answer

    @app.get(PREFIX + "/agents")
    def agents() -> Any:
        return {"agents": hide_values(_call(lambda m: m.list_agents()))}

    @app.get(PREFIX + "/agents/{agent_id}/config")
    def agent_config(agent_id: str) -> Any:
        _safe("agent_id", agent_id)
        return hide_values(_call(lambda m: m.get_agent_config(agent_id)))

    @app.get(PREFIX + "/agents/{agent_id}/logs")
    def agent_logs(
        agent_id: str,
        lines: int = Query(100, ge=1, le=2000),
        occurrence_id: Optional[str] = None,
        server_id: Optional[str] = None,
    ) -> Any:
        _safe("agent_id", agent_id)
        _safe("occurrence_id", occurrence_id)
        _safe("server_id", server_id)
        return {
            "logs": _call(
                lambda m: m.get_agent_logs(
                    agent_id, lines=lines, occurrence_id=occurrence_id, server_id=server_id
                )
            )
        }

    @app.post(PREFIX + "/agents/{agent_id}/{act}")
    def agent_act(
        agent_id: str,
        act: str,
        occurrence_id: Optional[str] = None,
        server_id: Optional[str] = None,
    ) -> Any:
        if act not in ("start", "stop", "restart"):
            raise Refusal(404, "manager.no_such_route", "No such act.")
        _safe("agent_id", agent_id)
        _safe("occurrence_id", occurrence_id)
        _safe("server_id", server_id)
        return _call(
            lambda m: getattr(m, f"{act}_agent")(
                agent_id, occurrence_id=occurrence_id, server_id=server_id
            )
        )

    @app.get(PREFIX + "/deployments")
    def deployments() -> Any:
        return {
            "current": _call(lambda m: m.get_update_status()),
            "pending": _call(lambda m: m.get_pending_deployments()),
        }

    return app


class ManagerAddon:
    """The object `ciris_server.serve_with_python_adapter` takes."""

    adapter_type = "manager"
    enabled = True

    def __init__(self, node_url: str):
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.bind(("127.0.0.1", 0))
        self._port = int(self._socket.getsockname()[1])
        config = uvicorn.Config(create_app(node_url), log_level="warning", access_log=False)
        self._server = uvicorn.Server(config)
        self._thread: Optional[threading.Thread] = None

    def proxy_routes(self) -> List[Dict[str, str]]:
        return [{"prefix": PREFIX, "upstream": f"http://127.0.0.1:{self._port}"}]

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [self._socket]}, daemon=True
        )
        self._thread.start()
        # The node forwards requests as soon as this returns.
        until = time.monotonic() + START_TIMEOUT
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > until:
                raise RuntimeError("the manager add-on did not start")
            time.sleep(0.02)

    def stop(self) -> None:
        self._server.should_exit = True
        if self._thread:
            self._thread.join(timeout=10)
        self._socket.close()


def main(argv: Optional[List[str]] = None) -> int:
    """Run a node with the manager add-on."""
    parser = argparse.ArgumentParser(description="Run a CIRIS node with the manager add-on")
    parser.add_argument("--home", required=True, help="The node's home folder")
    parser.add_argument("--node-url", default="http://127.0.0.1:4243", help="The node's API")
    args = parser.parse_args(argv)
    try:
        import ciris_server
    except ImportError:
        parser.exit(1, "ciris-server is not installed. Run: pip install 'ciris-manager[node]'\n")
    ciris_server.serve_with_python_adapter(ManagerAddon(args.node_url), home=args.home)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
