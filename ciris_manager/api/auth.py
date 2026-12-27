"""
OAuth authentication for CIRISManager.

This module maintains backward compatibility while using the new
service-based implementation.
"""

import logging
from pathlib import Path
import os
from typing import Optional

from .auth_routes import (
    create_auth_routes,
    init_auth_service,
    get_current_user_dependency,
    dev_mode_allowed,
)
from .auth_service import TokenResponse

logger = logging.getLogger(__name__)


# Backward compatibility - load OAuth config
def load_oauth_config(
    bind_host: Optional[str] = None, allowed_redirect_hosts: Optional[set] = None
) -> bool:
    """
    Load OAuth configuration: Google from file or environment, or the mock
    provider when dev mode is allowed (manager on loopback only).

    Args:
        bind_host: Address the manager listens on.
        allowed_redirect_hosts: Hosts a login may return to.
    """
    hosts = set(allowed_redirect_hosts or ())
    allow_mock = dev_mode_allowed(bind_host)
    if allow_mock:
        hosts |= {"localhost", "127.0.0.1"}
        logger.info("Dev mode on a loopback manager: using mock OAuth")
        return (
            init_auth_service(
                google_client_id="mock-local-testing",
                google_client_secret="mock-secret",
                allow_mock=True,
                allowed_redirect_hosts=hosts,
            )
            is not None
        )

    oauth_path = Path.home() / "shared/oauth/google_oauth_manager.json"

    if oauth_path.exists():
        try:
            import json

            with open(oauth_path) as f:
                config = json.load(f)

            # Initialize auth service with config
            if init_auth_service(
                google_client_id=config.get("client_id"),
                google_client_secret=config.get("client_secret"),
                allowed_redirect_hosts=hosts,
            ):
                logger.info("Loaded Google OAuth configuration for manager")
                return True
        except Exception as e:
            logger.error(f"Failed to load OAuth config: {e}")

    # Try environment variables
    client_id = os.getenv("GOOGLE_CLIENT_ID")
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET")

    if client_id and client_secret:
        return (
            init_auth_service(
                google_client_id=client_id,
                google_client_secret=client_secret,
                allowed_redirect_hosts=hosts,
            )
            is not None
        )

    # No Google client: browser logins are refused, but the service still
    # checks tokens issued on the host (ciris-manager-mint-token).
    init_auth_service(allowed_redirect_hosts=hosts)
    return False


# Re-export for backward compatibility
__all__ = [
    "create_auth_routes",
    "load_oauth_config",
    "get_current_user_dependency",
    "TokenResponse",
]
