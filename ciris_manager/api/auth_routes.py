"""
OAuth authentication routes for CIRISManager.

Uses dependency injection for better testability.
"""

from fastapi import APIRouter, HTTPException, Request, Response, Depends, Header
from fastapi.responses import RedirectResponse
from typing import Optional, Dict, Any
import ipaddress
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from .auth_service import (
    AuthService,
    InMemorySessionStore,
    SQLiteUserStore,
    LoginNotConfigured,
    MockOAuthProvider,
    OAuthProvider,
    UnconfiguredOAuthProvider,
    TokenResponse,
)
from .google_oauth import GoogleOAuthProvider

logger = logging.getLogger(__name__)

# Global instances (configured on startup)
_auth_service: Optional[AuthService] = None

# Hosts an OAuth login may return to (set by init_auth_service). A login
# appends the new token to its return address, so an open return address
# would hand the token to whoever wrote the link.
_allowed_redirect_hosts: frozenset = frozenset()

# Shortest signing secret accepted. HS256 is only as strong as its secret.
MIN_JWT_SECRET_LENGTH = 32


def is_loopback_host(host: Optional[str]) -> bool:
    """True when the manager listens only on this machine."""
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def dev_mode_allowed(bind_host: Optional[str]) -> bool:
    """
    CIRIS_DEV_MODE signs anyone in as an admin, so it is honoured only on a
    manager that listens on loopback. Anywhere else it is refused and logged.
    """
    if os.getenv("CIRIS_DEV_MODE") != "true":
        return False
    if is_loopback_host(bind_host):
        return True
    logger.error(
        "CIRIS_DEV_MODE=true ignored: the manager listens on %s, not loopback. "
        "The mock login is refused; remove CIRIS_DEV_MODE from this host.",
        bind_host,
    )
    return False


def get_jwt_secret(explicit: Optional[str] = None) -> Optional[str]:
    """
    The secret that signs and checks login tokens.

    MANAGER_AUTH_SECRET is preferred so that it can be replaced (signing every
    token out) without touching MANAGER_JWT_SECRET, which older installs also
    derive their encryption key from. There is no built-in default.
    """
    secret = explicit or os.getenv("MANAGER_AUTH_SECRET") or os.getenv("MANAGER_JWT_SECRET")
    if not secret:
        logger.error("No MANAGER_AUTH_SECRET or MANAGER_JWT_SECRET set: logins are disabled")
        return None
    if len(secret) < MIN_JWT_SECRET_LENGTH:
        logger.error(
            "Login signing secret is shorter than %d characters: logins are disabled",
            MIN_JWT_SECRET_LENGTH,
        )
        return None
    return secret


def get_auth_service() -> AuthService:
    """Get auth service dependency."""
    if _auth_service is None:
        raise RuntimeError("Auth service not initialized")
    return _auth_service


def init_auth_service(
    google_client_id: Optional[str] = None,
    google_client_secret: Optional[str] = None,
    jwt_secret: Optional[str] = None,
    db_path: Optional[Path] = None,
    allow_mock: bool = False,
    allowed_redirect_hosts: Optional[set] = None,
) -> Optional[AuthService]:
    """
    Initialize auth service with configuration.

    Args:
        allow_mock: Use the mock provider (anyone becomes an admin). Only for a
            manager on loopback; see dev_mode_allowed().
        allowed_redirect_hosts: Hosts a login may return to, besides relative paths.
    """
    global _auth_service, _allowed_redirect_hosts

    _allowed_redirect_hosts = frozenset(h.lower() for h in (allowed_redirect_hosts or ()))

    # Use environment variables if not provided
    client_id = google_client_id or os.getenv("GOOGLE_CLIENT_ID")
    client_secret = google_client_secret or os.getenv("GOOGLE_CLIENT_SECRET")
    jwt_secret_value = get_jwt_secret(jwt_secret)
    if jwt_secret_value is None:
        _auth_service = None
        return None
    # Use HOME env var for system services (Path.home() uses /etc/passwd which may be incorrect)
    home_dir = Path(os.environ.get("HOME", Path.home()))
    db_path = db_path or home_dir / ".config" / "ciris-manager" / "auth.db"

    # Check for dev mode
    # Declare with Protocol type
    oauth_provider: OAuthProvider

    if allow_mock:
        logger.warning("Using mock OAuth provider: anyone who opens the login is an admin")
        oauth_provider = MockOAuthProvider()
    elif not client_id or not client_secret or client_id == "mock-local-testing":
        # No browser login, but tokens issued on the host still need checking.
        logger.warning("Google OAuth not configured: browser logins are refused")
        oauth_provider = UnconfiguredOAuthProvider()
    else:
        # Create Google OAuth provider
        oauth_provider = GoogleOAuthProvider(
            client_id=client_id, client_secret=client_secret, hd_domain="ciris.ai"
        )

    session_store = InMemorySessionStore()
    user_store = SQLiteUserStore(db_path)

    _auth_service = AuthService(
        oauth_provider=oauth_provider,
        session_store=session_store,
        user_store=user_store,
        jwt_secret=jwt_secret_value,
    )

    return _auth_service


def _get_callback_url(request: Request) -> str:
    """Determine OAuth callback URL based on environment."""
    if request.url.hostname in ["localhost", "127.0.0.1"]:
        return "http://localhost:8888/manager/v1/oauth/callback"
    return "https://agents.ciris.ai/manager/oauth/callback"


def _is_allowed_redirect(redirect_uri: str) -> bool:
    """
    A login may return to a path on this site, or to an https address on one
    of the allowed hosts (http only for loopback). Nothing else: the token is
    appended to the address.
    """
    if any(c in redirect_uri for c in "\\\r\n\t ") or redirect_uri.startswith("//"):
        return False
    if redirect_uri.startswith("/"):
        return True
    try:
        parts = urlsplit(redirect_uri)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    if parts.username or parts.password or not host:
        return False
    if parts.scheme == "https":
        return host in _allowed_redirect_hosts
    if parts.scheme == "http":
        return is_loopback_host(host) and host in _allowed_redirect_hosts
    return False


def _get_redirect_uri(request: Request, redirect_uri: Optional[str]) -> str:
    """Determine redirect URI after OAuth. Refuses an address off our own hosts."""
    if redirect_uri:
        if not _is_allowed_redirect(redirect_uri):
            raise HTTPException(status_code=400, detail="redirect_uri is not allowed")
        return redirect_uri
    return "/manager/"


def create_auth_routes(allow_dev_token: bool = False) -> APIRouter:
    """
    Create authentication routes.

    Args:
        allow_dev_token: Mount POST /dev/token. Only for a manager on loopback
            (see dev_mode_allowed); production gets tokens through Google or
            ciris-manager-mint-token on the host.
    """
    router = APIRouter()
    oauth_error_msg = "OAuth not configured"

    @router.get("/oauth/login")
    async def google_login(
        request: Request,
        redirect_uri: Optional[str] = None,
        auth_service: AuthService = Depends(get_auth_service),
    ) -> RedirectResponse:
        """Initiate Google OAuth login flow."""
        if not auth_service:
            raise HTTPException(status_code=500, detail=oauth_error_msg)

        final_redirect_uri = _get_redirect_uri(request, redirect_uri)
        callback_url = _get_callback_url(request)

        try:
            state, auth_url = await auth_service.initiate_oauth_flow(
                redirect_uri=final_redirect_uri, callback_url=callback_url
            )
            return RedirectResponse(url=auth_url)
        except LoginNotConfigured as e:
            raise HTTPException(status_code=503, detail=str(e))
        except Exception as e:
            logger.error(f"OAuth initiation failed: {e}")
            raise HTTPException(status_code=500, detail="Failed to initiate OAuth")

    @router.get("/oauth/callback")
    async def google_callback(
        request: Request,
        code: Optional[str] = None,
        state: Optional[str] = None,
        token: Optional[str] = None,
        auth_service: AuthService = Depends(get_auth_service),
    ) -> RedirectResponse:
        """Handle Google OAuth callback or token redirect."""
        # If we have a token already, just redirect to manager
        if token and not code:
            return RedirectResponse(url=f"/manager/?token={token}")

        # Otherwise handle normal OAuth flow
        if not code or not state:
            raise HTTPException(status_code=400, detail="Missing OAuth parameters")
        if not auth_service:
            raise HTTPException(status_code=500, detail=oauth_error_msg)

        try:
            result = await auth_service.handle_oauth_callback(code, state)

            # Redirect with token in URL (like original implementation)
            # This matches how the frontend expects to receive the token
            # Check if redirect_uri already has query parameters
            if "?" in result["redirect_uri"]:
                redirect_url = f"{result['redirect_uri']}&token={result['access_token']}"
            else:
                redirect_url = f"{result['redirect_uri']}?token={result['access_token']}"

            # Also set JWT cookie for future API calls
            response = RedirectResponse(url=redirect_url)
            response.set_cookie(
                key="manager_token",
                value=result["access_token"],
                httponly=True,
                secure=request.url.scheme == "https",
                samesite="lax",
                max_age=86400,  # 24 hours
            )

            return response

        except ValueError as e:
            logger.error(f"OAuth callback error: {e}")
            raise HTTPException(status_code=400, detail=str(e))
        except Exception as e:
            logger.error(f"OAuth callback failed: {e}")
            logger.error(f"Exception type: {type(e).__name__}")
            logger.error(f"Exception args: {e.args}")
            import traceback

            logger.error(f"Traceback: {traceback.format_exc()}")
            raise HTTPException(status_code=500, detail="Authentication failed")

    @router.post("/oauth/logout")
    async def logout(response: Response) -> Dict[str, str]:
        """Logout by clearing the JWT cookie."""
        response.delete_cookie("manager_token")
        return {"message": "Logged out successfully"}

    @router.get("/oauth/user")
    async def get_current_user(
        authorization: Optional[str] = Header(None),
        auth_service: AuthService = Depends(get_auth_service),
    ) -> Dict[str, Any]:
        """Get current authenticated user."""
        if not auth_service:
            raise HTTPException(status_code=500, detail=oauth_error_msg)

        user = auth_service.get_current_user(authorization)
        if not user:
            raise HTTPException(status_code=401, detail="Not authenticated")

        return {"user": user}

    # Dev token endpoint for local development (manager on loopback only)
    if allow_dev_token:
        logger.info("Dev mode enabled - /dev/token endpoint available (localhost only)")

        @router.post("/dev/token")
        async def get_dev_token(
            request: Request,
            auth_service: AuthService = Depends(get_auth_service),
        ) -> TokenResponse:
            """
            Get a development token (only available in dev mode from localhost).

            Security: This endpoint only accepts requests from localhost/127.0.0.1/::1.
            This ensures dev tokens can only be generated from scripts running on the
            manager server itself, not from remote clients.
            """
            if not auth_service:
                raise HTTPException(status_code=500, detail=oauth_error_msg)

            # Security: only a direct local caller. A request relayed by a
            # proxy on this machine also arrives from loopback, so any
            # forwarding header refuses it.
            client_host = request.client.host if request.client else None
            proxied = any(
                h in request.headers for h in ("x-forwarded-for", "x-real-ip", "forwarded")
            )

            if not is_loopback_host(client_host) or proxied:
                logger.warning(
                    f"Dev token request rejected: client {client_host}, proxied={proxied}"
                )
                raise HTTPException(
                    status_code=403,
                    detail="Dev token endpoint only accessible from localhost. "
                    "Run this command on the manager server itself.",
                )

            logger.info(f"Dev token issued to localhost client: {client_host}")

            # Add dev user to user store (so is_user_authorized returns True)
            dev_email = "dev@ciris.ai"
            dev_user_info = {
                "email": dev_email,
                "name": "Dev User",
                "picture": None,
            }
            auth_service.user_store.create_or_update_user(dev_email, dev_user_info)

            # Create JWT token for dev user
            dev_user = {
                "id": "dev-user-123",
                "email": dev_email,
                "name": "Dev User",
            }

            from ciris_manager.models import OAuthUser

            user = OAuthUser(id="dev-user", email=dev_email, name="Dev User")
            token = auth_service.create_jwt_token(dev_user)
            return TokenResponse.create(access_token=token, user=user)

    return router


def get_current_user_dependency(
    request: Request,
    authorization: Optional[str] = Header(None),
    auth_service: AuthService = Depends(get_auth_service),
) -> Dict[str, Any]:
    """FastAPI dependency to get current authenticated user."""
    if not auth_service:
        raise HTTPException(
            status_code=500, detail="OAuth not configured"
        )  # Keep for external dependency

    # Try authorization header first
    user = auth_service.get_current_user(authorization)

    # If no auth header, try cookie
    if not user:
        token = request.cookies.get("manager_token")
        if token:
            user = auth_service.get_current_user(f"Bearer {token}")

    if not user:
        raise HTTPException(status_code=401, detail="Not authenticated")

    return user
