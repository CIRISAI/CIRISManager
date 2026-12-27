"""
ciris-manager-mint-token: issue a manager login token on the manager host.

The break-glass way in when the browser login is unavailable. It signs a token
directly with the manager's own secret, so it needs what only the host's
administrator has: read access to the manager's environment file (root). It
opens no network route.

    ssh root@<manager> /opt/ciris-manager/venv/bin/ciris-manager-mint-token you@ciris.ai

The token goes to stdout and nothing else does; use it with
`ciris-manager-client --token` or CIRIS_MANAGER_TOKEN.
"""

import argparse
import logging
import os
import pwd
import sys
from pathlib import Path
from typing import Dict, Optional

logger = logging.getLogger("ciris_manager.mint_token")

DEFAULT_ENV_FILE = "/etc/ciris-manager/environment"
DEFAULT_SERVICE_USER = "ciris-manager"
MAX_HOURS = 24


def read_env_file(path: Path) -> Dict[str, str]:
    """Parse a systemd EnvironmentFile (KEY=VALUE lines, optional quotes)."""
    values: Dict[str, str] = {}
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key.strip()] = value
    return values


def default_auth_db(service_user: str) -> Path:
    """The service user's login database, where the manager keeps it."""
    home = pwd.getpwnam(service_user).pw_dir
    return Path(home) / ".config" / "ciris-manager" / "auth.db"


def mint(
    email: str,
    env: Dict[str, str],
    auth_db: Path,
    hours: int,
) -> str:
    """Authorize the account in the manager's user store and sign a token for it."""
    from ciris_manager.api.auth_routes import get_jwt_secret
    from ciris_manager.api.auth_service import (
        AuthService,
        InMemorySessionStore,
        MockOAuthProvider,
        SQLiteUserStore,
    )

    secret = get_jwt_secret(env.get("MANAGER_AUTH_SECRET") or env.get("MANAGER_JWT_SECRET"))
    if secret is None:
        raise SystemExit("No usable MANAGER_AUTH_SECRET or MANAGER_JWT_SECRET in the env file")
    if not auth_db.exists():
        raise SystemExit(f"No login database at {auth_db}; has the manager run on this host?")

    user_store = SQLiteUserStore(auth_db)
    existing = user_store.get_user_by_email(email)
    name = (existing or {}).get("name") or email
    user_id = user_store.create_or_update_user(email, {"email": email, "name": name})
    if not user_store.is_user_authorized(email):
        raise SystemExit(f"{email} is marked not authorized in {auth_db}; not issuing a token")
    # The provider is never called: this only signs a token.
    service = AuthService(
        oauth_provider=MockOAuthProvider(),
        session_store=InMemorySessionStore(),
        user_store=user_store,
        jwt_secret=secret,
        jwt_expiration_hours=hours,
    )
    return service.create_jwt_token(
        {"user_id": user_id, "email": email, "name": name, "issued_by": "mint-token"}
    )


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ciris-manager-mint-token",
        description="Issue a manager login token on the manager host (break-glass).",
    )
    parser.add_argument("email", help="Account to sign in, an @ciris.ai address")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE)
    parser.add_argument("--auth-db", help="Login database (default: the service user's)")
    parser.add_argument("--service-user", default=DEFAULT_SERVICE_USER)
    parser.add_argument("--hours", type=int, default=MAX_HOURS, help=f"1 to {MAX_HOURS}")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)

    email = args.email.strip().lower()
    if not email.endswith("@ciris.ai") or email.count("@") != 1:
        parser.error("only @ciris.ai accounts may sign in to the manager")
    if not 1 <= args.hours <= MAX_HOURS:
        parser.error(f"--hours must be between 1 and {MAX_HOURS}")

    env_path = Path(args.env_file)
    try:
        env = read_env_file(env_path)
    except PermissionError:
        raise SystemExit(f"Cannot read {env_path}: run this as root on the manager host")

    auth_db = Path(args.auth_db) if args.auth_db else default_auth_db(args.service_user)
    token = mint(email, env, auth_db, args.hours)

    who = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
    print(
        f"Issued a {args.hours} h manager token for {email} (run by {who})",
        file=sys.stderr,
    )
    print(token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
