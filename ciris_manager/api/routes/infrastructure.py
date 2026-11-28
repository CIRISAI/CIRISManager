"""
Infrastructure routes - ports and deployment tokens.
"""

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException

from ..auth import get_current_user_dependency as get_current_user
from .dependencies import auth_dependency, get_manager, get_token_manager
from .models import AllocatedPortsResponse, PortRange

logger = logging.getLogger(__name__)

router = APIRouter(tags=["infrastructure"])


@router.get("/ports/allocated", response_model=AllocatedPortsResponse)
async def get_allocated_ports(
    manager: Any = Depends(get_manager),
) -> AllocatedPortsResponse:
    """Get allocated ports."""
    return AllocatedPortsResponse(
        allocated=list(manager.port_manager.allocated_ports.values()),
        reserved=list(manager.port_manager.reserved_ports),
        range=PortRange(
            start=manager.port_manager.start_port,
            end=manager.port_manager.end_port,
        ),
    )


@router.get("/deployment/tokens")
async def get_deployment_tokens(
    token_manager: Any = Depends(get_token_manager),
    _user: Dict[str, str] = Depends(get_current_user),
) -> Dict[str, Any]:
    """
    Get deployment tokens for GitHub secrets configuration.
    Only accessible to @ciris.ai users.
    """
    deploy_tokens = token_manager.get_all_tokens()
    return {
        "status": "success",
        "tokens": {
            "CIRISAI/CIRISAgent": {
                "secret_name": "DEPLOY_TOKEN",
                "secret_value": deploy_tokens.get("agent", ""),
            },
            "CIRISAI/CIRISGUI": {
                "secret_name": "DEPLOY_TOKEN",
                "secret_value": deploy_tokens.get("gui", ""),
            },
        },
        "instructions": "Add these as repository secrets in GitHub Settings > Secrets and variables > Actions",
    }


@router.post("/images/cleanup")
async def cleanup_images(
    server_id: Optional[str] = None,
    dry_run: bool = True,
    manager: Any = Depends(get_manager),
    _user: Dict[str, str] = auth_dependency,
) -> Dict[str, Any]:
    """
    Remove old Docker images on an agent server (or all of them).

    Keeps images any container uses (running or stopped), the newest three per
    repository, and rollback-tagged images. Defaults to a dry run.
    """
    if server_id is not None and server_id not in manager.docker_client.list_servers():
        raise HTTPException(status_code=404, detail=f"Unknown server: {server_id}")
    if (
        not dry_run
        and getattr(manager, "deployment_orchestrator", None)
        and manager.deployment_orchestrator.has_active_deployment()
    ):
        raise HTTPException(status_code=409, detail="A deployment is in progress")

    servers = [server_id] if server_id else None
    results = await manager.cleanup_images_on_servers(server_ids=servers, dry_run=dry_run)
    logger.info(f"Image cleanup requested by {_user.get('email', 'unknown')}: {results}")
    return {"dry_run": dry_run, "servers": results}
