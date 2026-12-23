"""
Deployment orchestrator for CD operations.

Handles canary deployments, graceful shutdowns, and agent update coordination.

This module is organized into the following sections:
- Initialization and state management
- Deployment lifecycle (start, stage, launch, cancel)
- Canary deployment logic
- Agent update operations
- Container recreation
- Rollback operations
- Preview and status queries
"""

import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Any, cast
from uuid import uuid4
import httpx
import aiofiles  # type: ignore

from ciris_manager.agent_auth import get_agent_auth
from ciris_manager.models import (
    AgentInfo,
    UpdateNotification,
    DeploymentStatus,
    AgentUpdateResponse,
)
from ciris_manager.docker_registry import DockerRegistryClient
from ciris_manager.utils.compose_command import compose_cmd
from ciris_manager.utils.log_sanitizer import sanitize_agent_id, sanitize_for_log

# Import from helper modules
from ciris_manager.deployment.helpers import (
    build_version_reason,
    format_changelog_for_agent,
    get_risk_indicator,
)
from ciris_manager.deployment.state import DeploymentState, add_event
from ciris_manager.deployment.containers import ContainerOperations
from ciris_manager.deployment.store_deletion import fresh_data as wants_fresh_data, with_fresh_data

logger = logging.getLogger(__name__)

# How long to wait for an agent to finish its own shutdown before giving up and
# handing off to the delayed-restart monitor. The agent's shutdown is an
# LLM-driven ritual (DMA evaluations, model round-trips), so this is minutes-
# scale work, not seconds. Previously the wait was a no-op - it inspected the
# local Docker socket on a host with no agent containers and read the resulting
# error as "stopped" - so the agent was killed ~10s after being asked to stop.
SHUTDOWN_WAIT_SECONDS = 180

# SIGTERM -> SIGKILL grace on the fallback hard stop during recreate. Only
# reached when the graceful wait above already timed out, but 10s was short
# enough to guarantee a mid-thought kill whenever it was reached.
CONTAINER_STOP_GRACE_SECONDS = 30

# Maximum minutes the canary will wait for an agent to transition WAKEUP -> WORK
# before declaring the phase failed. Empirically the post-2.7.x CIRIS agent takes
# 6-9 minutes to complete WAKEUP on the production fleet (LLM-bound), so the
# previous 5-min cap was producing false-negative phase failures while agents
# were still healthily progressing through cognitive bootstrap.
DEFAULT_WAIT_FOR_WORK_MINUTES = 15

# The shared GUI container runs on the FULL-deployment server (agents.ciris.ai),
# never on the manager host. Reach it through that server's Docker API.
GUI_SERVER_ID = "main"
GUI_CONTAINER_NAME = "ciris-gui"
# Healthcheck interval in the image is 30s, so the first verdict lands ~30s in.
GUI_HEALTH_TIMEOUT_SECONDS = 150

# Global deployment orchestrator instance
_orchestrator: Optional["DeploymentOrchestrator"] = None


def get_deployment_orchestrator() -> "DeploymentOrchestrator":
    """Get the global deployment orchestrator instance."""
    global _orchestrator
    if _orchestrator is None:
        from ciris_manager.manager_core import get_manager

        manager = get_manager()
        _orchestrator = DeploymentOrchestrator(manager)
    return _orchestrator


class DeploymentOrchestrator:
    """Orchestrates deployments across agent fleet."""

    def __init__(self, manager: Optional[Any] = None) -> None:
        """Initialize deployment orchestrator."""
        self.deployments: Dict[str, DeploymentStatus] = {}
        self.pending_deployments: Dict[
            str, DeploymentStatus
        ] = {}  # Staged deployments awaiting approval
        self.current_deployment: Optional[str] = None
        self._deployment_lock = asyncio.Lock()
        self.deployment_paused: Dict[str, bool] = {}  # Track paused deployments
        self.manager = manager

        # Track background tasks to prevent garbage collection
        self._background_tasks: set = set()

        # The running task for each deployment, keyed by id, so a cancellation
        # can stop the work rather than only annotating the record. Without
        # this a cancelled canary carried on into its later phases and shut
        # down agents long after the operator had stopped it.
        self._deployment_tasks: Dict[str, asyncio.Task] = {}

        # Deferred recovery - set during __init__, run on first async operation
        # This avoids calling asyncio.create_task() from synchronous __init__
        self._pending_recovery_deployment: Optional[DeploymentStatus] = None
        self._recovery_started = False

        # Agent directory path
        self.agent_dir = Path("/opt/ciris/agents")

        # Initialize state manager
        self._state_manager = DeploymentState()
        self.state_dir = self._state_manager.state_dir
        self.deployment_state_file = self._state_manager.deployment_state_file

        # Initialize container operations
        self._container_ops = ContainerOperations(manager)

        # Load persisted state on startup
        self._load_state()

        # Initialize Docker registry client with GitHub token if available
        github_token = os.getenv("GITHUB_TOKEN") or os.getenv("CIRIS_GITHUB_TOKEN")
        self.registry_client = DockerRegistryClient(auth_token=github_token)

        # Validate canary group configuration on startup
        self._validate_canary_groups()

    def _load_state(self) -> None:
        """Load deployment state from persistent storage (sync version for __init__)."""
        if self.deployment_state_file.exists():
            try:
                with open(self.deployment_state_file, "r") as f:
                    state = json.load(f)
                    # Restore deployments
                    for deployment_id, deployment_data in state.get("deployments", {}).items():
                        self.deployments[deployment_id] = DeploymentStatus(**deployment_data)
                    # Restore pending deployments
                    for deployment_id, deployment_data in state.get(
                        "pending_deployments", {}
                    ).items():
                        self.pending_deployments[deployment_id] = DeploymentStatus(
                            **deployment_data
                        )
                    # Restore current deployment
                    self.current_deployment = state.get("current_deployment")
                    logger.info(
                        f"Loaded deployment state with {len(self.deployments)} deployments "
                        f"and {len(self.pending_deployments)} pending deployments"
                    )

                    # Check for in-progress deployments that need recovery or marking as failed
                    # First check the current deployment if set
                    if self.current_deployment and self.current_deployment in self.deployments:
                        deployment = self.deployments[self.current_deployment]
                        if deployment.status == "in_progress":
                            # Check if we have agents that were in the middle of being restarted
                            if deployment.agents_pending_restart or deployment.agents_in_progress:
                                logger.warning(
                                    f"Found interrupted deployment {self.current_deployment} after restart. "
                                    f"Agents pending restart: {deployment.agents_pending_restart}, "
                                    f"Agents in progress: {list(deployment.agents_in_progress.keys())}"
                                )
                                # Mark for deferred recovery - don't use asyncio.create_task in __init__!
                                # The recovery will be triggered on the first async operation.
                                self._pending_recovery_deployment = deployment
                                logger.info(
                                    "Deployment recovery deferred - will run on first async operation"
                                )
                            else:
                                logger.warning(
                                    f"Found in-progress deployment {self.current_deployment} after restart. "
                                    "Marking as failed due to manager restart during deployment."
                                )
                                deployment.status = "failed"
                                deployment.completed_at = datetime.now(timezone.utc).isoformat()
                                deployment.message = "Deployment interrupted by manager restart"
                                # Clear the current deployment lock to allow new deployments
                                self.current_deployment = None
                                self._save_state()

                    # A current_deployment that is unknown or completed is a stale
                    # lock: nothing will ever clear it, and every new deployment
                    # would be refused as "already in progress". (A failed one keeps
                    # the lock on purpose, until an operator cancels it.)
                    if self.current_deployment:
                        current = self.deployments.get(self.current_deployment)
                        if current is None or current.status == "completed":
                            logger.warning(
                                f"Clearing stale current_deployment {self.current_deployment} "
                                f"(status: {current.status if current else 'unknown'})"
                            )
                            self.current_deployment = None
                            self._save_state()

                    # Also scan all deployments for stale in-progress status (where current_deployment was cleared)
                    stale_threshold = datetime.now(timezone.utc).timestamp() - (
                        10 * 60
                    )  # 10 minutes
                    for deployment_id, deployment in list(self.deployments.items()):
                        if deployment.status == "in_progress" and deployment.started_at:
                            started_timestamp = datetime.fromisoformat(
                                deployment.started_at.replace("Z", "+00:00")
                            ).timestamp()
                            if started_timestamp < stale_threshold:
                                logger.warning(
                                    f"Found stale in-progress deployment {deployment_id} after restart. "
                                    f"Started at {deployment.started_at}, marking as failed."
                                )
                                deployment.status = "failed"
                                deployment.completed_at = datetime.now(timezone.utc).isoformat()
                                deployment.message = (
                                    "Deployment marked as failed - stale after manager restart"
                                )
                                self._save_state()
            except Exception as e:
                logger.warning(f"Failed to load deployment state: {e}")

    def _save_state(self) -> None:
        """Save deployment state synchronously (for compatibility)."""
        self._state_manager.save_sync(
            self.deployments, self.pending_deployments, self.current_deployment
        )

    async def _save_state_async(self) -> None:
        """Save deployment state to persistent storage (async version)."""
        await self._state_manager.save_async(
            self.deployments, self.pending_deployments, self.current_deployment
        )

    async def stop(self) -> None:
        """Save state before shutdown."""
        logger.info("Saving deployment state before shutdown...")
        self._save_state()
        logger.info(
            f"Deployment state saved: {len(self.deployments)} deployments, {len(self.pending_deployments)} pending"
        )

    async def _run_deferred_recovery(self) -> None:
        """
        Run deferred deployment recovery if needed.

        This is called from async methods to handle recovery that was deferred
        during __init__ (since we can't call asyncio.create_task from __init__).
        """
        if self._pending_recovery_deployment and not self._recovery_started:
            self._recovery_started = True
            deployment = self._pending_recovery_deployment
            self._pending_recovery_deployment = None
            logger.info(f"Running deferred recovery for deployment {deployment.deployment_id}")
            # Create the recovery task now that we're in an async context
            task = asyncio.create_task(self._recover_interrupted_deployment(deployment))
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

    def _validate_canary_groups(self) -> None:
        """
        Validate canary group configuration on startup.

        Checks for common issues like missing explorers, unbalanced groups,
        or no agents assigned to canary groups.
        """
        if not self.manager or not hasattr(self.manager, "agent_registry"):
            logger.warning("Cannot validate canary groups - no agent registry available")
            return

        try:
            groups = self.manager.agent_registry.get_agents_by_canary_group()

            explorers = groups.get("explorer", [])
            early_adopters = groups.get("early_adopter", [])
            general = groups.get("general", [])
            unassigned = groups.get("unassigned", [])

            total_assigned = len(explorers) + len(early_adopters) + len(general)
            total_agents = total_assigned + len(unassigned)

            if total_agents == 0:
                logger.info("No agents registered yet - skipping canary validation")
                return

            # Critical: No explorers
            if not explorers:
                logger.error(
                    "⚠️  CRITICAL: No explorer agents assigned! "
                    "Canary deployments will skip the explorer phase. "
                    "This reduces deployment safety."
                )

            # Critical: No early adopters
            if not early_adopters:
                logger.error(
                    "⚠️  CRITICAL: No early adopter agents assigned! "
                    "Canary deployments will skip the early adopter phase. "
                    "This reduces deployment safety."
                )

            # Warning: Unassigned agents
            if unassigned:
                logger.warning(
                    f"⚠️  {len(unassigned)} agents have no canary group assignment "
                    f"and will not participate in deployments: "
                    f"{[a.agent_id for a in unassigned]}"
                )

            # Warning: Unbalanced distribution
            if total_assigned > 0:
                explorer_pct = len(explorers) / total_assigned * 100
                early_adopter_pct = len(early_adopters) / total_assigned * 100

                if explorer_pct > 20:
                    logger.warning(
                        f"⚠️  Explorer group is {explorer_pct:.0f}% of agents "
                        f"(recommended: 10-15%). Consider moving some to general."
                    )

                if early_adopter_pct > 30:
                    logger.warning(
                        f"⚠️  Early adopter group is {early_adopter_pct:.0f}% of agents "
                        f"(recommended: 15-25%). Consider moving some to general."
                    )

            # Info: Current distribution
            logger.info(
                f"Canary group distribution: "
                f"{len(explorers)} explorers ({[a.agent_id for a in explorers]}), "
                f"{len(early_adopters)} early adopters ({[a.agent_id for a in early_adopters]}), "
                f"{len(general)} general ({[a.agent_id for a in general]})"
            )

        except Exception as e:
            logger.error(f"Failed to validate canary groups: {e}")

    def _get_agent_url(self, agent: AgentInfo) -> str:
        """
        Get the correct base URL for an agent's API based on its server.

        Args:
            agent: Agent information including server_id

        Returns:
            Base URL for the agent's API (e.g., "http://localhost:8001" or "http://10.2.96.4:8001")
        """
        if not self.manager or not hasattr(self.manager, "docker_client"):
            # Fallback to localhost if manager not available
            return f"http://localhost:{agent.api_port}"

        try:
            server_config = self.manager.docker_client.get_server_config(agent.server_id)

            if server_config.is_local:
                # Local agents accessible via localhost
                return f"http://localhost:{agent.api_port}"
            else:
                # Remote agents accessible via VPC IP
                return f"http://{server_config.vpc_ip}:{agent.api_port}"
        except Exception as e:
            logger.warning(
                f"Could not determine server config for {agent.agent_id}, using localhost: {e}"
            )
            return f"http://localhost:{agent.api_port}"

    def _add_event(
        self, deployment_id: str, event_type: str, message: str, details: Optional[dict] = None
    ) -> None:
        """Add an event to deployment timeline."""
        deployment = self.deployments.get(deployment_id) or self.pending_deployments.get(
            deployment_id
        )
        # Use the add_event helper from state module
        add_event(deployment, event_type, message, details)
        logger.debug(f"Deployment {deployment_id[:8]}: {event_type} - {message}")
        # Save state after adding event
        self._save_state()

    async def start_single_agent_deployment(
        self, notification: UpdateNotification, agent: AgentInfo
    ) -> DeploymentStatus:
        """
        Start a deployment for a single agent (for testing purposes).

        This method allows targeted deployment to a specific agent,
        bypassing canary groups and deploying immediately.

        Args:
            notification: Update notification with target version
            agent: The specific agent to deploy to

        Returns:
            Deployment status
        """
        async with self._deployment_lock:
            if self.current_deployment:
                raise ValueError(f"Deployment {self.current_deployment} already in progress")

            deployment_id = str(uuid4())

            # Pull the new image on the target agent's server
            logger.info(
                f"Pulling image {notification.agent_image} for single agent deployment on server {agent.server_id}"
            )
            if notification.agent_image:
                try:
                    # Get Docker client for the agent's server
                    if not self.manager:
                        raise RuntimeError("Manager not initialized")
                    docker_client = self.manager.docker_client.get_client(agent.server_id)
                    docker_client.images.pull(notification.agent_image)
                    logger.info(
                        f"Successfully pulled {notification.agent_image} on server {agent.server_id}"
                    )
                except Exception as e:
                    logger.error(
                        f"Failed to pull image {notification.agent_image} on server {agent.server_id}: {e}"
                    )
                    return DeploymentStatus(
                        deployment_id=deployment_id,
                        notification=notification,
                        agents_total=1,
                        agents_updated=0,
                        agents_deferred=0,
                        agents_failed=1,
                        started_at=datetime.now(timezone.utc).isoformat(),
                        staged_at=None,
                        completed_at=datetime.now(timezone.utc).isoformat(),
                        status="failed",
                        message=f"Failed to pull image on server {agent.server_id}: {str(e)}",
                        canary_phase=None,
                    )

            # Check if agent actually needs updating
            if not notification.agent_image:
                raise ValueError("Agent image is required for deployment")
            needs_update = await self._agent_needs_update(agent, notification.agent_image)

            if not needs_update:
                logger.info(f"Agent {agent.agent_id} already running {notification.agent_image}")
                return DeploymentStatus(
                    deployment_id=deployment_id,
                    notification=notification,
                    agents_total=1,
                    agents_updated=0,
                    agents_deferred=0,
                    agents_failed=0,
                    started_at=datetime.now(timezone.utc).isoformat(),
                    staged_at=None,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    status="completed",
                    message=f"Agent {agent.agent_id} already running target version",
                    canary_phase=None,
                )

            # Create deployment status
            status = DeploymentStatus(
                deployment_id=deployment_id,
                notification=notification,
                agents_total=1,
                agents_updated=0,
                agents_deferred=0,
                agents_failed=0,
                started_at=datetime.now(timezone.utc).isoformat(),
                staged_at=None,
                completed_at=None,
                status="in_progress",
                message=f"Single agent deployment to {agent.agent_id}: {notification.message}",
                canary_phase=None,  # No canary for single agent
            )

            self.deployments[deployment_id] = status
            self.current_deployment = deployment_id

            # Persist state
            self._save_state()

            # Start the deployment in background
            task = asyncio.create_task(
                self._execute_single_agent_deployment(deployment_id, notification, agent)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            self._register_deployment_task(deployment_id, task)

            return status

    async def _execute_single_agent_deployment(
        self, deployment_id: str, notification: UpdateNotification, agent: AgentInfo
    ) -> None:
        """Execute single agent deployment."""
        try:
            status = self.deployments[deployment_id]

            # Update the single agent
            logger.info(f"Updating agent {agent.agent_id} to {notification.agent_image}")
            update_response = await self._update_single_agent(deployment_id, notification, agent)

            if update_response.decision == "accept":
                status.agents_updated = 1

                # The swap is done and the container is up. Everything below is
                # verification, which mutates no shared state - so release the
                # global deployment mutex here instead of in the finally.
                #
                # Holding it through the wait serialises every other agent for up
                # to DEFAULT_WAIT_FOR_WORK_MINUTES. When agents were stuck short of
                # WORK, that ran to the full 15 minutes on every deployment, and a
                # five-agent rollout could only proceed by cancelling deployments
                # that had already succeeded, purely to reclaim the mutex.
                self.current_deployment = None
                self._save_state()

                # Wait for agent to reach WORK state
                logger.info(f"Waiting for agent {agent.agent_id} to reach WORK state")
                success, results = await self._check_canary_group_health(
                    deployment_id=deployment_id,
                    agents=[agent],
                    phase_name="single_agent",
                    wait_for_work_minutes=DEFAULT_WAIT_FOR_WORK_MINUTES,
                    stability_minutes=1,  # 1 minute stability
                )

                if success:
                    status.status = "completed"
                    status.message = f"Successfully deployed to {agent.agent_id}"

                    # Version tracking now handled internally by DeploymentOrchestrator
                    # No external version tracker needed
                else:
                    status.status = "failed"
                    status.agents_failed = 1
                    status.agents_updated = 0
                    status.message = f"Agent {agent.agent_id} failed to reach stable WORK state"

            elif update_response.decision == "defer":
                status.agents_deferred = 1
                status.status = "completed"
                status.message = f"Agent {agent.agent_id} deferred the update"
            else:
                status.agents_failed = 1
                status.status = "failed"
                status.message = (
                    f"Agent {agent.agent_id} rejected the update: {update_response.reason}"
                )

            status.completed_at = datetime.now(timezone.utc).isoformat()

        except Exception as e:
            logger.error(f"Single agent deployment {deployment_id} failed: {e}")
            status.status = "failed"
            status.agents_failed = 1
            status.message = f"Deployment failed: {str(e)}"
            status.completed_at = datetime.now(timezone.utc).isoformat()
        finally:
            # Only release the lock if it is still ours. Cancellation clears it
            # up front, so by the time this runs a newer deployment may already
            # hold it - and clearing that one would let a third start alongside.
            if self.current_deployment == deployment_id:
                self.current_deployment = None
            self._save_state()

    async def _agent_needs_update(self, agent: AgentInfo, target_image: str) -> bool:
        """Check if a specific agent needs updating to target image."""
        try:
            if not self.manager or not hasattr(self.manager, "docker_client"):
                logger.warning(
                    f"Cannot check if agent {agent.agent_id} needs update - no docker client"
                )
                return True  # Assume update needed

            client = self.manager.docker_client.get_client(agent.server_id)

            # Get container - this will raise if container doesn't exist
            container = client.containers.get(agent.container_name)

            # Check if container is actually running
            container.reload()  # Refresh container state
            if container.status != "running":
                logger.info(f"Container {agent.container_name} is {container.status}, needs update")
                return True

            current_image: str = ""
            if container.image and container.image.tags:
                current_image = container.image.tags[0]
            elif container.image and container.image.id:
                current_image = container.image.id
            else:
                # Can't determine current image, assume update needed
                return True

            # Normalize image names for comparison
            if current_image and ":" in current_image:
                current = current_image.split(":")[-1]
            else:
                current = "latest"

            target = target_image.split(":")[-1] if ":" in target_image else "latest"

            needs_update = bool(current != target)
            logger.info(
                f"Image check for {agent.agent_id}: current={current}, target={target}, needs_update={needs_update}"
            )
            return needs_update

        except Exception as e:
            logger.warning(f"Could not check if agent {agent.agent_id} needs update: {e}")
            return True  # Assume update needed if we can't check

    async def start_deployment(
        self,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> DeploymentStatus:
        """
        Start a new deployment.

        Args:
            notification: Update notification from CD
            agents: List of all agents

        Returns:
            Deployment status
        """
        # Run any deferred recovery from __init__
        await self._run_deferred_recovery()

        async with self._deployment_lock:
            if self.current_deployment:
                raise ValueError(f"Deployment {self.current_deployment} already in progress")

            # Pull new images first to ensure we have the latest
            logger.info("Pulling new images before checking for updates...")
            pull_results = await self._pull_images(notification)

            if not pull_results["success"]:
                logger.error(f"Failed to pull images: {pull_results.get('error', 'Unknown error')}")
                return DeploymentStatus(
                    deployment_id=str(uuid4()),
                    notification=notification,
                    agents_total=len(agents),
                    agents_updated=0,
                    agents_deferred=0,
                    agents_failed=0,
                    started_at=datetime.now(timezone.utc).isoformat(),
                    staged_at=None,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    status="failed",
                    message=f"Failed to pull images: {pull_results.get('error', 'Unknown error')}",
                    canary_phase=None,
                )

            # Check if any agents actually need updating
            agents_needing_update, nginx_needs_update = await self._check_agents_need_update(
                notification, agents
            )

            if not agents_needing_update and not nginx_needs_update:
                # No agents need updating and no nginx update - this is a no-op deployment
                logger.info("No agents or nginx need updating - images unchanged")
                return DeploymentStatus(
                    deployment_id=str(uuid4()),
                    notification=notification,
                    agents_total=len(agents),
                    agents_updated=0,
                    agents_deferred=0,
                    agents_failed=0,
                    started_at=datetime.now(timezone.utc).isoformat(),
                    staged_at=None,
                    completed_at=datetime.now(timezone.utc).isoformat(),
                    status="completed",
                    message="No update needed - images unchanged",
                    canary_phase=None,
                )

            # Handle nginx-only updates immediately, in the background
            if nginx_needs_update and not agents_needing_update:
                logger.info("Only nginx/GUI needs updating - deploying immediately")
                return self._new_gui_only_deployment(notification)

            deployment_id = str(uuid4())
            status = DeploymentStatus(
                deployment_id=deployment_id,
                notification=notification,
                agents_total=len(agents_needing_update),
                agents_updated=0,
                agents_deferred=0,
                agents_failed=0,
                started_at=datetime.now(timezone.utc).isoformat(),
                staged_at=None,
                completed_at=None,
                status="in_progress",
                message=notification.message,
                canary_phase="explorers" if notification.strategy == "canary" else None,
            )

            self.deployments[deployment_id] = status
            self.current_deployment = deployment_id

            # Save state after creating deployment
            self._save_state()

            # Start deployment in background with only agents that need updates
            task = asyncio.create_task(
                self._run_deployment(deployment_id, notification, agents_needing_update)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            self._register_deployment_task(deployment_id, task)

            return status

    async def stage_deployment(
        self,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> str:
        """
        Stage a deployment for human review (Wisdom-Based Deferral).

        Args:
            notification: Update notification from CD
            agents: List of all agents

        Returns:
            Deployment ID of staged deployment
        """
        deployment_id = str(uuid4())

        # Determine affected agents count
        agents_needing_update, nginx_needs_update = await self._check_agents_need_update(
            notification, agents
        )

        # Set appropriate counts based on what's being updated
        if nginx_needs_update and not agents_needing_update:
            # GUI-only update
            agents_total = 0  # No agents affected
            message = f"GUI Update: {notification.message}"
        elif agents_needing_update:
            # Agent update (possibly with GUI)
            agents_total = len(agents_needing_update)
            message = f"Staged: {notification.message}"
        else:
            # No actual updates needed
            agents_total = 0
            message = "No changes detected"

        status = DeploymentStatus(
            deployment_id=deployment_id,
            notification=notification,
            agents_total=agents_total,
            agents_updated=0,
            agents_deferred=0,
            agents_failed=0,
            started_at=None,  # Not started yet
            completed_at=None,
            status="pending",
            message=message,
            staged_at=datetime.now(timezone.utc).isoformat(),
            canary_phase=None,
        )

        self.pending_deployments[deployment_id] = status

        # Add staging event
        self._add_event(
            deployment_id,
            "staged",
            "Deployment staged for review",
            {"affected_agents": agents_total, "gui_update": nginx_needs_update},
        )

        # Version tracking now handled by DeploymentOrchestrator internal state
        # All version information stored in deployment status and notifications

        # Stage nginx version if we have one
        # Note: nginx image rarely changes, but we should track it
        # if hasattr(notification, "nginx_image") and notification.nginx_image:
        #     await tracker.stage_version(  # DISABLED - DeploymentOrchestrator handles this internally
        #         "nginx",
        #         notification.nginx_image,
        #         digest=None,
        #         deployment_id=deployment_id,
        #         deployed_by="CD Pipeline",
        #     )

        logger.info(f"Staged deployment {deployment_id} for review with version tracking")

        # Save state to persist the staged deployment
        self._save_state()

        return deployment_id

    async def get_pending_deployment(self) -> Optional[DeploymentStatus]:
        """Get the currently pending deployment if any."""
        if not self.pending_deployments:
            return None
        # Return the most recent pending deployment
        return next(iter(self.pending_deployments.values()))

    async def launch_staged_deployment(self, deployment_id: str) -> bool:
        """
        Launch a previously staged deployment.

        Args:
            deployment_id: ID of staged deployment

        Returns:
            True if deployment was launched, False if not found
        """
        if deployment_id not in self.pending_deployments:
            return False

        async with self._deployment_lock:
            if self.current_deployment:
                raise ValueError(f"Deployment {self.current_deployment} already in progress")

            deployment = self.pending_deployments.pop(deployment_id)
            deployment.status = "in_progress"
            deployment.started_at = datetime.now(timezone.utc).isoformat()

            # Determine canary phase if applicable
            if deployment.notification and deployment.notification.strategy == "canary":
                deployment.canary_phase = "explorers"

            self.deployments[deployment_id] = deployment
            self.current_deployment = deployment_id
            self._save_state()

            if deployment.notification and not deployment.notification.agent_image:
                # GUI-only: the pull and health wait outlast an HTTP request,
                # so run it in the background like an agent deployment.
                deployment.agents_total = 0
                self._spawn_gui_only_deployment(deployment_id, deployment.notification)
                logger.info(f"Launched staged GUI-only deployment {deployment_id}")
                return True

            # Get agents needing update
            from ciris_manager.docker_discovery import DockerAgentDiscovery

            if not self.manager or not self.manager.agent_registry:
                raise ValueError("Manager or agent_registry not available")

            discovery = DockerAgentDiscovery(
                self.manager.agent_registry,
                docker_client_manager=self.manager.docker_client,
            )
            agents = discovery.discover_agents()

            if not deployment.notification:
                raise ValueError(f"Deployment {deployment_id} has no notification")

            agents_needing_update, nginx_needs_update = await self._check_agents_need_update(
                deployment.notification, agents
            )

            # Check if this is a GUI-only update
            if nginx_needs_update and not agents_needing_update:
                logger.info(f"Deployment {deployment_id} is GUI-only, updating in background")
                deployment.agents_total = 0
                self._spawn_gui_only_deployment(deployment_id, deployment.notification)
                return True

            # Start normal agent deployment in background
            task = asyncio.create_task(
                self._run_deployment(deployment_id, deployment.notification, agents_needing_update)
            )
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)
            self._register_deployment_task(deployment_id, task)

            logger.info(f"Launched staged deployment {deployment_id}")
            return True

    async def reject_staged_deployment(
        self, deployment_id: str, reason: str = "Rejected by operator"
    ) -> bool:
        """
        Reject a staged deployment.

        Args:
            deployment_id: ID of staged deployment
            reason: Reason for rejection

        Returns:
            True if deployment was rejected, False if not found
        """
        if deployment_id not in self.pending_deployments:
            return False

        deployment = self.pending_deployments.pop(deployment_id)
        deployment.status = "rejected"
        deployment.completed_at = datetime.now(timezone.utc).isoformat()
        deployment.message = reason

        self.deployments[deployment_id] = deployment
        self._save_state()

        # Audit the rejection
        from ciris_manager.audit import audit_deployment_action

        audit_deployment_action("reject", deployment_id, {"reason": reason})

        logger.info(f"Rejected staged deployment {deployment_id}: {reason}")
        return True

    async def _recreate_uninterruptible(
        self,
        agent_id: str,
        server_id: Optional[str],
        image: Optional[str],
        occurrence_id: Optional[str] = None,
        fresh_data: bool = False,
    ) -> bool:
        """Recreate a container without letting a cancellation abandon it.

        `_recreate_agent_container` stops the old container, removes it, and
        only then creates the replacement. Cancelling the deployment inside
        that window would leave the agent with no container at all - so a
        cancellation issued to protect agents would be what takes one down.

        The recreate is shielded and, if a cancellation does arrive, awaited to
        completion before the cancellation is allowed to continue.
        """
        task = asyncio.ensure_future(
            self._recreate_agent_container(
                agent_id,
                server_id,
                image,
                occurrence_id=occurrence_id,
                fresh_data=fresh_data,
            )
        )
        try:
            return bool(await asyncio.shield(task))
        except asyncio.CancelledError:
            logger.warning(
                f"Cancellation arrived while recreating {agent_id} - finishing the "
                "recreate before stopping, so the agent is not left without a container"
            )
            await task
            raise

    def _register_deployment_task(self, deployment_id: str, task: "asyncio.Task") -> None:
        """Remember the task doing the work, so cancelling can stop it."""
        self._deployment_tasks[deployment_id] = task
        task.add_done_callback(lambda _t: self._deployment_tasks.pop(deployment_id, None))

    def _deployment_is_active(self, deployment_id: str) -> bool:
        """Whether this deployment is still entitled to act on agents.

        Checked immediately before anything irreversible. `Task.cancel()` only
        takes effect at the next await point, and a group update gathers across
        every agent in the phase, so cancellation alone cannot be relied on to
        arrive before the next shutdown request goes out.
        """
        deployment = self.deployments.get(deployment_id)
        if deployment is None:
            # Entries are never removed from self.deployments, so a cancelled
            # deployment is always still here to be found. An unknown id cannot
            # be a cancelled one - it is a caller error, and the KeyError that
            # follows says so far more usefully than silently declining to act.
            return True
        return deployment.status not in ("cancelled", "failed", "completed")

    async def cancel_stuck_deployment(
        self, deployment_id: str, reason: str = "Cancelled due to stuck state"
    ) -> bool:
        """
        Cancel a stuck deployment to allow restarting.

        Args:
            deployment_id: ID of stuck deployment
            reason: Reason for cancellation

        Returns:
            True if deployment was cancelled, False if not found
        """
        if deployment_id not in self.deployments:
            return False

        deployment = self.deployments[deployment_id]

        # Clear current deployment if this is it
        if self.current_deployment == deployment_id:
            self.current_deployment = None
            logger.info(f"Cleared current deployment lock for {deployment_id}")

        # Remember what it was before overwriting: the re-staging branch below
        # keys on "failed", and setting the status first silently disabled it.
        previous_status = deployment.status

        # Mark it cancelled BEFORE stopping the task. Anything already past a
        # cancellation point re-reads this status and declines to act, which is
        # what actually prevents a late shutdown request - the cancel() below
        # only lands at the next await.
        deployment.status = "cancelled"

        task = self._deployment_tasks.pop(deployment_id, None)
        if task is not None and not task.done():
            task.cancel()
            logger.info(f"Cancelled the running task for deployment {deployment_id}")

        # If this was a failed deployment, re-stage it as pending for retry
        if previous_status == "failed" and deployment.notification:
            # Create a new pending deployment with the same notification
            new_deployment_id = str(uuid4())
            new_status = DeploymentStatus(
                deployment_id=new_deployment_id,
                notification=deployment.notification,  # Re-use the same notification
                agents_total=deployment.agents_total,
                agents_updated=0,
                agents_deferred=0,
                agents_failed=0,
                started_at=None,  # Not started yet
                completed_at=None,
                status="pending",
                message=f"Ready to retry: {deployment.notification.message}",
                staged_at=datetime.now(timezone.utc).isoformat(),
                canary_phase=None,
            )

            # Add to pending deployments
            self.pending_deployments[new_deployment_id] = new_status
            logger.info(f"Re-staged failed deployment as {new_deployment_id} for retry")

            # Update the original deployment as cancelled
            deployment.status = "cancelled"
            deployment.completed_at = datetime.now(timezone.utc).isoformat()
            deployment.message = f"{reason} - Re-staged as {new_deployment_id}"
        else:
            # Just cancel normally
            deployment.status = "cancelled"
            deployment.completed_at = datetime.now(timezone.utc).isoformat()
            deployment.message = reason

        # Save state
        self._save_state()

        # Audit the cancellation
        from ciris_manager.audit import audit_deployment_action

        audit_deployment_action(
            deployment_id=deployment_id, action="deployment_cancelled", details={"reason": reason}
        )

        logger.info(f"Cancelled stuck deployment {deployment_id}: {reason}")
        return True

    async def pause_deployment(self, deployment_id: str) -> bool:
        """
        Pause an active deployment.

        Args:
            deployment_id: ID of active deployment

        Returns:
            True if deployment was paused, False if not found/not active
        """
        if deployment_id not in self.deployments:
            return False

        deployment = self.deployments[deployment_id]
        if deployment.status != "in_progress":
            return False

        self.deployment_paused[deployment_id] = True
        deployment.status = "paused"

        logger.info(f"Paused deployment {deployment_id}")
        return True

    async def rollback_deployment(
        self,
        deployment_id: str,
        target_version: str = "n-1",
        target_versions: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Initiate rollback of a deployment.

        Args:
            deployment_id: ID of deployment to rollback
            target_version: Version to rollback to ("n-1", "n-2", or specific version)
            target_versions: Granular version control per component

        Returns:
            True if rollback initiated, False if not found
        """
        if deployment_id not in self.deployments:
            return False

        deployment = self.deployments[deployment_id]
        deployment.status = "rolling_back"

        # Store rollback target in deployment metadata
        if deployment.notification:
            if not deployment.notification.metadata:
                deployment.notification.metadata = {}

            deployment.notification.metadata["rollback_target"] = target_version
            if target_versions:
                deployment.notification.metadata["rollback_targets"] = target_versions

        # Start rollback process
        task = asyncio.create_task(
            self._rollback_agents(deployment, target_version, target_versions)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        logger.info(f"Initiated rollback for deployment {deployment_id} to {target_version}")
        return True

    async def get_current_images(self) -> Dict[str, Any]:
        """Get current running container images."""
        import json

        result = {}

        try:
            # Get agent image from running containers
            process = await asyncio.create_subprocess_exec(
                "docker",
                "ps",
                "--format",
                "json",
                "--filter",
                "label=ciris.agent=true",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()

            if stdout:
                for line in stdout.decode().strip().split("\n"):
                    if line:
                        container = json.loads(line)
                        if "Image" in container:
                            result["agent_image"] = container["Image"]
                            break

            # Get GUI image from the GUI server, not the manager host
            def _gui_image() -> Optional[str]:
                container = self._gui_docker_client().containers.get(GUI_CONTAINER_NAME)
                tags = container.image.tags
                return str(tags[0]) if tags else str(container.attrs.get("Image") or "") or None

            try:
                gui = await asyncio.to_thread(_gui_image)
                if gui:
                    result["gui_image"] = gui
            except Exception as e:
                logger.warning(f"Could not read GUI image on {GUI_SERVER_ID}: {e}")

        except Exception as e:
            logger.error(f"Failed to get current images: {e}")

        return result

    async def get_rollback_versions(self, deployment_id: str) -> Optional[Dict[str, Any]]:
        """
        Get available rollback versions for a deployment.

        Returns version history for all components that can be rolled back.
        """
        if deployment_id not in self.deployments:
            return None

        result: Dict[str, Any] = {
            "deployment_id": deployment_id,
            "agent": {},  # Individual agent versions
            "gui": {},
            "nginx": {},
        }

        # Get agent versions
        if self.manager and hasattr(self.manager, "agent_registry"):
            for agent_id, agent_info in self.manager.agent_registry.agents.items():
                if hasattr(agent_info, "metadata"):
                    previous = agent_info.metadata.get("previous_images", {})
                    current = agent_info.metadata.get("current_images", {})

                    agent_versions = {
                        "current": current.get("agent_tag", current.get("agent", "unknown")),
                        "n-1": previous.get("n-1", "not available"),
                        "n-2": previous.get("n-2", "not available"),
                    }
                    result["agent"][agent_id] = agent_versions

        # Get GUI versions
        gui_file = Path("/opt/ciris/metadata/gui_versions.json")
        if gui_file.exists():
            async with aiofiles.open(gui_file, "r") as f:
                content = await f.read()
                gui_versions = json.loads(content)
                result["gui"] = {
                    "current": gui_versions.get("current", "unknown"),
                    "n-1": gui_versions.get("n-1", "not available"),
                    "n-2": gui_versions.get("n-2", "not available"),
                }

        # Get nginx versions
        nginx_file = Path("/opt/ciris/metadata/nginx_versions.json")
        if nginx_file.exists():
            async with aiofiles.open(nginx_file, "r") as f:
                content = await f.read()
                nginx_versions = json.loads(content)
                result["nginx"] = {
                    "current": nginx_versions.get("current", "unknown"),
                    "n-1": nginx_versions.get("n-1", "not available"),
                    "n-2": nginx_versions.get("n-2", "not available"),
                }

        return result

    async def get_deployment_history(self, limit: int = 10) -> List[Dict[str, Any]]:
        """Get deployment history."""
        deployments = sorted(
            self.deployments.values(), key=lambda d: d.started_at or "", reverse=True
        )[:limit]

        return [
            {
                "deployment_id": d.deployment_id,
                "started_at": d.started_at,
                "completed_at": d.completed_at,
                "status": d.status,
                "message": d.message,
                "agents_total": d.agents_total,
                "agents_updated": d.agents_updated,
                "agents_failed": d.agents_failed,
            }
            for d in deployments
        ]

    async def evaluate_and_stage(
        self,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> str:
        """
        Evaluate deployment and either stage for review or execute immediately.

        GUI-only deployments are ALWAYS executed immediately regardless of strategy.
        Agent deployments are staged for human review.

        Args:
            notification: Update notification
            agents: List of agents

        Returns:
            Deployment ID
        """
        # Check if this is a GUI-only deployment (regardless of strategy)
        if notification.gui_image and not notification.agent_image:
            # The check pulls on the GUI server and the swap waits for health:
            # minutes, longer than the proxy allows a request. Return at once
            # and do both in the background.
            logger.info(f"GUI-only deployment - executing immediately: {notification.message}")
            await self._run_deferred_recovery()
            async with self._deployment_lock:
                if self.current_deployment:
                    raise ValueError(f"Deployment {self.current_deployment} already in progress")
                status = self._new_gui_only_deployment(notification)
            return cast(str, status.deployment_id)

        # All other deployments (agent updates) are staged for human review
        logger.info(f"Staging deployment for human review: {notification.message}")
        return await self.stage_deployment(notification, agents)

    async def _requires_wisdom_based_deferral(
        self,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> bool:
        """
        Determine if update requires human review (Wisdom-Based Deferral).

        Criteria for staging:
        - Major version updates
        - Updates affecting many agents (>5)
        - Updates with "breaking" or "major" in message
        - Manual strategy requested

        Args:
            notification: Update notification
            agents: List of agents

        Returns:
            True if staging required
        """
        # Manual strategy always requires approval
        if notification.strategy == "manual":
            return True

        # Check for major version bump
        if notification.agent_image:
            # Extract version from image tag
            parts = notification.agent_image.split(":")
            if len(parts) > 1:
                version = parts[-1]
                if version.startswith("v2") or version.startswith("2"):
                    logger.info("Major version update detected - requiring review")
                    return True

        # Check message for high-risk keywords
        if notification.message:
            risk_keywords = ["breaking", "major", "critical", "emergency"]
            message_lower = notification.message.lower()
            if any(keyword in message_lower for keyword in risk_keywords):
                logger.info("High-risk keywords in message - requiring review")
                return True

        # Check number of affected agents
        if len(agents) > 5:
            logger.info(f"Large fleet update ({len(agents)} agents) - requiring review")
            return True

        return False

    async def _propose_rollback(
        self,
        deployment_id: str,
        reason: str,
        affected_agents: List[AgentInfo],
        include_gui: bool = False,
        include_nginx: bool = False,
    ) -> None:
        """
        Propose rollback to human operator.

        Args:
            deployment_id: Deployment identifier
            reason: Why rollback is being proposed
            affected_agents: Agents that would be rolled back
            include_gui: Whether GUI container should be rolled back
            include_nginx: Whether nginx container should be rolled back
        """
        if deployment_id not in self.deployments:
            return

        deployment = self.deployments[deployment_id]

        # Prepare rollback targets
        rollback_targets: Dict[str, Any] = {}

        if affected_agents:
            rollback_targets["agent"] = [a.agent_id for a in affected_agents]
            rollback_targets["agent_versions"] = await self._get_previous_versions(affected_agents)

        if include_gui:
            rollback_targets["gui"] = "n-1"  # Default to previous version
            # Check if GUI version history exists
            gui_versions_file = Path("/opt/ciris/metadata/gui_versions.json")
            if gui_versions_file.exists():
                async with aiofiles.open(gui_versions_file, "r") as f:
                    content = await f.read()
                    gui_versions = json.loads(content)
                    rollback_targets["gui_version"] = gui_versions.get("n-1", "unknown")

        if include_nginx:
            rollback_targets["nginx"] = "n-1"  # Default to previous version
            # Check if nginx version history exists
            nginx_versions_file = Path("/opt/ciris/metadata/nginx_versions.json")
            if nginx_versions_file.exists():
                async with aiofiles.open(nginx_versions_file, "r") as f:
                    content = await f.read()
                    nginx_versions = json.loads(content)
                    rollback_targets["nginx_version"] = nginx_versions.get("n-1", "unknown")

        # Create rollback proposal
        rollback_proposal = {
            "deployment_id": deployment_id,
            "proposed_at": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "rollback_targets": rollback_targets,
        }

        # Store proposal for UI to display
        if not hasattr(self, "rollback_proposals"):
            self.rollback_proposals = {}
        self.rollback_proposals[deployment_id] = rollback_proposal

        # Mark deployment as requiring attention
        deployment.status = "rollback_proposed"

        # Audit the proposal
        from ciris_manager.audit import audit_deployment_action

        audit_deployment_action(
            "rollback_proposed",
            deployment_id,
            {"reason": reason, "affected_agents": len(affected_agents)},
        )

        logger.warning(
            f"Rollback proposed for deployment {sanitize_for_log(deployment_id)}: {sanitize_for_log(reason)}. "
            f"Awaiting operator decision."
        )

    async def _get_previous_versions(self, agents: List[AgentInfo]) -> Dict[str, str]:
        """
        Get previous image versions for agents.

        Args:
            agents: List of agents

        Returns:
            Dictionary mapping agent_id to previous image version
        """
        previous_versions = {}

        for agent in agents:
            # Get from agent metadata if available
            if self.manager and hasattr(self.manager, "agent_registry"):
                agent_info = self.manager.agent_registry.get_agent(agent.agent_id)
                if agent_info and hasattr(agent_info, "metadata"):
                    # Look for n-1 version in metadata
                    previous_images = agent_info.metadata.get("previous_images", {})
                    if previous_images:
                        # Get the most recent previous version
                        previous_versions[agent.agent_id] = previous_images.get(
                            "n-1", previous_images.get("agent", "unknown")
                        )
                    else:
                        previous_versions[agent.agent_id] = "unknown"

        return previous_versions

    async def _rollback_agents(
        self,
        deployment: DeploymentStatus,
        target_version: str = "n-1",
        target_versions: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Rollback agents to specified versions.

        This works by updating docker-compose.yml with previous image tags
        and restarting containers. Since agents cannot consent when failed,
        this requires human operator approval.

        Args:
            deployment: Deployment to rollback
            target_version: Default version to rollback to ("n-1", "n-2", or specific)
            target_versions: Granular version control per component
        """
        logger.info(f"Starting rollback for deployment {deployment.deployment_id}")

        try:
            # Get rollback targets from deployment
            rollback_targets = {}
            if deployment.notification and deployment.notification.metadata:
                rollback_targets = deployment.notification.metadata.get("rollback_targets", {})
                # Legacy support for affected_agents
                affected_agents = deployment.notification.metadata.get("affected_agents", [])
                if affected_agents and not rollback_targets:
                    rollback_targets["agent"] = affected_agents

            # Rollback GUI/nginx if needed
            gui_target = target_version  # Default
            nginx_target = target_version  # Default

            if target_versions:
                gui_target = target_versions.get("gui", target_version)
                nginx_target = target_versions.get("nginx", target_version)
            elif rollback_targets:
                gui_target = rollback_targets.get("gui", target_version)
                nginx_target = rollback_targets.get("nginx", target_version)

            # Rollback GUI if applicable
            if gui_target:
                await self._rollback_gui_container(gui_target)

            # Rollback nginx if applicable
            if nginx_target:
                await self._rollback_nginx_container(nginx_target)

            # Rollback agents
            if self.manager and hasattr(self.manager, "agent_registry"):
                agent_list = rollback_targets.get("agent", [])
                for agent_id in agent_list:
                    agent_info = self.manager.agent_registry.get_agent(agent_id)
                    if not agent_info:
                        continue

                    # Get target version from metadata
                    if hasattr(agent_info, "metadata"):
                        previous_images = agent_info.metadata.get("previous_images", {})

                        # Check for agent-specific target version
                        agent_target = target_version
                        if target_versions and "agent" in target_versions:
                            agent_target = target_versions["agent"].get(agent_id, target_version)

                        # Get the appropriate image based on target
                        if agent_target in ["n-1", "n-2"]:
                            rollback_image = previous_images.get(agent_target)
                            if not rollback_image:
                                logger.warning(
                                    f"No {agent_target} version available for agent {agent_id}, skipping rollback"
                                )
                                continue
                        else:
                            # Specific version provided
                            rollback_image = agent_target

                        if rollback_image and rollback_image != "not available":
                            logger.info(
                                f"Rolling back {agent_id} to {rollback_image} (target: {agent_target})"
                            )

                            # Update the agent's image in docker-compose
                            # This would involve updating the compose file
                            # For now, we'll restart with the previous image tag
                            container_name = agent_info.container_name

                            # Stop container to force re-pull of n-1 image
                            await asyncio.create_subprocess_exec(
                                "docker",
                                "stop",
                                container_name,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )

                            # Update container with n-1 image
                            await asyncio.create_subprocess_exec(
                                "docker",
                                "run",
                                "-d",
                                "--name",
                                container_name,
                                "--restart",
                                "unless-stopped",
                                rollback_image,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )

                            # Update metadata to reflect rollback
                            agent_info.metadata["current_images"]["agent"] = rollback_image
                            self.manager.agent_registry.update_agent(agent_info)

            deployment.status = "rolled_back"
            deployment.completed_at = datetime.now(timezone.utc).isoformat()
            logger.info(f"Rollback completed for deployment {deployment.deployment_id}")

        except Exception as e:
            logger.error(f"Rollback failed: {e}")
            deployment.status = "rollback_failed"
            deployment.completed_at = datetime.now(timezone.utc).isoformat()

    async def _pull_images(self, notification: UpdateNotification) -> Dict[str, Any]:
        """
        Pull Docker images specified in the notification with retry logic.

        Implements retry logic for authentication failures (401 errors):
        - 10 second sleep between retries
        - Maximum 2 retries for auth failures
        - Exponential backoff for other transient errors

        Args:
            notification: Update notification with image details

        Returns:
            Dictionary with success status and any error messages
        """
        results: Dict[str, Any] = {"success": True, "agent_image": None, "gui_image": None}

        try:
            # Pull agent image if specified
            if notification.agent_image:
                agent_result = await self._pull_single_image_with_retry(
                    notification.agent_image, "agent"
                )
                if not agent_result["success"]:
                    results["success"] = False
                    results["error"] = agent_result["error"]
                    return results
                results["agent_image"] = notification.agent_image  # type: ignore[assignment]

            # The GUI image is not pulled here: the manager host does not run
            # the GUI. _update_gui_container pulls it on the GUI server.
            if notification.gui_image:
                results["gui_image"] = notification.gui_image  # type: ignore[assignment]

        except Exception as e:
            logger.error(f"Exception during image pull: {e}")
            results["success"] = False
            results["error"] = str(e)

        return results

    async def _pull_single_image_with_retry(self, image: str, image_type: str) -> Dict[str, Any]:
        """
        Pull a single Docker image with retry logic for authentication failures.

        Args:
            image: Docker image name
            image_type: Type of image (for logging) - "agent" or "GUI"

        Returns:
            Dictionary with success status and error message if any
        """
        import asyncio

        # Normalize image name to lowercase for Docker
        normalized_image = image.lower()
        max_retries = 2
        retry_delay = 10  # 10 seconds as specified in requirements

        for attempt in range(max_retries + 1):
            if attempt > 0:
                logger.info(
                    f"Retrying {image_type} image pull (attempt {attempt + 1}/{max_retries + 1}): {normalized_image}"
                )

            logger.info(f"Pulling {image_type} image: {normalized_image}")

            try:
                process = await asyncio.create_subprocess_exec(
                    "docker",
                    "pull",
                    normalized_image,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await process.communicate()

                if process.returncode == 0:
                    logger.info(f"Successfully pulled {image_type} image: {image}")
                    return {"success": True}

                # Parse error message
                error_msg = stderr.decode() if stderr else f"Failed to pull {image_type} image"

                # Check if this is an authentication error (401)
                is_auth_error = (
                    "401" in error_msg
                    or "unauthorized" in error_msg.lower()
                    or "authentication" in error_msg.lower()
                )

                if is_auth_error and attempt < max_retries:
                    logger.warning(
                        f"Authentication error pulling {image_type} image (attempt {attempt + 1}): {error_msg}"
                    )
                    logger.info(f"Waiting {retry_delay} seconds before retry...")
                    await asyncio.sleep(retry_delay)
                    continue
                else:
                    # Final attempt or non-auth error
                    if is_auth_error:
                        logger.error(
                            f"Authentication failed after {max_retries + 1} attempts for {image_type} image: {error_msg}"
                        )
                    else:
                        logger.error(f"Failed to pull {image_type} image: {error_msg}")

                    return {
                        "success": False,
                        "error": f"{image_type} image pull failed: {error_msg}",
                    }

            except Exception as e:
                if attempt < max_retries:
                    logger.warning(
                        f"Exception pulling {image_type} image (attempt {attempt + 1}): {e}"
                    )
                    await asyncio.sleep(retry_delay)
                    continue
                else:
                    logger.error(f"Exception pulling {image_type} image after retries: {e}")
                    return {"success": False, "error": f"{image_type} image pull failed: {str(e)}"}

        # This should never be reached, but mypy requires it
        return {"success": False, "error": f"Unexpected error in {image_type} image pull"}

    async def _get_local_image_digest(self, image_tag: str) -> Optional[str]:
        """
        Get the digest of a locally pulled Docker image.

        Args:
            image_tag: Docker image tag (e.g., ghcr.io/cirisai/ciris-agent:latest)

        Returns:
            Image digest or None if not found
        """
        import json

        try:
            # Use docker inspect to get image details
            result = await asyncio.create_subprocess_exec(
                "docker",
                "inspect",
                image_tag,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await result.communicate()

            if result.returncode != 0:
                logger.warning(f"Failed to inspect image {image_tag}: {stderr.decode()}")
                return None

            # Parse JSON output
            image_data = json.loads(stdout.decode())
            if image_data and len(image_data) > 0:
                # Get the RepoDigests field which contains the image digest
                repo_digests = image_data[0].get("RepoDigests", [])
                if repo_digests:
                    # Extract digest from format like "ghcr.io/cirisai/ciris-agent@sha256:abc123..."
                    for digest in repo_digests:
                        if "@sha256:" in digest:
                            return str(digest.split("@")[-1])  # Return just the sha256:... part

                # Fallback to Id if no RepoDigests
                image_id = image_data[0].get("Id", "")
                if image_id:
                    return str(image_id)

            return None

        except Exception as e:
            logger.error(f"Error getting local image digest for {image_tag}: {e}")
            return None

    async def _get_container_image_digest(self, container_name: str) -> Optional[str]:
        """
        Get the digest of the image used by a running container.

        Args:
            container_name: Name of the container

        Returns:
            Image digest or None if not found
        """
        import json

        try:
            # Get container details
            result = await asyncio.create_subprocess_exec(
                "docker",
                "inspect",
                container_name,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await result.communicate()

            if result.returncode != 0:
                logger.warning(f"Failed to inspect container {container_name}: {stderr.decode()}")
                return None

            # Parse JSON output
            container_data = json.loads(stdout.decode())
            if container_data and len(container_data) > 0:
                # Get the image ID the container is using
                image_id = container_data[0].get("Image", "")
                if image_id:
                    # If it's already a digest, return it
                    if image_id.startswith("sha256:"):
                        return str(image_id)

                    # Otherwise get the full image details
                    image_name = container_data[0].get("Config", {}).get("Image", "")
                    if image_name:
                        # Get digest of the image the container is using
                        digest = await self._get_local_image_digest(image_name)
                        return digest if digest else None

            return None

        except Exception as e:
            logger.error(f"Error getting container image digest for {container_name}: {e}")
            return None

    def _get_agent_canary_group(self, agent_id: str) -> str:
        """
        Get the canary group for an agent.

        Args:
            agent_id: ID of the agent
        Returns:
            Canary group name: 'explorer', 'early_adopter', or 'general'
        """
        if not self.manager or not self.manager.agent_registry:
            return "general"

        # Get from agent registry metadata
        try:
            agent_metadata = self.manager.agent_registry.get_agent_metadata(agent_id)
            if agent_metadata:
                canary_group = agent_metadata.get("metadata", {}).get("canary_group", "general")
                return str(canary_group) if canary_group else "general"
        except Exception:
            pass

        return "general"  # Default to general if not specified

    async def get_shutdown_reasons_preview(self, deployment_id: str) -> Dict[str, Any]:
        """
        Get a preview of shutdown reasons that will be sent to each agent.

        Args:
            deployment_id: Deployment ID

        Returns:
            Dict with shutdown reasons for each agent group
        """
        if deployment_id not in self.pending_deployments:
            return {"error": "Deployment not found"}

        deployment = self.pending_deployments[deployment_id]
        notification = deployment.notification

        if not notification:
            return {"error": "No notification in deployment"}

        # Build base reason
        if notification.version and not notification.version.startswith(("v", "1", "2", "3")):
            base_reason = f"Runtime: CD update to commit {notification.version[:7]}"
        elif notification.version:
            base_reason = f"Runtime: CD update to version {notification.version}"
        else:
            base_reason = "Runtime: CD update requested"

        reasons = {
            "explorers": f"{base_reason} (deployment {deployment_id[:8]})",
            "early_adopters": f"{base_reason} (deployment {deployment_id[:8]})",
            "general": f"{base_reason} (deployment {deployment_id[:8]})",
        }

        # Early adopters will see explorer results (if explorers exist)
        if self.manager and hasattr(self.manager, "agent_registry"):
            groups = self.manager.agent_registry.get_agents_by_canary_group()

            if groups.get("explorer"):
                # Simulate successful explorer
                reasons["early_adopters"] = (
                    f"{base_reason} | Prior groups: Explorers: 1/1 succeeded "
                    f"(avg 2.5min to WORK) (deployment {deployment_id[:8]})"
                )

                # General will see both
                reasons["general"] = (
                    f"{base_reason} | Prior groups: Explorers: 1/1 succeeded (avg 2.5min to WORK) | "
                    f"Early adopters: 1/1 succeeded (avg 2.0min to WORK) (deployment {deployment_id[:8]})"
                )
            elif groups.get("early_adopter"):
                # No explorers, so early adopters get no peer info
                # General only sees early adopters
                reasons["general"] = (
                    f"{base_reason} | Prior groups: Early adopters: 1/1 succeeded "
                    f"(avg 2.0min to WORK) (deployment {deployment_id[:8]})"
                )

        return {
            "deployment_id": deployment_id,
            "version": notification.version,
            "shutdown_reasons": reasons,
            "note": "These are example reasons. Actual times and success counts will vary based on deployment results.",
        }

    async def get_deployment_preview(self, deployment_id: str) -> Dict[str, Any]:
        """
        Get a preview of what a deployment will do without launching it.
        Shows which agents need updates and which are already current.

        Args:
            deployment_id: ID of the pending deployment
        Returns:
            Preview data with per-agent update status
        """
        if deployment_id not in self.pending_deployments:
            return {"error": "Deployment not found"}

        deployment = self.pending_deployments[deployment_id]
        if not deployment.notification:
            return {"error": "No update notification for deployment"}

        # Get all agents
        from ciris_manager.docker_discovery import DockerAgentDiscovery

        if not self.manager or not self.manager.agent_registry:
            return {"error": "Manager not available"}

        discovery = DockerAgentDiscovery(self.manager.agent_registry)
        all_agents = discovery.discover_agents()

        # Check which agents need updates
        agents_needing_update, nginx_needs_update = await self._check_agents_need_update(
            deployment.notification, all_agents
        )

        # Build preview data
        preview: Dict[str, Any] = {
            "deployment_id": deployment_id,
            "version": deployment.notification.version or "unknown",
            "total_agents": len(all_agents),
            "agents_to_update": len(agents_needing_update),
            "nginx_needs_update": nginx_needs_update,
            "agent_details": [],
        }

        # Get current and target digests for each agent
        target_agent_digest = None
        if deployment.notification.agent_image:
            target_agent_digest = await self._get_local_image_digest(
                deployment.notification.agent_image
            )

        # Add details for each agent
        for agent in all_agents:
            current_digest = await self._get_container_image_digest(f"ciris-{agent.agent_id}")

            needs_update = agent in agents_needing_update
            agent_detail = {
                "agent_id": agent.agent_id,
                "agent_name": agent.agent_name,
                "needs_update": needs_update,
                "current_digest": current_digest[:12] if current_digest else "unknown",
                "target_digest": target_agent_digest[:12]
                if target_agent_digest and needs_update
                else None,
                "status": "Up to date" if not needs_update else "Needs update",
                "canary_group": self._get_agent_canary_group(agent.agent_id),
            }

            # Try to get current version from agent
            try:
                async with httpx.AsyncClient(timeout=2.0) as client:
                    from ciris_manager.agent_auth import get_agent_auth

                    auth = get_agent_auth()
                    headers = auth.get_auth_headers(
                        agent.agent_id,
                        occurrence_id=agent.occurrence_id,
                        server_id=agent.server_id,
                    )

                    agent_url = self._get_agent_url(agent)
                    health_url = f"{agent_url}/v1/system/health"
                    response = await client.get(health_url, headers=headers)

                    if response.status_code == 200:
                        health_data = response.json()
                        if isinstance(health_data, dict) and health_data.get("data"):
                            health_data = health_data["data"]
                        agent_detail["current_version"] = health_data.get("version", "unknown")
            except Exception:
                agent_detail["current_version"] = "unknown"

            preview["agent_details"].append(agent_detail)

        # Sort agents by update status and canary group (in deployment order)
        canary_order = {"explorer": 0, "early_adopter": 1, "general": 2}
        preview["agent_details"].sort(
            key=lambda x: (
                not x["needs_update"],
                canary_order.get(x.get("canary_group", "general"), 2),
                x["agent_id"],
            )
        )

        return preview

    async def _check_agents_need_update(
        self,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> tuple[List[AgentInfo], bool]:
        """
        Check which agents actually need updating based on versions.

        Args:
            notification: Update notification with new images
            agents: List of all agents

        Returns:
            Tuple of (List of agents that need updating, bool for nginx needs update)
        """
        # For GUI/nginx, still use digests since they don't have versions
        new_gui_digest = None
        nginx_needs_update = False

        if notification.gui_image:
            # Normalize image name to lowercase for Docker compatibility
            gui_image = notification.gui_image.lower()
            new_gui_digest, current_gui_digest = await self._get_gui_image_ids(gui_image)
            logger.info(
                f"GUI image on {GUI_SERVER_ID}: target={new_gui_digest} running={current_gui_digest}"
            )

            if new_gui_digest and new_gui_digest == current_gui_digest:
                logger.info("GUI image unchanged")
            else:
                # Either it differs, or we could not tell. Not knowing is not
                # "unchanged": attempt the update, which fails loudly if the GUI
                # host is unreachable, instead of reporting a silent success.
                nginx_needs_update = True
                if new_gui_digest and current_gui_digest:
                    logger.info(f"GUI needs update: {current_gui_digest} -> {new_gui_digest}")
                else:
                    logger.warning(
                        "Could not confirm the running GUI image matches the target; "
                        "will attempt the GUI update"
                    )

        # Check each agent to see if it needs updating based on version
        agents_needing_update: List[AgentInfo] = []

        # Only check agents if an agent_image was provided
        if not notification.agent_image:
            logger.info("No agent_image in notification, skipping agent checks")
            return agents_needing_update, nginx_needs_update

        target_version = notification.version

        if not target_version:
            logger.warning(
                "No target version specified in notification, falling back to digest comparison"
            )
            # Fall back to digest comparison if no version specified
            new_agent_digest = None
            if notification.agent_image:
                new_agent_digest = await self._get_local_image_digest(notification.agent_image)
                logger.info(f"New agent image digest: {new_agent_digest}")

        for agent in agents:
            needs_update = False

            if target_version:
                # Version-based comparison
                try:
                    # Get current version from agent's health endpoint
                    auth = get_agent_auth()
                    try:
                        headers = auth.get_auth_headers(
                            agent.agent_id,
                            occurrence_id=agent.occurrence_id,
                            server_id=agent.server_id,
                        )
                    except Exception:
                        # If auth fails, use empty headers for testing
                        headers = {}

                    async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                        agent_url = self._get_agent_url(agent)
                        health_url = f"{agent_url}/v1/system/health"
                        response = await client.get(health_url, headers=headers)

                        if response.status_code == 200:
                            health_data = response.json()
                            current_version = health_data.get("data", {}).get("version", "unknown")

                            # Compare versions
                            if current_version != target_version:
                                logger.info(
                                    f"Agent {agent.agent_name} needs update: "
                                    f"version {current_version} -> {target_version}"
                                )
                                needs_update = True
                            else:
                                logger.info(
                                    f"Agent {agent.agent_name} is up to date at version {current_version}"
                                )
                        else:
                            logger.warning(
                                f"Could not get version for agent {agent.agent_name}, "
                                f"assuming update needed"
                            )
                            needs_update = True

                except Exception as e:
                    logger.warning(
                        f"Error checking version for agent {agent.agent_name}: {e}, "
                        f"assuming update needed"
                    )
                    needs_update = True
            else:
                # Digest-based comparison (fallback)
                current_agent_digest = None
                if agent.container_name:
                    current_agent_digest = await self._get_container_image_digest(
                        agent.container_name
                    )
                    logger.info(f"Agent {agent.agent_name} current digest: {current_agent_digest}")

                # Check if agent image changed
                agent_changed = bool(new_agent_digest and new_agent_digest != current_agent_digest)
                needs_update = agent_changed

                if needs_update:
                    logger.info(
                        f"Agent {agent.agent_name} needs update: "
                        f"digest changed from {current_agent_digest} to {new_agent_digest}"
                    )

            if needs_update:
                agents_needing_update.append(agent)

        return agents_needing_update, nginx_needs_update

    async def get_deployment_status(self, deployment_id: str) -> Optional[DeploymentStatus]:
        """Get status of a deployment."""
        return self.deployments.get(deployment_id)

    async def get_current_deployment(self) -> Optional[DeploymentStatus]:
        """Get current active deployment."""
        if self.current_deployment:
            return self.deployments.get(self.current_deployment)
        return None

    def has_active_deployment(self) -> bool:
        """Check if there is an active deployment running."""
        if not self.current_deployment:
            return False

        deployment = self.deployments.get(self.current_deployment)
        if not deployment:
            return False

        return cast(bool, deployment.status == "in_progress")

    async def _run_deployment(
        self,
        deployment_id: str,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> None:
        """
        Run the deployment process.

        Args:
            deployment_id: Deployment identifier
            notification: Update notification
            agents: List of agents to update
        """
        from ciris_manager.audit import audit_deployment_action

        logger.info(
            f"Starting deployment {deployment_id} with strategy '{notification.strategy}' "
            f"for {len(agents)} agents. Version: {notification.version}"
        )
        audit_deployment_action(
            deployment_id=deployment_id,
            action="deployment_started",
            details={
                "strategy": notification.strategy,
                "agent_count": len(agents),
                "version": notification.version,
                "message": notification.message,
            },
        )

        try:
            status = self.deployments[deployment_id]

            if notification.strategy == "canary":
                await self._run_canary_deployment(deployment_id, notification, agents)
            elif notification.strategy == "immediate":
                await self._run_immediate_deployment(deployment_id, notification, agents)
            else:
                status.message = f"Unknown deployment strategy: {notification.strategy}"
                status.status = "failed"
                self._save_state()

        except Exception as e:
            logger.error(f"Deployment {deployment_id} failed: {e}", exc_info=True)
            audit_deployment_action(
                deployment_id=deployment_id,
                action="deployment_failed",
                success=False,
                details={"error": str(e), "error_type": type(e).__name__},
            )
            deployment_status = self.deployments.get(deployment_id)
            if deployment_status:
                deployment_status.status = "failed"
                deployment_status.message = str(e)
                self._save_state()
        finally:
            async with self._deployment_lock:
                if self.current_deployment == deployment_id:
                    self.current_deployment = None
                    # Persist the release. The status was usually saved as
                    # completed already, so the save below would not run and a
                    # restart would reload this deployment as still current.
                    self._save_state()

            # Mark deployment as completed only if it's still in progress
            # (Don't override failed status set in exception handler)
            deployment_status = self.deployments.get(deployment_id)
            if deployment_status and deployment_status.status == "in_progress":
                deployment_status.status = "completed"
                deployment_status.completed_at = datetime.now(timezone.utc).isoformat()
                self._save_state()

                # Version promotion now handled by DeploymentOrchestrator's internal state
                # No external version tracker needed - all data is in deployment status
                if deployment_status.status == "completed":
                    logger.info(
                        f"Deployment {deployment_id} completed successfully - version info tracked in deployment status"
                    )
                else:
                    logger.warning(
                        f"Skipping version promotion for failed deployment {deployment_id}: {deployment_status.status}"
                    )

                # Log deployment completion with summary
                logger.info(
                    f"Deployment {deployment_id} completed. "
                    f"Updated: {deployment_status.agents_updated}, "
                    f"Deferred: {deployment_status.agents_deferred}, "
                    f"Failed: {deployment_status.agents_failed}"
                )
                audit_deployment_action(
                    deployment_id=deployment_id,
                    action="deployment_completed",
                    success=True,
                    details={
                        "agents_updated": deployment_status.agents_updated,
                        "agents_deferred": deployment_status.agents_deferred,
                        "agents_failed": deployment_status.agents_failed,
                        "duration_seconds": (
                            datetime.now(timezone.utc)
                            - datetime.fromisoformat(
                                deployment_status.started_at.replace("Z", "+00:00")
                                if deployment_status.started_at
                                else datetime.now(timezone.utc).isoformat()
                            )
                        ).total_seconds()
                        if deployment_status.started_at
                        else 0,
                    },
                )

    async def _check_canary_group_health(
        self,
        deployment_id: str,
        agents: List[AgentInfo],
        phase_name: str,
        wait_for_work_minutes: int = 5,
        stability_minutes: int = 1,
    ) -> tuple[bool, Dict[str, Any]]:
        """
        Check if at least one agent in the canary group has reached WORK state
        and has no incidents for the stability period.

        Args:
            deployment_id: Deployment identifier
            agents: List of agents in the canary group
            phase_name: Name of the current phase (for logging)
            wait_for_work_minutes: Max time to wait for WORK state
            stability_minutes: Time agent must be stable in WORK state

        Returns:
            Tuple of (success, results_dict) where results_dict contains timing info
        """
        logger.info(
            f"Deployment {deployment_id}: Waiting for {phase_name} agents to reach WORK state"
        )

        start_time = datetime.now(timezone.utc)
        wait_until = start_time.timestamp() + (wait_for_work_minutes * 60)

        # Track which agents have reached WORK and when
        agents_in_work: Dict[str, datetime] = {}

        while datetime.now(timezone.utc).timestamp() < wait_until:
            # Check each agent's state
            for agent in agents:
                if not agent.is_running:
                    continue

                try:
                    # Get agent health status
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        # Get auth headers for this agent
                        from ciris_manager.agent_auth import get_agent_auth

                        auth = get_agent_auth()
                        headers = auth.get_auth_headers(
                            agent.agent_id,
                            occurrence_id=agent.occurrence_id,
                            server_id=agent.server_id,
                        )

                        # Check health endpoint (using system/health which is the correct endpoint)
                        agent_url = self._get_agent_url(agent)
                        health_url = f"{agent_url}/v1/system/health"
                        response = await client.get(health_url, headers=headers)

                        if response.status_code == 200:
                            health_data = response.json()
                            if isinstance(health_data, dict) and health_data.get("data"):
                                health_data = health_data["data"]

                            cognitive_state = (health_data.get("cognitive_state") or "").lower()
                            version = health_data.get("version") or "unknown"

                            # Check if agent is in WORK state
                            if cognitive_state == "work":
                                if agent.agent_id not in agents_in_work:
                                    agents_in_work[agent.agent_id] = datetime.now(timezone.utc)
                                    logger.info(
                                        f"Agent {agent.agent_id} reached WORK state with version {version}"
                                    )

                                # Check if agent has been stable for required period
                                work_duration = (
                                    datetime.now(timezone.utc) - agents_in_work[agent.agent_id]
                                ).total_seconds() / 60

                                if work_duration >= stability_minutes:
                                    # Agent has been in WORK state for required duration
                                    # Try to check telemetry for incidents, but don't block on it
                                    recent_critical = False
                                    telemetry_checked = False

                                    try:
                                        agent_url = self._get_agent_url(agent)
                                        telemetry_url = f"{agent_url}/v1/telemetry/overview"
                                        telemetry_response = await client.get(
                                            telemetry_url, headers=headers, timeout=5.0
                                        )

                                        if telemetry_response.status_code == 200:
                                            telemetry_data = telemetry_response.json()
                                            if isinstance(
                                                telemetry_data, dict
                                            ) and telemetry_data.get("data"):
                                                telemetry_data = telemetry_data["data"]

                                            incidents = telemetry_data.get("recent_incidents", [])

                                            # Handle case where incidents might be an int (count) instead of list
                                            if isinstance(incidents, int):
                                                incidents = []  # No incidents if it's just a count
                                            elif not isinstance(incidents, list):
                                                logger.warning(
                                                    f"Unexpected incidents type for {agent.agent_id}: {type(incidents)}"
                                                )
                                                incidents = []

                                            # Check for critical incidents in the last stability_minutes
                                            cutoff_time = datetime.now(timezone.utc).timestamp() - (
                                                stability_minutes * 60
                                            )

                                            for incident in incidents:
                                                if incident.get("severity") in ["critical", "high"]:
                                                    incident_time = incident.get("timestamp", 0)
                                                    if isinstance(incident_time, str):
                                                        # Parse ISO timestamp
                                                        from dateutil import parser

                                                        incident_time = parser.parse(
                                                            incident_time
                                                        ).timestamp()
                                                    if incident_time > cutoff_time:
                                                        recent_critical = True
                                                        break

                                            telemetry_checked = True
                                        else:
                                            logger.warning(
                                                f"Telemetry endpoint returned {telemetry_response.status_code} "
                                                f"for agent {agent.agent_id}, proceeding without incident check"
                                            )
                                    except Exception as e:
                                        # Telemetry check failed, but agent is in WORK state
                                        logger.warning(
                                            f"Could not check telemetry for agent {agent.agent_id}: {e}. "
                                            f"Proceeding based on WORK state alone."
                                        )

                                    # If there were critical incidents, skip this agent
                                    if recent_critical:
                                        logger.warning(
                                            f"Agent {agent.agent_id} has recent critical incidents, "
                                            f"continuing to monitor"
                                        )
                                        continue

                                    # Agent is stable in WORK state (with or without telemetry confirmation)
                                    if telemetry_checked:
                                        logger.info(
                                            f"Agent {agent.agent_id} is stable in WORK state "
                                            f"for {work_duration:.1f} minutes with no critical incidents"
                                        )
                                    else:
                                        logger.info(
                                            f"Agent {agent.agent_id} is stable in WORK state "
                                            f"for {work_duration:.1f} minutes (telemetry unavailable)"
                                        )

                                    # Add event for agent reaching stable WORK
                                    self._add_event(
                                        deployment_id,
                                        "agent_stable",
                                        f"{agent.agent_name} reached stable WORK state",
                                        {
                                            "agent_id": agent.agent_id,
                                            "phase": phase_name,
                                            "time_to_work": round(work_duration, 1),
                                            "version": version,
                                            "telemetry_checked": telemetry_checked,
                                        },
                                    )

                                    # Calculate time to reach WORK
                                    time_to_work = (
                                        agents_in_work[agent.agent_id] - start_time
                                    ).total_seconds() / 60

                                    results = {
                                        "successful_agent": agent.agent_id,
                                        "time_to_work_minutes": round(time_to_work, 1),
                                        "stability_duration_minutes": round(work_duration, 1),
                                        "version": version,
                                        "telemetry_available": telemetry_checked,
                                    }
                                    return True, results
                            else:
                                # Agent not in WORK state, remove from tracking
                                if agent.agent_id in agents_in_work:
                                    del agents_in_work[agent.agent_id]
                                    logger.warning(
                                        f"Agent {agent.agent_id} left WORK state, now in {cognitive_state}"
                                    )

                except httpx.ConnectError as e:
                    # Connection errors are expected when container is starting
                    logger.debug(f"Agent {agent.agent_id} not ready yet: {e}")
                except Exception as e:
                    # Log other errors but don't fail the deployment
                    logger.warning(
                        f"Error checking agent {sanitize_agent_id(agent.agent_id)} health: {e}"
                    )

            # Check for agents that timed out during shutdown
            await self.check_timed_out_shutdowns()

            # Wait before next check
            await asyncio.sleep(10)

        # Timeout reached - propose rollback to operator
        logger.warning(
            f"Deployment {sanitize_for_log(deployment_id)}: No {sanitize_for_log(phase_name)} agents reached stable WORK state "
            f"within {wait_for_work_minutes} minutes"
        )

        # Stage a rollback proposal for human review
        await self._propose_rollback(
            deployment_id,
            reason=f"No {phase_name} agents reached WORK state within {wait_for_work_minutes} minutes",
            affected_agents=agents,
        )

        return False, {"failed": True, "reason": "timeout"}

    async def _run_canary_deployment(
        self,
        deployment_id: str,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> None:
        """
        Run canary deployment using pre-assigned groups (explorers → early adopters → general).

        Only agents that have been manually assigned to canary groups will receive
        update notifications. Unassigned agents are skipped.

        Args:
            deployment_id: Deployment identifier
            notification: Update notification
            agents: List of agents
        """
        status = self.deployments[deployment_id]

        # Track peer results from previous phases
        peer_results: Dict[str, Dict[str, Any]] = {
            "explorers": {"total": 0, "successful": 0, "failed": 0, "time_to_work": []},
            "early_adopters": {"total": 0, "successful": 0, "failed": 0, "time_to_work": []},
        }

        # Get agents organized by their pre-assigned canary groups
        explorers = []
        early_adopters = []
        general = []

        if self.manager and hasattr(self.manager, "agent_registry"):
            # Use pre-assigned groups from registry
            groups = self.manager.agent_registry.get_agents_by_canary_group()

            # Only include running agents from each group
            for agent in agents:
                if agent.is_running:
                    # Find which group this agent belongs to
                    for group_agent in groups.get("explorer", []):
                        if group_agent.agent_id == agent.agent_id:
                            explorers.append(agent)
                            break
                    for group_agent in groups.get("early_adopter", []):
                        if group_agent.agent_id == agent.agent_id:
                            early_adopters.append(agent)
                            break
                    for group_agent in groups.get("general", []):
                        if group_agent.agent_id == agent.agent_id:
                            general.append(agent)
                            break
        else:
            # Fallback if no registry available - skip unassigned agents
            logger.warning(
                "No agent registry available for canary groups, skipping canary deployment"
            )
            status.message = "Canary deployment requires agent registry with group assignments"
            status.status = "failed"
            self._save_state()
            return

        # Check if we have any agents in canary groups
        if not explorers and not early_adopters and not general:
            status.message = "No agents assigned to canary groups"
            logger.warning(
                "No agents assigned to canary groups, cannot proceed with canary deployment"
            )
            status.status = "failed"
            self._save_state()
            return

        # Record canary assignments for this deployment (for debugging and audit trail)
        status.canary_assignments = {
            "explorers": [a.agent_id for a in explorers],
            "early_adopters": [a.agent_id for a in early_adopters],
            "general": [a.agent_id for a in general],
        }
        self._save_state()

        logger.info(
            f"Deployment {deployment_id}: Canary groups - "
            f"{len(explorers)} explorers, {len(early_adopters)} early adopters, {len(general)} general"
        )

        # Phase 1: Explorers (if any)
        from ciris_manager.audit import audit_deployment_action

        if explorers:
            status.canary_phase = "explorers"
            status.message = f"Notifying {len(explorers)} explorer agents"
            self._save_state()
            logger.info(
                f"Deployment {deployment_id}: Starting explorer phase with {len(explorers)} pre-assigned explorer agents"
            )
            audit_deployment_action(
                deployment_id=deployment_id,
                action="canary_phase_started",
                details={"phase": "explorers", "agent_count": len(explorers)},
            )
            # First group - no peer results to share
            await self._update_agent_group(deployment_id, notification, explorers, None)

            # Wait for at least one explorer to reach WORK state and be stable
            success, results = await self._check_canary_group_health(
                deployment_id,
                explorers,
                "explorer",
                wait_for_work_minutes=DEFAULT_WAIT_FOR_WORK_MINUTES,
                stability_minutes=1,
            )

            if success:
                # Update peer results
                peer_results["explorers"]["total"] = len(explorers)
                peer_results["explorers"]["successful"] = 1
                peer_results["explorers"]["time_to_work"].append(
                    results.get("time_to_work_minutes", 0)
                )

            if not success:
                status.message = "Explorer phase failed - no agents reached stable WORK state"
                status.status = "failed"
                # Clear the deployment lock on failure
                self.current_deployment = None
                self._save_state()
                logger.error(
                    f"Deployment {deployment_id}: Explorer phase failed, aborting deployment"
                )
                audit_deployment_action(
                    deployment_id=deployment_id,
                    action="canary_phase_failed",
                    details={"phase": "explorers", "reason": "no_stable_work_state"},
                )
                return

            logger.info(
                f"Deployment {deployment_id}: Explorer phase successful, proceeding to early adopters"
            )
            self._add_event(
                deployment_id,
                "phase_complete",
                "Explorer phase completed successfully",
                {"phase": "explorers", "results": results if results else {}},
            )
        else:
            logger.info(f"Deployment {deployment_id}: No explorer agents assigned, skipping phase")

        # Phase 2: Early Adopters (if any)
        if early_adopters:
            status.canary_phase = "early_adopters"
            status.message = f"Notifying {len(early_adopters)} early adopter agents"
            self._save_state()
            logger.info(
                f"Deployment {deployment_id}: Starting early adopter phase with {len(early_adopters)} pre-assigned agents"
            )
            audit_deployment_action(
                deployment_id=deployment_id,
                action="canary_phase_started",
                details={"phase": "early_adopters", "agent_count": len(early_adopters)},
            )
            # Only pass peer results if explorers ran first
            peer_results_to_pass = peer_results if explorers else None
            await self._update_agent_group(
                deployment_id, notification, early_adopters, peer_results_to_pass
            )

            # Wait for at least one early adopter to reach WORK state and be stable
            success, results = await self._check_canary_group_health(
                deployment_id,
                early_adopters,
                "early adopter",
                wait_for_work_minutes=DEFAULT_WAIT_FOR_WORK_MINUTES,
                stability_minutes=1,
            )

            if success:
                # Update peer results
                peer_results["early_adopters"]["total"] = len(early_adopters)
                peer_results["early_adopters"]["successful"] = 1
                peer_results["early_adopters"]["time_to_work"].append(
                    results.get("time_to_work_minutes", 0)
                )

            if not success:
                status.message = "Early adopter phase failed - no agents reached stable WORK state"
                status.status = "failed"
                # Clear the deployment lock on failure
                self.current_deployment = None
                self._save_state()
                logger.error(
                    f"Deployment {deployment_id}: Early adopter phase failed, aborting deployment"
                )
                audit_deployment_action(
                    deployment_id=deployment_id,
                    action="canary_phase_failed",
                    details={"phase": "early_adopters", "reason": "no_stable_work_state"},
                )
                return

            logger.info(
                f"Deployment {deployment_id}: Early adopter phase successful, proceeding to general"
            )
            self._add_event(
                deployment_id,
                "phase_complete",
                "Early adopter phase completed successfully",
                {
                    "phase": "early_adopters",
                    "results": results if results else {},
                },
            )
        else:
            logger.info(
                f"Deployment {deployment_id}: No early adopter agents assigned, skipping phase"
            )

        # Phase 3: General Population (if any)
        if general:
            status.canary_phase = "general"
            status.message = f"Notifying {len(general)} general agents"
            self._save_state()
            logger.info(
                f"Deployment {deployment_id}: Starting general phase with {len(general)} pre-assigned agents"
            )
            audit_deployment_action(
                deployment_id=deployment_id,
                action="canary_phase_started",
                details={"phase": "general", "agent_count": len(general)},
            )
            await self._update_agent_group(deployment_id, notification, general, peer_results)

            # For general population, just log if they don't reach WORK state (don't fail deployment)
            success, results = await self._check_canary_group_health(
                deployment_id,
                general,
                "general",
                wait_for_work_minutes=DEFAULT_WAIT_FOR_WORK_MINUTES,
                stability_minutes=1,
            )
            if success:
                logger.info(
                    f"Deployment {deployment_id}: General phase agents reached stable WORK state"
                )
            else:
                logger.warning(
                    f"Deployment {sanitize_for_log(deployment_id)}: Some general phase agents did not reach stable WORK state"
                )
        else:
            logger.info(f"Deployment {deployment_id}: No general agents assigned, skipping phase")

    async def _run_immediate_deployment(
        self,
        deployment_id: str,
        notification: UpdateNotification,
        agents: List[AgentInfo],
    ) -> None:
        """
        Run immediate deployment (all agents at once).

        Args:
            deployment_id: Deployment identifier
            notification: Update notification
            agents: List of agents
        """
        status = self.deployments[deployment_id]
        running_agents = [a for a in agents if a.is_running]

        status.message = f"Updating {len(running_agents)} agents immediately"
        self._save_state()
        await self._update_agent_group(deployment_id, notification, running_agents)

        # Mark deployment based on results
        if status.agents_failed > 0:
            status.status = "failed"
            status.message = f"Deployment failed: {status.agents_failed} agents failed, {status.agents_updated} updated, {status.agents_deferred} deferred"
        else:
            status.status = "completed"
            status.message = f"Deployment completed: {status.agents_updated} updated, {status.agents_deferred} deferred"

        status.completed_at = datetime.now(timezone.utc).isoformat()
        self._save_state()

        # Version tracking handled by DeploymentOrchestrator internal state
        # All version information is stored in deployment status
        if status.status == "completed":
            logger.info(
                f"Immediate deployment {deployment_id} completed - version data available in deployment status"
            )
        else:
            logger.warning(f"Deployment failed - no version promotion needed: {status.message}")

        logger.info(f"Immediate deployment {deployment_id} completed, versions promoted")

    async def _update_agent_group(
        self,
        deployment_id: str,
        notification: UpdateNotification,
        agents: List[AgentInfo],
        peer_results: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Update a group of agents.

        Args:
            deployment_id: Deployment identifier
            notification: Update notification
            agents: Agents to update
        """
        if not self._deployment_is_active(deployment_id):
            logger.warning(
                f"Deployment {deployment_id} is no longer active - skipping update of "
                f"{len(agents)} agent(s) in this group"
            )
            return

        status = self.deployments[deployment_id]
        tasks = []

        for agent in agents:
            task = asyncio.create_task(
                self._update_single_agent(deployment_id, notification, agent, peer_results)
            )
            tasks.append(task)
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        # Run updates in parallel
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Count results
        for result in results:
            if isinstance(result, Exception):
                status.agents_failed += 1
            elif isinstance(result, AgentUpdateResponse):
                if result.decision == "accept":
                    status.agents_updated += 1
                elif result.decision == "notified":
                    # Agent was notified of shutdown request but may not actually shutdown
                    # Count as updated for now, but log the uncertainty
                    status.agents_updated += 1
                    logger.info(f"Agent {result.agent_id} was notified (not confirmed)")
                elif result.decision == "defer":
                    status.agents_deferred += 1
                else:
                    status.agents_failed += 1

        # Save state after updating counts
        self._save_state()

    async def _store_deletion_refusal(
        self, notification: UpdateNotification, agent: AgentInfo
    ) -> Optional[str]:
        """Why this update would wrongly delete the agent's store, or None."""
        from ciris_manager.deployment import store_deletion

        if not store_deletion.deletes_store(
            agent.version, notification.version, notification.agent_image
        ):
            return None

        all_agents: Optional[List[AgentInfo]] = None
        if store_deletion.accepted(notification.metadata) and self.manager:
            from ciris_manager.docker_discovery import DockerAgentDiscovery

            try:
                discovery = DockerAgentDiscovery(
                    self.manager.agent_registry,
                    docker_client_manager=self.manager.docker_client,
                )
                all_agents = await asyncio.to_thread(discovery.discover_agents)
            except Exception as e:
                logger.error(f"Could not list occurrences of {agent.agent_id}: {e}")
        return store_deletion.refusal(
            agent, notification.version, notification.agent_image, notification.metadata, all_agents
        )

    async def _update_single_agent(
        self,
        deployment_id: str,
        notification: UpdateNotification,
        agent: AgentInfo,
        peer_results: Optional[Dict[str, Any]] = None,
    ) -> AgentUpdateResponse:
        """
        Update a single agent.

        Args:
            deployment_id: Deployment identifier
            notification: Update notification
            agent: Agent to update

        Returns:
            Agent update response
        """
        from ciris_manager.audit import audit_deployment_action, audit_service_token_use

        logger.info(f"Starting update for agent {agent.agent_id} in deployment {deployment_id}")

        # Every update of an agent passes through here, so this is where a
        # release that deletes the agent's store is stopped (see store_deletion).
        refused = await self._store_deletion_refusal(notification, agent)
        if refused:
            logger.warning(f"Refusing update of {agent.agent_id}: {refused}")
            self._add_event(deployment_id, "store_deletion_refused", refused)
            return AgentUpdateResponse(
                agent_id=agent.agent_id, decision="reject", reason=refused, ready_at=None
            )

        try:
            # peer_results tracking removed - using shutdown endpoint instead of update endpoint

            # Build enhanced notification (for future use when agents support update endpoint)
            # update_payload = {
            #     "new_image": notification.agent_image,
            #     "message": notification.message,
            #     "deployment_id": deployment_id,
            #     "version": notification.version,
            #     "changelog": notification.changelog or notification.message,
            #     "risk_level": notification.risk_level,
            #     "peer_results": peer_results,
            #     "commit_sha": notification.commit_sha,
            # }

            # Call agent's graceful shutdown endpoint
            async with httpx.AsyncClient() as client:
                # Use shutdown endpoint instead of non-existent update endpoint
                # Build a more descriptive shutdown reason with enhanced version detection
                reason = build_version_reason(notification.version)

                # Add peer results if available (but NOT for the first group)
                if peer_results:
                    # Build peer summary
                    peer_info = []

                    if peer_results.get("explorers", {}).get("total", 0) > 0:
                        exp = peer_results["explorers"]
                        if exp.get("successful", 0) > 0:
                            avg_time = sum(exp.get("time_to_work", [])) / len(
                                exp.get("time_to_work", [1])
                            )
                            peer_info.append(
                                f"Explorers: {exp['successful']}/{exp['total']} succeeded (avg {avg_time:.1f}min to WORK)"
                            )

                    if peer_results.get("early_adopters", {}).get("total", 0) > 0:
                        ea = peer_results["early_adopters"]
                        if ea.get("successful", 0) > 0:
                            avg_time = sum(ea.get("time_to_work", [])) / len(
                                ea.get("time_to_work", [1])
                            )
                            peer_info.append(
                                f"Early adopters: {ea['successful']}/{ea['total']} succeeded (avg {avg_time:.1f}min to WORK)"
                            )

                    if peer_info:
                        reason = f"{reason} | Prior groups: {' | '.join(peer_info)}"

                # Add deployment ID for context
                reason = f"{reason} (deployment {deployment_id[:8]})"

                # Include structured changelog if available (Keep a Changelog format)
                if notification.changelog:
                    formatted_changelog = format_changelog_for_agent(notification.changelog)
                    if formatted_changelog:
                        reason = f"{reason}{formatted_changelog}"
                    else:
                        # Fall back to simple formatting for non-structured changelogs
                        changelog_lines = notification.changelog.strip().split("\n")
                        if len(changelog_lines) > 1:
                            formatted_changelog = "\nRelease notes:\n" + "\n".join(
                                f"  • {line.strip()}" for line in changelog_lines if line.strip()
                            )
                            reason = f"{reason}{formatted_changelog}"
                        else:
                            reason = f"{reason} - {notification.changelog}"
                elif notification.message and notification.message != "Update available":
                    # Fall back to message if no changelog
                    reason = f"{reason} - {notification.message}"

                # Handle different deployment strategies
                if notification.strategy == "docker":
                    # Manager forced - skip API call and directly restart container
                    logger.info(
                        f"Manager forced restart for agent {agent.agent_id} - bypassing API"
                    )

                    # Recreate the container with the new image
                    logger.info(f"Recreating container {agent.container_name} with new image...")

                    # Use the existing proper recreation method, passing server_id and new image for remote agents
                    recreated = await self._recreate_uninterruptible(
                        agent.agent_id,
                        agent.server_id,
                        notification.agent_image,
                        occurrence_id=agent.occurrence_id,
                        fresh_data=wants_fresh_data(notification.metadata),
                    )

                    if recreated:
                        # Update metadata with new image
                        if self.manager:
                            await self._update_agent_metadata(agent.agent_id, notification)

                        return AgentUpdateResponse(
                            agent_id=agent.agent_id,
                            decision="accept",
                            reason="Container forcefully recreated with new image via Docker",
                            ready_at=None,
                        )
                    else:
                        logger.error(f"Failed to recreate container for {agent.agent_id}")
                        return AgentUpdateResponse(
                            agent_id=agent.agent_id,
                            decision="reject",
                            reason="Failed to recreate container",
                            ready_at=None,
                        )

                # For API-based strategies (manual or immediate)
                # Add API indicator and risk level for clarity
                risk_indicator = get_risk_indicator(notification.risk_level)
                reason = f"Select TASK_COMPLETE to accept this verified automatic update: {reason} {risk_indicator}(API shutdown by wa-system-admin)"

                # Respect deployment strategy for force flag
                # "immediate" means force the shutdown via API, "manual" means consensual (agent decides)
                force_shutdown = notification.strategy == "immediate"

                shutdown_payload = {
                    "reason": reason,
                    "force": force_shutdown,
                    "confirm": True,
                }

                # Use centralized agent authentication
                from ciris_manager.agent_auth import get_agent_auth

                auth = get_agent_auth(self.manager.agent_registry if self.manager else None)
                try:
                    headers = auth.get_auth_headers(
                        agent.agent_id,
                        occurrence_id=agent.occurrence_id,
                        server_id=agent.server_id,
                    )
                except ValueError as e:
                    logger.error(f"Failed to authenticate with agent {agent.agent_id}: {e}")
                    return AgentUpdateResponse(
                        agent_id=agent.agent_id,
                        decision="reject",
                        reason=f"Authentication failed: {str(e)}",
                        ready_at=None,
                    )

                if not self._deployment_is_active(deployment_id):
                    logger.warning(
                        f"Deployment {deployment_id} was stopped before agent "
                        f"{agent.agent_id} was asked to shut down - not asking"
                    )
                    return AgentUpdateResponse(
                        agent_id=agent.agent_id,
                        decision="reject",
                        reason="Deployment cancelled before shutdown was requested",
                        ready_at=None,
                    )

                # Audit token use if using service token
                if "service:" in headers.get("Authorization", ""):
                    audit_service_token_use(
                        agent_id=agent.agent_id,
                        action=f"deployment_{deployment_id}",
                        success=True,
                        details={"deployment_id": deployment_id},
                    )

                # Log the shutdown request with strategy
                if force_shutdown:
                    deployment_mode = "API forced (immediate)"
                else:
                    deployment_mode = "consensual (agent decides)"

                agent_url = self._get_agent_url(agent)
                logger.info(
                    f"Requesting {deployment_mode} shutdown for agent {agent.agent_id} at {agent_url}/v1/system/shutdown"
                )
                audit_deployment_action(
                    deployment_id=deployment_id,
                    action="shutdown_requested",
                    details={"agent_id": agent.agent_id, "reason": shutdown_payload["reason"]},
                )

                response = await client.post(
                    f"{agent_url}/v1/system/shutdown",
                    json=shutdown_payload,
                    headers=headers,
                    timeout=30.0,
                )

                if response.status_code == 200:
                    # HTTP 200 means shutdown was requested, not necessarily accepted
                    # The agent may or may not actually shutdown based on its own logic
                    logger.info(f"Agent {agent.agent_id} notified of shutdown request (HTTP 200)")
                    audit_deployment_action(
                        deployment_id=deployment_id,
                        action="shutdown_notified",
                        success=True,
                        details={
                            "agent_id": agent.agent_id,
                            "note": "Agent notified but may not shutdown immediately",
                        },
                    )

                    # Update agent metadata with new image digests
                    if self.manager:
                        await self._update_agent_metadata(agent.agent_id, notification)
                        logger.debug(f"Updated metadata for agent {agent.agent_id}")

                    # Track that this agent is pending restart
                    deployment = self.deployments[deployment_id]
                    if agent.agent_id not in deployment.agents_pending_restart:
                        deployment.agents_pending_restart.append(agent.agent_id)
                    deployment.agents_in_progress[agent.agent_id] = "waiting_for_shutdown"
                    self._save_state()

                    # Wait for container to stop and recreate it with new image
                    logger.info(f"Waiting for container {agent.container_name} to stop...")
                    stopped = await self._wait_for_container_stop(
                        agent.container_name,
                        timeout=SHUTDOWN_WAIT_SECONDS,
                        server_id=agent.server_id,
                    )

                    if stopped:
                        # Update state to show we're restarting
                        deployment.agents_in_progress[agent.agent_id] = "restarting"
                        self._save_state()

                        logger.info(
                            f"Container {agent.container_name} stopped, recreating with new image..."
                        )
                        recreated = await self._recreate_uninterruptible(
                            agent.agent_id,
                            agent.server_id,
                            notification.agent_image,
                            occurrence_id=agent.occurrence_id,
                            fresh_data=wants_fresh_data(notification.metadata),
                        )

                        if recreated:
                            # Remove from pending and in-progress
                            if agent.agent_id in deployment.agents_pending_restart:
                                deployment.agents_pending_restart.remove(agent.agent_id)
                            if agent.agent_id in deployment.agents_in_progress:
                                del deployment.agents_in_progress[agent.agent_id]
                            self._save_state()

                            logger.info(
                                f"Successfully recreated container for agent {agent.agent_id}"
                            )
                            return AgentUpdateResponse(
                                agent_id=agent.agent_id,
                                decision="accept",
                                reason="Container recreated with new image",
                                ready_at=None,
                            )
                        else:
                            # Mark as failed
                            if agent.agent_id in deployment.agents_pending_restart:
                                deployment.agents_pending_restart.remove(agent.agent_id)
                            if agent.agent_id in deployment.agents_in_progress:
                                del deployment.agents_in_progress[agent.agent_id]
                            self._save_state()

                            logger.error(f"Failed to recreate container for agent {agent.agent_id}")
                            return AgentUpdateResponse(
                                agent_id=agent.agent_id,
                                decision="reject",
                                reason="Failed to recreate container",
                                ready_at=None,
                            )
                    else:
                        # Container didn't stop in time - keep it in pending_restart
                        # It may still stop later and need to be restarted
                        # Update progress state to indicate timeout
                        deployment.agents_in_progress[agent.agent_id] = "shutdown_timeout"
                        self._save_state()

                        logger.warning(
                            f"Container {agent.container_name} did not stop in time - keeping in pending restart list"
                        )

                        # Start a background task to monitor and restart when it eventually stops
                        asyncio.create_task(
                            self._monitor_and_restart_delayed_agent(
                                agent.agent_id, deployment_id, notification
                            )
                        )

                        return AgentUpdateResponse(
                            agent_id=agent.agent_id,
                            decision="notified",
                            reason="Container did not stop in expected time, will monitor for delayed shutdown",
                            ready_at=None,
                        )
                else:
                    # Log non-200 response with details
                    logger.error(
                        f"Agent {agent.agent_id} rejected update with HTTP {response.status_code}. "
                        f"Response body: {response.text[:500]}"
                    )
                    audit_deployment_action(
                        deployment_id=deployment_id,
                        action="update_rejected",
                        success=False,
                        details={
                            "agent_id": agent.agent_id,
                            "http_status": response.status_code,
                            "response_body": response.text[:500],
                        },
                    )
                    return AgentUpdateResponse(
                        agent_id=agent.agent_id,
                        decision="reject",
                        reason=f"HTTP {response.status_code}",
                        ready_at=None,
                    )

        except httpx.ConnectError as e:
            # Agent not reachable - could be stopped, shutting down, or in maintenance
            logger.warning(
                f"Agent {agent.agent_id} not reachable: {e}. Checking maintenance status..."
            )

            # Check if agent is in maintenance mode
            agent_info = (
                self.manager.agent_registry.get_agent(agent.agent_id) if self.manager else None
            )
            in_maintenance = agent_info and agent_info.do_not_autostart

            if in_maintenance:
                # Agent is in maintenance mode - skip it entirely
                logger.info(f"Agent {agent.agent_id} is in maintenance mode - skipping deployment")
                audit_deployment_action(
                    deployment_id=deployment_id,
                    action="skipped_maintenance",
                    success=True,
                    details={
                        "agent_id": agent.agent_id,
                        "note": "Agent in maintenance mode (do_not_autostart=true)",
                    },
                )
                return AgentUpdateResponse(
                    agent_id=agent.agent_id,
                    decision="skipped",
                    reason="Agent in maintenance mode",
                    ready_at=None,
                )
            else:
                # Agent is stopped but NOT in maintenance - update it
                logger.info(
                    f"Agent {agent.agent_id} is stopped but not in maintenance mode - updating and starting"
                )

                # Update agent metadata with new image digests
                if self.manager:
                    await self._update_agent_metadata(agent.agent_id, notification)
                    logger.debug(f"Updated metadata for stopped agent {agent.agent_id}")

                # Track that this agent is pending restart
                deployment = self.deployments[deployment_id]
                if agent.agent_id not in deployment.agents_pending_restart:
                    deployment.agents_pending_restart.append(agent.agent_id)
                deployment.agents_in_progress[agent.agent_id] = "restarting_stopped"
                self._save_state()

                # Recreate container with new image
                logger.info(f"Recreating stopped agent {agent.agent_id} with new image...")
                recreated = await self._recreate_agent_container(
                    agent.agent_id,
                    agent.server_id,
                    notification.agent_image,
                    occurrence_id=agent.occurrence_id,
                    fresh_data=wants_fresh_data(notification.metadata),
                )

                if recreated:
                    # Remove from pending and in-progress
                    if agent.agent_id in deployment.agents_pending_restart:
                        deployment.agents_pending_restart.remove(agent.agent_id)
                    if agent.agent_id in deployment.agents_in_progress:
                        del deployment.agents_in_progress[agent.agent_id]
                    self._save_state()

                    audit_deployment_action(
                        deployment_id=deployment_id,
                        action="stopped_agent_updated",
                        success=True,
                        details={
                            "agent_id": agent.agent_id,
                            "note": "Stopped agent updated and started with new image",
                        },
                    )

                    logger.info(f"Successfully updated and started stopped agent {agent.agent_id}")
                    return AgentUpdateResponse(
                        agent_id=agent.agent_id,
                        decision="accept",
                        reason="Stopped agent updated and started with new image",
                        ready_at=None,
                    )
                else:
                    # Mark as failed
                    if agent.agent_id in deployment.agents_pending_restart:
                        deployment.agents_pending_restart.remove(agent.agent_id)
                    if agent.agent_id in deployment.agents_in_progress:
                        del deployment.agents_in_progress[agent.agent_id]
                    self._save_state()

                    audit_deployment_action(
                        deployment_id=deployment_id,
                        action="stopped_agent_update_failed",
                        success=False,
                        details={
                            "agent_id": agent.agent_id,
                            "note": "Failed to recreate stopped agent container",
                        },
                    )

                    logger.error(f"Failed to update stopped agent {agent.agent_id}")
                    return AgentUpdateResponse(
                        agent_id=agent.agent_id,
                        decision="reject",
                        reason="Failed to recreate stopped agent container",
                        ready_at=None,
                    )
        except Exception as e:
            logger.error(f"Failed to update agent {agent.agent_id}: {e}", exc_info=True)
            audit_deployment_action(
                deployment_id=deployment_id,
                action="update_error",
                success=False,
                details={
                    "agent_id": agent.agent_id,
                    "error": str(e),
                    "error_type": type(e).__name__,
                },
            )
            return AgentUpdateResponse(
                agent_id=agent.agent_id,
                decision="reject",
                reason=str(e),
                ready_at=None,
            )

    async def _monitor_and_restart_delayed_agent(
        self, agent_id: str, deployment_id: str, notification: UpdateNotification
    ) -> None:
        """
        Monitor an agent that didn't stop within the initial timeout and restart it
        with the new image when it eventually does stop.

        This handles the case where agents take longer than expected to gracefully shutdown
        but still need to be updated to the new version.
        """
        try:
            logger.info(f"Starting delayed restart monitor for agent {agent_id}")
            container_name = f"ciris-{agent_id}"
            max_wait = 600  # Wait up to 10 minutes total
            check_interval = 10  # Check every 10 seconds
            elapsed = 0

            # Get agent info to determine which server to check
            agent_info = None
            if self.manager and hasattr(self.manager, "agent_registry"):
                agent_info = self.manager.agent_registry.get_agent(agent_id)

            while elapsed < max_wait:
                # Check if container has stopped
                try:
                    import docker

                    if agent_info and self.manager and hasattr(self.manager, "docker_client"):
                        client = self.manager.docker_client.get_client(agent_info.server_id)
                    else:
                        # Fallback to local docker for backward compatibility
                        client = docker.from_env()

                    container = client.containers.get(container_name)

                    # Check for all stopped states (consolidated from periodic check)
                    if container.status in ["exited", "dead", "removing", "removed"]:
                        logger.info(
                            f"Container {container_name} has stopped after delay (status: {container.status}), pulling new image and restarting..."
                        )

                        # Update state to restarting (from periodic check)
                        if deployment_id in self.deployments:
                            deployment = self.deployments[deployment_id]
                            deployment.agents_in_progress[agent_id] = "restarting"
                            self._save_state()

                        # Pull the new image first
                        compose_path = self.agent_dir / agent_id / "docker-compose.yml"
                        if compose_path.exists():
                            # Pull new image
                            pull_cmd = compose_cmd("-f", str(compose_path), "pull")
                            pull_process = await asyncio.create_subprocess_exec(
                                *pull_cmd,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            pull_stdout, pull_stderr = await pull_process.communicate()

                            if pull_process.returncode == 0:
                                logger.info(f"Successfully pulled new image for {agent_id}")
                            else:
                                logger.error(
                                    f"Failed to pull image for {agent_id}: {pull_stderr.decode()}"
                                )

                        # Recreate the container with new image
                        # Pass server_id to ensure remote agents use Docker API
                        server_id = (
                            agent_info.server_id
                            if agent_info and hasattr(agent_info, "server_id")
                            else "main"
                        )
                        # Pass the new image from notification to actually update the container
                        new_image = (
                            notification.agent_image
                            if notification and notification.agent_image
                            else None
                        )
                        recreated = await self._recreate_agent_container(
                            agent_id,
                            server_id=server_id,
                            new_image=new_image,
                            fresh_data=wants_fresh_data(
                                notification.metadata if notification else None
                            ),
                        )

                        if recreated:
                            logger.info(
                                f"Successfully restarted {agent_id} with new image after delayed shutdown"
                            )

                            # Update deployment state
                            if deployment_id in self.deployments:
                                deployment = self.deployments[deployment_id]
                                if agent_id in deployment.agents_pending_restart:
                                    deployment.agents_pending_restart.remove(agent_id)
                                if agent_id in deployment.agents_in_progress:
                                    del deployment.agents_in_progress[agent_id]
                                deployment.agents_updated += 1
                                self._save_state()

                                # Update agent metadata
                                if self.manager:
                                    await self._update_agent_metadata(agent_id, notification)
                        else:
                            logger.error(f"Failed to restart {agent_id} after delayed shutdown")

                            # Mark as failed in deployment
                            if deployment_id in self.deployments:
                                deployment = self.deployments[deployment_id]
                                if agent_id in deployment.agents_pending_restart:
                                    deployment.agents_pending_restart.remove(agent_id)
                                if agent_id in deployment.agents_in_progress:
                                    del deployment.agents_in_progress[agent_id]
                                deployment.agents_failed += 1
                                self._save_state()

                        return  # Exit monitor after handling restart

                except docker.errors.NotFound:
                    logger.warning(f"Container {container_name} not found, may have been removed")
                    return
                except Exception as e:
                    logger.error(f"Error checking container status: {e}")

                # Wait before checking again
                await asyncio.sleep(check_interval)
                elapsed += check_interval

            # Timeout - container never stopped
            logger.error(
                f"Agent {agent_id} never stopped after {max_wait} seconds, giving up on update"
            )

            # Mark as failed in deployment
            if deployment_id in self.deployments:
                deployment = self.deployments[deployment_id]
                if agent_id in deployment.agents_pending_restart:
                    deployment.agents_pending_restart.remove(agent_id)
                if agent_id in deployment.agents_in_progress:
                    del deployment.agents_in_progress[agent_id]
                deployment.agents_failed += 1
                self._save_state()

        except Exception as e:
            logger.error(f"Error in delayed restart monitor for {agent_id}: {e}")

    async def _wait_for_container_stop(
        self, container_name: str, timeout: int = 60, server_id: Optional[str] = "main"
    ) -> bool:
        """
        Wait for a container on its own server to actually stop.

        This used to shell out to the LOCAL docker CLI and, worse, treat a
        failed inspect as success:

            if result.returncode != 0:
                return True   # "not found or error" -> reported as stopped

        Every server is `is_local: false` - the manager host runs no agent
        containers at all - so `docker inspect <agent>` always failed there and
        the function returned True on its first poll. The `timeout` never
        applied. Production logs show the consequence exactly:

            02:28:16  Waiting for container ciris-datum to stop...
            02:28:16  Container ciris-datum stopped, recreating with new image...

        One second. The caller then recreated the container, hard-stopping it
        ~10s later, while the agent was still running its LLM-driven shutdown
        ritual. That is what stranded shutdown thoughts in PROCESSING on every
        deployment (CIRISAgent#1018).

        "Cannot reach the server" is now distinct from "the container is gone":
        only a genuine NotFound, or an observed terminal state, counts as
        stopped. Anything else keeps waiting and ultimately times out, so the
        caller takes its delayed-shutdown path instead of killing the agent.

        Args:
            container_name: Name of the container to monitor
            timeout: Maximum time to wait in seconds
            server_id: Server the container runs on

        Returns:
            True only if the container was OBSERVED stopped or absent.
        """
        import time

        import docker.errors

        deadline = time.time() + timeout

        if not self.manager:
            logger.warning(
                f"No manager available to check {container_name}; cannot confirm it stopped"
            )
            return False

        manager = self.manager

        def _status() -> Optional[str]:
            """Returns the status or "__absent__"; raises when unreachable."""
            client = manager.docker_client.get_client(server_id or "main")
            try:
                container = client.containers.get(container_name)
            except docker.errors.NotFound:
                return "__absent__"
            container.reload()
            return str(container.status or "").lower()

        while time.time() < deadline:
            try:
                status = await asyncio.to_thread(_status)
            except Exception as e:
                # Unreachable server, TLS problem, etc. We do NOT know that the
                # container stopped, so keep waiting rather than claim it did.
                logger.warning(
                    f"Could not check {container_name} on {server_id}: {e}. "
                    "Treating as unknown, not as stopped."
                )
                await asyncio.sleep(2)
                continue

            if status == "__absent__":
                logger.info(f"Container {container_name} no longer exists on {server_id}")
                return True
            if status in ("exited", "dead", "removing", "removed"):
                logger.info(f"Container {container_name} has stopped (status: {status})")
                return True

            logger.debug(f"Container {container_name} status: {status}, waiting...")
            await asyncio.sleep(2)

        logger.warning(
            f"Timeout after {timeout}s waiting for container {container_name} on {server_id} "
            "to stop; it is still running"
        )
        return False

    def _registry_compose_path(
        self,
        agent_id: str,
        occurrence_id: Optional[str] = None,
        server_id: Optional[str] = None,
    ) -> Path:
        """Resolve an agent's compose file from the registry.

        Multi-occurrence agents record paths like `docker-compose-002.yml`, so
        assuming `<agents>/<agent_id>/docker-compose.yml` reads the wrong file
        (or none) and silently falls back to stale environment.
        """
        # Same convention as CIRISManager.compose_filename: occurrences share a
        # directory, so the filename carries the occurrence id.
        filename = (
            f"docker-compose-{occurrence_id}.yml"
            if occurrence_id and occurrence_id != "default"
            else "docker-compose.yml"
        )
        default = Path("/opt/ciris/agents") / agent_id / filename
        registry = getattr(self, "agent_registry", None)
        if not registry:
            return default
        try:
            agent = registry.get_agent(
                agent_id, occurrence_id=occurrence_id, server_id=server_id or "main"
            )
        except Exception:
            return default
        if agent and getattr(agent, "compose_file", None):
            return Path(agent.compose_file)
        return default

    async def _recreate_agent_container(
        self,
        agent_id: str,
        server_id: Optional[str] = "main",
        new_image: Optional[str] = None,
        occurrence_id: Optional[str] = None,
        fresh_data: bool = False,
    ) -> bool:
        """
        Recreate an agent container using Docker API.

        Args:
            agent_id: ID of the agent to recreate
            server_id: Server where the agent is hosted (default: "main")
            new_image: New Docker image to use (if None, uses existing image)
            fresh_data: Mount new, empty folders at /app/data and /app/identity;
                the old ones are kept, unmounted (see store_deletion.with_fresh_data)

        Returns:
            True if successful, False otherwise
        """
        try:
            import docker

            # Check if agent has maintenance mode enabled
            if hasattr(self, "agent_registry") and self.agent_registry:
                agent = self.agent_registry.get_agent(agent_id)
                if agent and hasattr(agent, "do_not_autostart") and agent.do_not_autostart:
                    logger.info(
                        f"Agent {agent_id} has maintenance mode enabled - skipping container recreation"
                    )
                    return True  # Return True to avoid deployment failure, but skip the operation

            logger.info(f"Recreating container for agent {agent_id} on server {server_id}...")

            # Find the actual container name by listing containers on the target server
            # (important for multi-occurrence agents which have suffixes like -002)
            container_name = f"ciris-{agent_id}"  # Default fallback

            try:
                # Get Docker client for the server
                if server_id == "main":
                    import docker as docker_lib

                    docker_client_for_search = docker_lib.from_env()
                else:
                    if self.manager and hasattr(self.manager, "docker_client"):
                        docker_client_for_search = self.manager.docker_client.get_client(server_id)
                    else:
                        raise RuntimeError(f"Cannot get Docker client for server {server_id}")

                # List containers that match the agent_id pattern
                # Use all=True to include stopped/exited containers (important for recreation)
                containers = docker_client_for_search.containers.list(all=True)
                for container in containers:
                    # Check if this container belongs to our agent
                    env_vars = container.attrs.get("Config", {}).get("Env", [])
                    for env in env_vars:
                        if env.startswith(f"CIRIS_AGENT_ID={agent_id}"):
                            # Found it! Use the actual container name
                            if container.name:
                                container_name = container.name
                            logger.info(
                                f"Found actual container name for {agent_id} on {server_id}: {container_name}"
                            )
                            break
                    if container_name != f"ciris-{agent_id}":
                        break  # Found it, stop searching

            except Exception as e:
                logger.warning(
                    f"Could not find container for {agent_id} on {server_id}, using default name: {e}"
                )

            old_config = None
            docker_client = None

            # Check if this is truly a local server (manager running on same host)
            is_local_server = False
            if (
                self.manager
                and hasattr(self.manager, "docker_client")
                and self.manager.docker_client
            ):
                try:
                    server_config = self.manager.docker_client.get_server_config(server_id)
                    is_local_server = server_config.is_local
                except Exception:
                    # If we can't get config, assume not local for safety
                    is_local_server = False

            if fresh_data and is_local_server:
                logger.error(f"--fresh-data is only supported for remote agents, not {agent_id}")
                return False

            # For remote servers (including "main" when manager is on separate host), use Docker API
            if not is_local_server:
                # Get Docker client for remote server via manager
                if not (
                    self.manager
                    and hasattr(self.manager, "docker_client")
                    and self.manager.docker_client
                ):
                    logger.error(
                        "docker_client required for remote servers but not available on manager"
                    )
                    return False

                docker_client = self.manager.docker_client.get_client(server_id)

                # Get the old container's configuration before removing it
                logger.info(f"Getting configuration from existing container {container_name}...")
                try:
                    old_container = docker_client.containers.get(container_name)
                    # Store the configuration we need to recreate the container
                    old_config = {
                        "image": old_container.image.tags[0]
                        if old_container.image.tags
                        else old_container.image.id,
                        "environment": old_container.attrs.get("Config", {}).get("Env", []),
                        "volumes": old_container.attrs.get("HostConfig", {}).get("Binds", []),
                        "ports": old_container.attrs.get("HostConfig", {}).get("PortBindings", {}),
                        "networks": list(
                            old_container.attrs.get("NetworkSettings", {})
                            .get("Networks", {})
                            .keys()
                        ),
                        "restart_policy": old_container.attrs.get("HostConfig", {}).get(
                            "RestartPolicy", {}
                        ),
                        "labels": old_container.attrs.get("Config", {}).get("Labels", {}),
                    }
                    logger.info(f"Captured configuration from container {container_name}")

                    # Decided and prepared before anything is stopped: a refusal
                    # (an exception) must leave the running agent alone.
                    new_identity = ""
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
                    if fresh_data:
                        from ciris_manager.identity_volume import (
                            identity_host_dir,
                            prepare_identity_dir,
                        )

                        base = identity_host_dir(old_config["volumes"], agent_id)
                        if base is None:
                            raise ValueError(f"no place on the host for {agent_id}'s new identity")
                        new_identity = f"{base}-{stamp}"
                        with_fresh_data(
                            old_config["volumes"],
                            old_config["environment"],
                            container_name,
                            stamp,
                            new_identity,
                        )
                        prepare_identity_dir(docker_client, old_container.image.id, new_identity)

                    # Stop and remove the old container
                    old_container.stop(timeout=CONTAINER_STOP_GRACE_SECONDS)
                    logger.info(f"Stopped container {container_name}")
                    if not self._persist_identity_volume(
                        docker_client, old_container, old_config, container_name, agent_id
                    ):
                        return False
                    if fresh_data:
                        logger.info(
                            f"{container_name} gets an empty /app/data and /app/identity; its old binds were "
                            f"{old_config['volumes']} and are left as they are"
                        )
                        old_config["volumes"] = with_fresh_data(
                            old_config["volumes"],
                            old_config["environment"],
                            container_name,
                            stamp,
                            new_identity,
                        )
                    old_container.remove()
                    logger.info(f"Removed container {container_name}")
                except docker.errors.NotFound:
                    logger.warning(f"Container {container_name} not found, cannot capture config")
                    return False
                except Exception as e:
                    logger.error(f"Error getting/removing old container: {e}")
                    return False

            # For local server, use docker-compose as before
            if is_local_server:
                # Find the agent's docker-compose file
                agent_dir = Path("/opt/ciris/agents") / agent_id
                compose_file = agent_dir / "docker-compose.yml"

                if not compose_file.exists():
                    logger.error(f"Docker compose file not found: {compose_file}")
                    return False

                # Regenerate compose file to pick up latest configs (LLM, OAuth, adapters, etc.)
                # This ensures all registry-stored configurations are applied during deployment
                if self.manager and hasattr(self.manager, "regenerate_agent_compose"):
                    try:
                        logger.info(f"Regenerating compose file for agent {agent_id}...")
                        await self.manager.regenerate_agent_compose(agent_id)
                        logger.info(f"Compose file regenerated with latest configs for {agent_id}")
                    except Exception as e:
                        logger.warning(f"Failed to regenerate compose for {agent_id}: {e}")
                        # Continue with existing compose file if regeneration fails

                # If new_image is provided, update the docker-compose.yml with the new image tag
                if new_image:
                    try:
                        import yaml

                        with open(compose_file, "r") as f:
                            compose_config = yaml.safe_load(f)

                        # Update the image for the agent service
                        if "services" in compose_config:
                            for service_name, service_config in compose_config["services"].items():
                                if "image" in service_config:
                                    old_image = service_config["image"]
                                    service_config["image"] = new_image
                                    logger.info(
                                        f"Updated docker-compose.yml image: {old_image} -> {new_image}"
                                    )

                        # Write the updated compose file
                        with open(compose_file, "w") as f:
                            yaml.dump(
                                compose_config,
                                f,
                                default_flow_style=False,
                                sort_keys=False,
                                width=120,
                            )
                        logger.info(f"Saved updated docker-compose.yml for agent {agent_id}")
                    except Exception as e:
                        logger.error(f"Failed to update docker-compose.yml with new image: {e}")
                        return False

                # The regenerated compose mounts /app/identity. If the running
                # container predates that, move its identity out before compose
                # replaces it, or the new container comes up as a new node.
                if not await self._persist_local_identity_volume(
                    server_id or "main", container_name, agent_id
                ):
                    return False

                # Run docker-compose up -d with --pull always to use the newly pulled image
                logger.info(f"Starting new container for agent {agent_id}...")
                result = await asyncio.create_subprocess_exec(
                    *compose_cmd("-f", str(compose_file), "up", "-d", "--pull", "always"),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=str(agent_dir),
                )
                stdout, stderr = await result.communicate()

                if result.returncode != 0:
                    logger.error(f"Failed to recreate container: {stderr.decode()}")
                    return False

                logger.info(f"Successfully ran docker-compose up for agent {agent_id}")
            else:
                # For remote servers, use Docker API to recreate container
                logger.info(
                    f"Remote agent {agent_id}, recreating via Docker API on server {server_id}..."
                )

                if not old_config:
                    logger.error("No old config captured, cannot recreate container")
                    return False

                # Determine which image to use
                target_image = new_image if new_image else old_config["image"]

                # docker_client is guaranteed to be set when not is_local_server
                assert docker_client is not None, "docker_client should be set for remote servers"

                # Regenerate compose to get latest environment (LLM, OAuth, adapters, etc.)
                updated_environment = old_config["environment"]
                if self.manager and hasattr(self.manager, "regenerate_agent_compose"):
                    try:
                        logger.info(f"Regenerating compose for remote agent {agent_id}...")
                        # Pass the composite key. Without it the lookup defaults to
                        # server "main", so for any agent on a remote server this
                        # raised "Agent <id> not found", fell through to the
                        # `except` below, and recreated the container with STALE
                        # environment - silently reverting the config change that
                        # triggered the recreate, then syncing that stale compose
                        # back over the manager's authoritative copy.
                        await self.manager.regenerate_agent_compose(
                            agent_id, occurrence_id=occurrence_id, server_id=server_id
                        )
                        # Use the registry's recorded path: multi-occurrence agents
                        # use names like docker-compose-002.yml, not the default.
                        compose_file = self._registry_compose_path(
                            agent_id, occurrence_id, server_id
                        )
                        if compose_file.exists():
                            import yaml

                            with open(compose_file, "r") as f:
                                compose_config = yaml.safe_load(f)
                            if "services" in compose_config:
                                for service_config in compose_config["services"].values():
                                    if "environment" in service_config:
                                        updated_environment = service_config["environment"]
                                        logger.info(
                                            f"Using updated environment from regenerated compose for {agent_id}"
                                        )
                                        break
                    except Exception as e:
                        logger.warning(
                            f"Failed to regenerate compose for remote {agent_id}: {e}, using old env"
                        )

                # Pull only when the caller asked for an image. A recreate that
                # was not asked to change the image must not change it: the old
                # container's image is on this host already, and pulling a moving
                # tag such as `latest` here would install whatever it now names.
                # After agent 3.0 that means deleting the agent's store on a
                # config update (see deployment/store_deletion.py).
                if new_image:
                    logger.info(f"Pulling image {target_image} on remote server {server_id}...")
                    try:
                        docker_client.images.pull(target_image)
                        logger.info(f"Pulled image {target_image}")
                    except Exception as e:
                        logger.warning(f"Failed to pull image: {e}, continuing anyway")
                        # Don't fail if pull fails - the image might already be there
                else:
                    logger.info(f"Keeping image {target_image} as it is on server {server_id}")

                # Create new container with updated image and environment
                logger.info(f"Creating new container {container_name} on server {server_id}...")
                try:
                    new_container = docker_client.containers.create(
                        image=target_image,
                        name=container_name,
                        environment=updated_environment,
                        volumes=old_config["volumes"],
                        ports=old_config["ports"],
                        network=old_config["networks"][0] if old_config["networks"] else None,
                        restart_policy=old_config["restart_policy"],
                        labels=old_config["labels"],
                        detach=True,
                    )
                    new_container.start()
                    logger.info(
                        f"Successfully created and started container {container_name} on remote server"
                    )

                    # Sync compose file to remote server so manual restarts use correct image
                    if server_id is not None:
                        await self._sync_compose_to_remote_server(
                            agent_id=agent_id,
                            server_id=server_id,
                            docker_client=docker_client,
                            target_image=target_image,
                            updated_environment=updated_environment,
                        )
                except Exception as e:
                    logger.error(f"Failed to create container via Docker API: {e}")
                    return False

            # Fix permissions on agent directories (local server only)
            if is_local_server:
                agent_dir = Path("/opt/ciris/agents") / agent_id
                logger.info(f"Fixing permissions for agent {agent_id} directories...")
                helper_script = Path("/usr/local/bin/ciris-fix-permissions")
                if helper_script.exists():
                    perm_result = await asyncio.create_subprocess_exec(
                        str(helper_script),
                        str(agent_dir),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    perm_stdout, perm_stderr = await perm_result.communicate()

                    if perm_result.returncode == 0:
                        logger.info(f"Successfully fixed permissions for agent {agent_id}")
                    else:
                        logger.warning(
                            f"Permission fix failed for agent {agent_id}: {perm_stderr.decode()}"
                        )
                else:
                    logger.warning(
                        f"Permission helper not found at {helper_script}, skipping permission fix"
                    )

            # Wait a moment for container to start
            await asyncio.sleep(5)

            # Verify container is running
            if not is_local_server:
                # For remote servers, use Docker API to verify
                assert docker_client is not None, "docker_client should be set for remote servers"
                try:
                    new_container = docker_client.containers.get(container_name)
                    status = new_container.status
                    logger.info(f"Container {container_name} status: {status}")
                    return bool(status == "running")
                except docker.errors.NotFound:
                    logger.error(f"Container {container_name} not found after recreation")
                    return False
                except Exception as e:
                    logger.warning(f"Error checking container status: {e}")
                    return False
            else:
                # For local server, use docker inspect command
                check_result = await asyncio.create_subprocess_exec(
                    "docker",
                    "inspect",
                    container_name,
                    "--format",
                    "{{.State.Status}}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                check_stdout, _ = await check_result.communicate()

                if check_result.returncode == 0:
                    status = check_stdout.decode().strip()
                    if status == "running":
                        logger.info(f"Container {container_name} is running")
                        return True
                    else:
                        logger.warning(f"Container {container_name} status: {status}")

                return False

        except Exception as e:
            logger.error(f"Error recreating container for agent {agent_id}: {e}")
            return False

    async def _persist_local_identity_volume(
        self, server_id: str, container_name: str, agent_id: Optional[str] = None
    ) -> bool:
        """Local (compose) counterpart of _persist_identity_volume.

        Compose recreates the container itself, so stop it here, move its
        identity, and let `compose up` create the replacement with the bind.
        """
        import docker

        if not (self.manager and getattr(self.manager, "docker_client", None)):
            return True
        try:
            docker_client = self.manager.docker_client.get_client(server_id)
            container = docker_client.containers.get(container_name)
        except docker.errors.NotFound:
            return True
        except Exception as e:
            logger.warning(f"Could not inspect {container_name} for its identity mount: {e}")
            return True

        config = {"volumes": container.attrs.get("HostConfig", {}).get("Binds", [])}
        from ciris_manager.identity_volume import has_identity_bind

        if has_identity_bind(config["volumes"]):
            return True
        container.stop(timeout=CONTAINER_STOP_GRACE_SECONDS)
        return self._persist_identity_volume(
            docker_client, container, config, container_name, agent_id
        )

    def _persist_identity_volume(
        self,
        docker_client,
        old_container,
        old_config: dict,
        container_name: str,
        agent_id: Optional[str] = None,
    ) -> bool:
        """Move a stopped container's /app/identity onto a host bind before recreate.

        The node identity lived in the container layer, so every recreate minted
        a new node and dropped its claim. If the container already mounts
        /app/identity there is nothing to do. Otherwise copy the old identity to
        <agent_dir>/identity on the agent's host and add the bind to
        old_config["volumes"], which the new container is created from.

        <agent_dir> is the parent of the /app/data bind. An agent whose data
        lives in a named volume has no such bind; its agent directory is then
        /opt/ciris/agents/<agent_id>, where its compose file already lives.

        On failure, start the old container again (it still holds the identity)
        and return False so the recreate is abandoned rather than minting a new
        node.
        """
        from ciris_manager.identity_volume import (
            has_identity_bind,
            identity_host_dir,
            prepare_identity_dir,
            read_identity_archive,
            with_identity_bind,
        )

        binds = old_config.get("volumes") or []
        if has_identity_bind(binds):
            return True
        host_dir = identity_host_dir(binds, agent_id)
        if host_dir is None:
            logger.warning(
                f"{container_name} has no /app/data bind and no agent id to place "
                "/app/identity under; recreating without a persistent identity"
            )
            return True

        try:
            archive = read_identity_archive(old_container)
            prepare_identity_dir(docker_client, old_container.image.id, host_dir, archive)
        except Exception as e:
            logger.error(
                f"Not recreating {container_name}: its node identity could not be moved "
                f"to {host_dir}: {e}. Restarting the old container."
            )
            try:
                old_container.start()
            except Exception as start_error:
                logger.error(f"Could not restart {container_name}: {start_error}")
            return False

        old_config["volumes"] = with_identity_bind(binds, host_dir)
        logger.info(f"Node identity of {container_name} now persists at {host_dir}")
        return True

    async def _sync_compose_to_remote_server(
        self,
        agent_id: str,
        server_id: str,
        docker_client: Any,
        target_image: Optional[str] = None,
        updated_environment: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """
        Sync the docker-compose.yml file to a remote server.

        This ensures the remote server's compose file is updated after deployment,
        so manual restarts on the remote server will use the correct image/config.

        Args:
            agent_id: Agent identifier
            server_id: Remote server ID
            docker_client: Docker client for the remote server
            target_image: New image to use (if updating)
            updated_environment: Updated environment variables (if any)

        Returns:
            True if sync succeeded, False otherwise
        """
        import base64
        import yaml

        try:
            # Read compose file from manager's local filesystem
            agent_dir = self.agent_dir / agent_id
            compose_file = agent_dir / "docker-compose.yml"

            compose_config = None
            if compose_file.exists():
                with open(compose_file, "r") as f:
                    compose_config = yaml.safe_load(f)
            else:
                # Try to generate compose file if it doesn't exist
                logger.info(
                    f"No local compose file for {agent_id}, generating from environment/image"
                )
                if target_image and updated_environment:
                    # Create minimal compose config from provided data
                    agent_dir.mkdir(parents=True, exist_ok=True)
                    compose_config = {
                        "version": "3.8",
                        "services": {
                            agent_id: {
                                "container_name": f"ciris-{agent_id}",
                                "image": target_image,
                                "environment": updated_environment,
                                "restart": "no",
                            }
                        },
                    }
                    # Save locally for future use
                    with open(compose_file, "w") as f:
                        yaml.dump(
                            compose_config,
                            f,
                            default_flow_style=False,
                            sort_keys=False,
                            width=120,
                        )
                    logger.info(f"Generated local compose file: {compose_file}")
                else:
                    logger.warning(
                        f"Cannot generate compose for {agent_id}: missing image or environment"
                    )
                    return False

            # Update image tag if provided
            if target_image and "services" in compose_config:
                for service_config in compose_config["services"].values():
                    if "image" in service_config:
                        old_image = service_config["image"]
                        service_config["image"] = target_image
                        logger.info(
                            f"Updating compose image for remote sync: {old_image} -> {target_image}"
                        )

            # Update environment if provided
            if updated_environment and "services" in compose_config:
                for service_config in compose_config["services"].values():
                    service_config["environment"] = updated_environment

            # Serialize compose config to YAML
            compose_content = yaml.dump(
                compose_config,
                default_flow_style=False,
                sort_keys=False,
                width=120,
            )

            # Encode for safe transport via shell
            encoded_content = base64.b64encode(compose_content.encode()).decode()

            # Remote path for compose file
            remote_compose_path = f"/opt/ciris/agents/{agent_id}/docker-compose.yml"

            # Get nginx container to exec into (has /opt/ciris mounted)
            try:
                nginx_container = docker_client.containers.get("ciris-nginx")

                # Create directory if needed and write compose file
                write_cmd = (
                    f"mkdir -p /opt/ciris/agents/{agent_id} && "
                    f"echo '{encoded_content}' | base64 -d > {remote_compose_path}"
                )
                exec_result = nginx_container.exec_run(f'sh -c "{write_cmd}"', user="root")

                if exec_result.exit_code != 0:
                    logger.error(f"Failed to write compose file to remote: {exec_result.output}")
                    return False

                logger.info(
                    f"✅ Synced compose file to remote server {server_id}: {remote_compose_path}"
                )

                # Also save the updated compose file locally for consistency
                try:
                    agent_dir.mkdir(parents=True, exist_ok=True)
                    with open(compose_file, "w") as f:
                        f.write(compose_content)
                    logger.info(f"Updated local compose file: {compose_file}")
                except Exception as e:
                    logger.warning(f"Could not update local compose file: {e}")
                return True

            except Exception as e:
                logger.warning(f"Could not use nginx container for compose sync: {e}")
                # Try using alpine container as fallback
                try:
                    docker_client.containers.run(
                        "alpine:latest",
                        command=f"sh -c \"mkdir -p /opt/ciris/agents/{agent_id} && echo '{encoded_content}' | base64 -d > {remote_compose_path}\"",
                        volumes={"/opt/ciris": {"bind": "/opt/ciris", "mode": "rw"}},
                        remove=True,
                        detach=False,
                    )
                    logger.info(
                        f"✅ Synced compose file to remote server {server_id} (via alpine): {remote_compose_path}"
                    )
                    return True
                except Exception as alpine_e:
                    logger.error(f"Failed to sync compose via alpine: {alpine_e}")
                    return False

        except Exception as e:
            logger.error(f"Error syncing compose file to remote server {server_id}: {e}")
            return False

    async def _recover_interrupted_deployment(self, deployment: DeploymentStatus) -> None:
        """
        Recover an interrupted deployment after manager restart.

        Args:
            deployment: The deployment to recover
        """
        logger.info(f"Starting recovery for interrupted deployment {deployment.deployment_id}")

        try:
            # Process agents that were pending restart
            for agent_id in list(deployment.agents_pending_restart):
                logger.info(f"Recovering restart for agent {agent_id}")

                # Check if container is already stopped
                container_name = f"ciris-{agent_id}"
                status_result = await asyncio.create_subprocess_exec(
                    "docker",
                    "inspect",
                    container_name,
                    "--format",
                    "{{.State.Status}}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await status_result.communicate()

                if status_result.returncode != 0:
                    # Container doesn't exist - try to recreate it
                    logger.info(f"Container {container_name} not found, attempting recreation")
                    # Get server_id from registry
                    server_id = "main"  # default
                    if hasattr(self, "agent_registry") and self.agent_registry:
                        agent_info = self.agent_registry.get_agent(agent_id)
                        if agent_info and hasattr(agent_info, "server_id"):
                            server_id = agent_info.server_id
                    recreated = await self._recreate_agent_container(agent_id, server_id)
                    if recreated:
                        deployment.agents_updated += 1
                        deployment.agents_pending_restart.remove(agent_id)
                        if agent_id in deployment.agents_in_progress:
                            del deployment.agents_in_progress[agent_id]
                        logger.info(f"Successfully recovered agent {agent_id}")
                    else:
                        deployment.agents_failed += 1
                        deployment.agents_pending_restart.remove(agent_id)
                        if agent_id in deployment.agents_in_progress:
                            del deployment.agents_in_progress[agent_id]
                        logger.error(f"Failed to recover agent {agent_id}")
                else:
                    status = stdout.decode().strip()
                    if status in ["exited", "dead", "removing", "removed"]:
                        # Container is stopped, recreate it
                        logger.info(f"Container {container_name} is stopped, recreating")
                        # Get server_id from registry
                        server_id = "main"  # default
                        if hasattr(self, "agent_registry") and self.agent_registry:
                            agent_info = self.agent_registry.get_agent(agent_id)
                            if agent_info and hasattr(agent_info, "server_id"):
                                server_id = agent_info.server_id
                        recreated = await self._recreate_agent_container(agent_id, server_id)
                        if recreated:
                            deployment.agents_updated += 1
                            deployment.agents_pending_restart.remove(agent_id)
                            if agent_id in deployment.agents_in_progress:
                                del deployment.agents_in_progress[agent_id]
                            logger.info(f"Successfully recovered agent {agent_id}")
                        else:
                            deployment.agents_failed += 1
                            deployment.agents_pending_restart.remove(agent_id)
                            if agent_id in deployment.agents_in_progress:
                                del deployment.agents_in_progress[agent_id]
                            logger.error(f"Failed to recover agent {agent_id}")
                    elif status == "running":
                        # Container is already running - check if it's the new version
                        # For now, assume it was successfully updated
                        logger.info(
                            f"Container {container_name} is already running, assuming update completed"
                        )
                        deployment.agents_updated += 1
                        deployment.agents_pending_restart.remove(agent_id)
                        if agent_id in deployment.agents_in_progress:
                            del deployment.agents_in_progress[agent_id]
                    else:
                        # Container in unexpected state
                        logger.warning(f"Container {container_name} in unexpected state: {status}")
                        deployment.agents_failed += 1
                        deployment.agents_pending_restart.remove(agent_id)
                        if agent_id in deployment.agents_in_progress:
                            del deployment.agents_in_progress[agent_id]

                # Save state after each agent
                self._save_state()

            # Check if deployment is complete
            if (
                deployment.agents_updated + deployment.agents_deferred + deployment.agents_failed
            ) >= deployment.agents_total:
                deployment.status = "completed"
                deployment.completed_at = datetime.now(timezone.utc).isoformat()
                deployment.message = f"Deployment recovered after manager restart: {deployment.agents_updated} updated, {deployment.agents_deferred} deferred, {deployment.agents_failed} failed"
                self.current_deployment = None
                logger.info(f"Deployment {deployment.deployment_id} recovery completed")
            else:
                # Continue with remaining agents if needed
                logger.info(f"Deployment {deployment.deployment_id} recovery in progress")

            self._save_state()

        except Exception as e:
            logger.error(f"Error recovering deployment {deployment.deployment_id}: {e}")
            deployment.status = "failed"
            deployment.completed_at = datetime.now(timezone.utc).isoformat()
            deployment.message = f"Recovery failed: {str(e)}"
            self.current_deployment = None
            self._save_state()

    async def check_timed_out_shutdowns(self) -> None:
        """
        DEPRECATED: Timeout monitoring consolidated into _monitor_and_restart_delayed_agent.

        Previously this method duplicated timeout handling logic, creating race conditions
        where both this periodic check and the background task would attempt to restart
        the same agent simultaneously. All timeout handling is now managed by the
        dedicated background task created when a shutdown timeout is first detected.

        This method remains as a stub for backward compatibility and may be removed
        in a future version.
        """
        # All timeout monitoring now handled by _monitor_and_restart_delayed_agent
        pass

    def _new_gui_only_deployment(self, notification: UpdateNotification) -> DeploymentStatus:
        """Record a new in-progress GUI-only deployment and start it. Caller holds the lock."""
        deployment_id = str(uuid4())
        status = DeploymentStatus(
            deployment_id=deployment_id,
            notification=notification,
            agents_total=0,
            agents_updated=0,
            agents_deferred=0,
            agents_failed=0,
            started_at=datetime.now(timezone.utc).isoformat(),
            staged_at=None,
            completed_at=None,
            status="in_progress",
            message="GUI Update: in progress",
            canary_phase=None,
        )
        self.deployments[deployment_id] = status
        self.current_deployment = deployment_id
        self._save_state()
        self._spawn_gui_only_deployment(deployment_id, notification)
        return status

    def _spawn_gui_only_deployment(
        self, deployment_id: str, notification: UpdateNotification
    ) -> None:
        """Run a GUI-only deployment in the background. Caller holds the lock."""
        task = asyncio.create_task(self._run_gui_only_deployment(deployment_id, notification))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        self._register_deployment_task(deployment_id, task)

    async def _run_gui_only_deployment(
        self, deployment_id: str, notification: UpdateNotification
    ) -> None:
        """Check the GUI server, swap the GUI if needed, and record the outcome."""
        status = self.deployments.get(deployment_id)
        try:
            _, needs_update = await self._check_agents_need_update(notification, [])
            if not needs_update:
                outcome, message = "completed", "GUI Update: image unchanged, nothing to do"
            elif await self._update_nginx_container(
                notification.gui_image or "", notification.nginx_image
            ):
                outcome, message = "completed", "GUI Update: GUI container updated successfully"
            else:
                outcome, message = "failed", "GUI Update: Failed to update GUI container"
        except Exception as e:
            logger.error(f"GUI-only deployment {deployment_id} failed: {e}", exc_info=True)
            outcome, message = "failed", f"GUI Update: {e}"
        finally:
            async with self._deployment_lock:
                if self.current_deployment == deployment_id:
                    self.current_deployment = None

        if status:
            status.status = outcome
            status.message = message
            status.agents_total = 0
            status.completed_at = datetime.now(timezone.utc).isoformat()
            self._save_state()
        logger.info(f"GUI-only deployment {deployment_id} {outcome}: {message}")

    def _gui_docker_client(self) -> Any:
        """Docker client for the server that runs the shared GUI container."""
        if not self.manager or not getattr(self.manager, "docker_client", None):
            raise RuntimeError("No Docker client manager available for the GUI server")
        return self.manager.docker_client.get_client(GUI_SERVER_ID)

    async def _get_gui_image_ids(self, gui_image: str) -> tuple[Optional[str], Optional[str]]:
        """Pull gui_image on the GUI server and compare it with the running GUI.

        Returns (target image id, running container image id), with None for
        whichever could not be determined. Both ids come from the same daemon,
        so equality means the container already runs the target image.
        """
        import docker.errors

        def _probe() -> tuple[Optional[str], Optional[str]]:
            client = self._gui_docker_client()
            target_id: Optional[str] = None
            running_id: Optional[str] = None
            try:
                target_id = str(client.images.pull(gui_image).id)
            except Exception as e:
                logger.warning(f"Could not pull {gui_image} on {GUI_SERVER_ID}: {e}")
            try:
                container = client.containers.get(GUI_CONTAINER_NAME)
                running_id = str(container.attrs.get("Image") or "") or None
            except docker.errors.NotFound:
                logger.warning(f"No {GUI_CONTAINER_NAME} container on {GUI_SERVER_ID}")
            except Exception as e:
                logger.warning(f"Could not inspect {GUI_CONTAINER_NAME} on {GUI_SERVER_ID}: {e}")
            return target_id, running_id

        try:
            return await asyncio.to_thread(_probe)
        except Exception as e:
            logger.warning(f"GUI server {GUI_SERVER_ID} unreachable: {e}")
            return None, None

    @staticmethod
    def _gui_run_kwargs(client: Any, old: Any) -> Dict[str, Any]:
        """containers.run() kwargs that recreate the GUI the way it runs now.

        Copies network, ports, restart policy, binds and operator-set env from
        the existing container. Env baked into the old image (build hashes and
        the like) is left out so the new image's own values apply. No
        healthcheck override: the image's HEALTHCHECK is the source of truth.
        """
        if old is None:
            return {
                "ports": {"3000/tcp": 3000},
                "restart_policy": {"Name": "unless-stopped"},
                "environment": ["NEXT_TELEMETRY_DISABLED=1"],
            }

        host = old.attrs.get("HostConfig", {}) or {}
        kwargs: Dict[str, Any] = {}

        network_mode = host.get("NetworkMode")
        if network_mode and network_mode != "default":
            kwargs["network_mode"] = network_mode

        if network_mode != "host":
            ports: Dict[str, Any] = {}
            for container_port, bindings in (host.get("PortBindings") or {}).items():
                mapped = []
                for b in bindings or []:
                    host_port = int(b["HostPort"]) if b.get("HostPort") else None
                    mapped.append((b["HostIp"], host_port) if b.get("HostIp") else host_port)
                if mapped:
                    ports[container_port] = mapped if len(mapped) > 1 else mapped[0]
            if ports:
                kwargs["ports"] = ports

        restart = host.get("RestartPolicy") or {}
        if restart.get("Name"):
            kwargs["restart_policy"] = {
                "Name": restart["Name"],
                "MaximumRetryCount": restart.get("MaximumRetryCount", 0),
            }

        if host.get("Binds"):
            kwargs["volumes"] = list(host["Binds"])

        env = list((old.attrs.get("Config", {}) or {}).get("Env") or [])
        try:
            image_env = set(
                (client.images.get(old.attrs["Image"]).attrs.get("Config", {}) or {}).get("Env")
                or []
            )
            kwargs["environment"] = [e for e in env if e not in image_env]
        except Exception as e:
            # Without the old image we cannot tell operator env from baked-in
            # env, and copying baked-in values would pin stale build metadata.
            logger.warning(f"Could not read old GUI image env, not carrying env over: {e}")

        return kwargs

    async def _update_gui_container(self, gui_image: str) -> bool:
        """Swap the GUI container on the GUI server to gui_image.

        Pull, then stop and set aside the old container, start the new one and
        wait for it to report healthy. If the new one fails, remove it and put
        the old one back. The version history is recorded only after a swap
        that actually happened.
        """
        import time

        import docker.errors

        backup_name = f"{GUI_CONTAINER_NAME}-previous"

        def _swap() -> Optional[str]:
            """Returns the deployed image reference, or None on failure."""
            client = self._gui_docker_client()
            image = client.images.pull(gui_image)
            repo_digests = image.attrs.get("RepoDigests") or []
            deployed_ref = repo_digests[0] if repo_digests else str(image.id)

            try:
                old = client.containers.get(GUI_CONTAINER_NAME)
            except docker.errors.NotFound:
                old = None

            if old is not None and old.attrs.get("Image") == image.id:
                logger.info(f"{GUI_CONTAINER_NAME} already runs {deployed_ref}")
                return deployed_ref

            run_kwargs = self._gui_run_kwargs(client, old)

            try:
                client.containers.get(backup_name).remove(force=True)
            except docker.errors.NotFound:
                pass

            if old is not None:
                old.stop(timeout=CONTAINER_STOP_GRACE_SECONDS)
                old.rename(backup_name)

            def _restore() -> None:
                if old is None:
                    return
                try:
                    old.rename(GUI_CONTAINER_NAME)
                    old.start()
                    logger.warning(f"Restored previous {GUI_CONTAINER_NAME} container")
                except Exception as e:
                    logger.error(f"Failed to restore previous {GUI_CONTAINER_NAME}: {e}")

            try:
                new = client.containers.run(
                    gui_image, name=GUI_CONTAINER_NAME, detach=True, **run_kwargs
                )
            except Exception as e:
                logger.error(f"Failed to start new {GUI_CONTAINER_NAME}: {e}")
                try:
                    client.containers.get(GUI_CONTAINER_NAME).remove(force=True)
                except Exception:
                    pass
                _restore()
                return None

            deadline = time.time() + GUI_HEALTH_TIMEOUT_SECONDS
            verdict = "timeout"
            while time.time() < deadline:
                new.reload()
                state = new.attrs.get("State", {}) or {}
                if state.get("Status") in ("exited", "dead"):
                    verdict = f"container {state.get('Status')}"
                    break
                health = (state.get("Health") or {}).get("Status")
                if health == "healthy" or (health is None and state.get("Status") == "running"):
                    verdict = "healthy"
                    break
                if health == "unhealthy":
                    verdict = "unhealthy"
                    break
                time.sleep(3)

            if verdict != "healthy":
                logger.error(f"New {GUI_CONTAINER_NAME} ({deployed_ref}) {verdict}; rolling back")
                try:
                    new.remove(force=True)
                except Exception as e:
                    logger.error(f"Failed to remove failed {GUI_CONTAINER_NAME}: {e}")
                _restore()
                return None

            if old is not None:
                try:
                    old.remove()
                except Exception as e:
                    logger.warning(f"Could not remove {backup_name}: {e}")
            logger.info(f"{GUI_CONTAINER_NAME} on {GUI_SERVER_ID} now runs {deployed_ref}")
            return deployed_ref

        try:
            deployed_ref = await asyncio.to_thread(_swap)
        except Exception as e:
            logger.error(f"GUI update on {GUI_SERVER_ID} failed: {e}")
            return False

        if not deployed_ref:
            return False
        await self._store_container_version("gui", deployed_ref)
        return True

    async def _update_nginx_container(
        self, gui_image: str, nginx_image: Optional[str] = None
    ) -> bool:
        """
        Update the GUI and optionally nginx containers with new images.

        Args:
            gui_image: New GUI image to deploy
            nginx_image: Optional new nginx image to deploy

        Returns:
            True if successful, False otherwise
        """
        try:
            success = True

            # Update GUI container on the GUI server (not the manager host)
            if gui_image:
                gui_image = gui_image.lower()
                logger.info(f"Updating GUI container on {GUI_SERVER_ID} to {gui_image}")
                if not await self._update_gui_container(gui_image):
                    return False

            # Update nginx container if specified
            if nginx_image:
                logger.info(f"Updating nginx container to {nginx_image}")
                # Store previous image for rollback capability
                await self._store_container_version("nginx", nginx_image)

                # Pull the nginx image
                pull_result = await asyncio.create_subprocess_exec(
                    "docker",
                    "pull",
                    nginx_image,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await pull_result.communicate()

                if pull_result.returncode != 0:
                    logger.error(f"Failed to pull nginx image: {stderr.decode()}")
                    success = False
                else:
                    # Update nginx container using docker-compose
                    compose_result = await asyncio.create_subprocess_exec(
                        *compose_cmd(
                            "-f",
                            "/opt/ciris/docker-compose.yml",
                            "up",
                            "-d",
                            "--no-deps",
                            "--force-recreate",
                            "nginx",
                        ),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        env={**os.environ, "NGINX_IMAGE": nginx_image},
                    )
                    stdout, stderr = await compose_result.communicate()

                    if compose_result.returncode != 0:
                        logger.error(f"Failed to update nginx container: {stderr.decode()}")
                        success = False

            if success:
                logger.info("Successfully updated container(s)")
            return success

        except Exception as e:
            logger.error(f"Error updating containers: {e}")
            return False

    async def _update_agent_metadata(self, agent_id: str, notification: UpdateNotification) -> None:
        """
        Update agent metadata with current image digests after successful deployment.

        Args:
            agent_id: Agent identifier
            notification: Update notification with new images
        """
        try:
            # Get the agent from registry
            if not self.manager:
                logger.warning("No manager instance available for metadata update")
                return

            agent_info = self.manager.agent_registry.get_agent(agent_id)
            if not agent_info:
                logger.warning(f"Agent {agent_id} not found in registry")
                return

            # Initialize metadata if needed
            if not hasattr(agent_info, "metadata"):
                agent_info.metadata = {}

            # Rotate image versions: current -> n-1 -> n-2
            if "current_images" not in agent_info.metadata:
                agent_info.metadata["current_images"] = {}
            if "previous_images" not in agent_info.metadata:
                agent_info.metadata["previous_images"] = {}

            # Move current to n-1, n-1 to n-2
            current_agent = agent_info.metadata["current_images"].get("agent")
            n1_agent = agent_info.metadata["previous_images"].get("n-1")

            if current_agent:
                # Move current to n-1
                agent_info.metadata["previous_images"]["n-1"] = current_agent

                if n1_agent:
                    # Move n-1 to n-2
                    agent_info.metadata["previous_images"]["n-2"] = n1_agent

            # Store the new current version
            if notification.agent_image:
                digest = await self.registry_client.resolve_image_digest(notification.agent_image)
                if digest:
                    agent_info.metadata["current_images"]["agent"] = digest
                    agent_info.metadata["current_images"]["agent_tag"] = notification.agent_image

            if notification.gui_image:
                digest = await self.registry_client.resolve_image_digest(notification.gui_image)
                if digest:
                    agent_info.metadata["current_images"]["gui"] = digest

            agent_info.metadata["last_updated"] = datetime.now(timezone.utc).isoformat()
            agent_info.metadata["version_history"] = agent_info.metadata.get("version_history", [])

            # Add to version history (keep last 10 deployments)
            agent_info.metadata["version_history"].append(
                {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "agent_image": notification.agent_image,
                    "deployment_id": self.current_deployment,
                }
            )
            agent_info.metadata["version_history"] = agent_info.metadata["version_history"][-10:]

            # Save the updated metadata
            self.manager.agent_registry._save_metadata()
            logger.info(
                f"Updated metadata for agent {agent_id}: "
                f"current={notification.agent_image}, n-1={current_agent}, n-2={n1_agent}"
            )

            # Schedule image cleanup to remove versions older than n-2
            task = asyncio.create_task(self._trigger_image_cleanup())
            self._background_tasks.add(task)
            task.add_done_callback(self._background_tasks.discard)

        except Exception as e:
            logger.error(f"Failed to update agent metadata: {e}")

    async def _trigger_image_cleanup(self) -> None:
        """Trigger Docker image cleanup to maintain only n-2 versions."""
        try:
            from ciris_manager.docker_image_cleanup import DockerImageCleanup

            # Clean up keeping n-2 versions
            cleanup = DockerImageCleanup(versions_to_keep=3)  # Current, n-1, n-2
            results = await cleanup.cleanup_images()

            if results:
                total_removed = sum(results.values())
                if total_removed > 0:
                    logger.info(f"Image cleanup removed {total_removed} old images")
        except Exception as e:
            # Don't fail deployment if cleanup fails
            logger.warning(f"Image cleanup failed (non-critical): {e}")

    @staticmethod
    def _container_versions_file(container_type: str) -> Path:
        """One versions file per infrastructure container, shared by store and rollback."""
        return Path(f"/tmp/ciris_manager_{container_type}_versions.json")

    async def _store_container_version(self, container_type: str, new_image: str) -> None:
        """
        Store container version history for rollback capability.

        Args:
            container_type: Type of container (gui, nginx, etc.)
            new_image: New image being deployed
        """
        try:
            # Store in a metadata file for infrastructure containers
            # Use /tmp for now as it's always writable
            metadata_file = self._container_versions_file(container_type)
            metadata_file.parent.mkdir(parents=True, exist_ok=True)

            versions = {}
            if metadata_file.exists():
                async with aiofiles.open(metadata_file, "r") as f:
                    content = await f.read()
                    versions = json.loads(content)

            # Rotate versions
            current = versions.get("current")
            if current and current != new_image:  # Only rotate if actually different
                # Move n-1 to n-2 first
                n1 = versions.get("n-1")
                if n1:
                    versions["n-2"] = n1
                # Then move current to n-1
                versions["n-1"] = current

            # Store new version
            versions["current"] = new_image
            versions["updated_at"] = datetime.now(timezone.utc).isoformat()

            async with aiofiles.open(metadata_file, "w") as f:
                await f.write(json.dumps(versions, indent=2))

            logger.info(f"Stored {container_type} version: {new_image}")

        except Exception as e:
            logger.error(f"Failed to store {container_type} version: {e}")

    async def _rollback_gui_container(self, target_version: str) -> bool:
        """
        Rollback GUI container to a previous version.

        Args:
            target_version: Version to rollback to (or "n-1" for previous)

        Returns:
            True if successful, False otherwise
        """
        try:
            # Get target image
            if target_version in ["n-1", "n-2"]:
                metadata_file = self._container_versions_file("gui")
                if metadata_file.exists():
                    async with aiofiles.open(metadata_file, "r") as f:
                        content = await f.read()
                        versions = json.loads(content)
                    target_image = versions.get(target_version)
                    if not target_image:
                        logger.error(f"No {target_version} version found for GUI")
                        return False
                else:
                    logger.error("No GUI version history found")
                    return False
            else:
                target_image = target_version

            logger.info(f"Rolling back GUI container on {GUI_SERVER_ID} to {target_image}")
            if not await self._update_gui_container(target_image):
                logger.error("Failed to rollback GUI")
                return False

            logger.info("GUI container rolled back successfully")
            return True

        except Exception as e:
            logger.error(f"Failed to rollback GUI container: {e}")
            return False

    async def _rollback_nginx_container(self, target_version: str) -> bool:
        """
        Rollback nginx container to a previous version.

        Args:
            target_version: Version to rollback to (or "n-1" for previous)

        Returns:
            True if successful, False otherwise
        """
        try:
            # Get target image
            if target_version in ["n-1", "n-2"]:
                metadata_file = self._container_versions_file("nginx")
                if metadata_file.exists():
                    async with aiofiles.open(metadata_file, "r") as f:
                        content = await f.read()
                        versions = json.loads(content)
                    target_image = versions.get(target_version)
                    if not target_image:
                        logger.error(f"No {target_version} version found for nginx")
                        return False
                else:
                    logger.error("No nginx version history found")
                    return False
            else:
                target_image = target_version

            logger.info(f"Rolling back nginx container to {target_image}")

            # Update using docker-compose
            compose_result = await asyncio.create_subprocess_exec(
                *compose_cmd(
                    "-f", "/opt/ciris/docker-compose.yml", "up", "-d", "--no-deps", "nginx"
                ),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "NGINX_IMAGE": target_image},
            )
            stdout, stderr = await compose_result.communicate()

            if compose_result.returncode != 0:
                logger.error(f"Failed to rollback nginx: {stderr.decode()}")
                return False

            # Regenerate nginx config after rollback
            if self.manager:
                await self.manager.update_nginx_config()

            logger.info("Nginx container rolled back successfully")
            return True

        except Exception as e:
            logger.error(f"Failed to rollback nginx container: {e}")
            return False

    # Wrapper methods for v2 API compatibility
    async def process_update_notification(self, notification: UpdateNotification) -> str:
        """
        Process an update notification (wrapper for stage_deployment).

        This is for v2 API compatibility.
        """
        # Get all agents for staging
        from ciris_manager.docker_discovery import DockerAgentDiscovery

        if self.manager:
            discovery = DockerAgentDiscovery(self.manager.agent_registry)
            agents = discovery.discover_agents()
        else:
            agents = []

        return await self.stage_deployment(notification, agents)

    async def cancel_deployment(self, deployment_id: str) -> bool:
        """
        Cancel a deployment.

        This is for v2 API compatibility. It used to delegate to
        `pause_deployment`, which left the task running under a "paused"
        status - a status no cancellation check treats as terminal, so
        DELETE /deployments/{id} went on updating agents exactly as the
        uncancellable canary in #24 did.
        """
        return await self.cancel_stuck_deployment(deployment_id, reason="Cancelled via API")

    async def launch_deployment(self, deployment_id: str) -> bool:
        """
        Launch a deployment (wrapper for launch_staged_deployment).

        This is for v2 API compatibility.
        """
        return await self.launch_staged_deployment(deployment_id)

    async def start_rollback(
        self,
        deployment_id: str,
        target_version: str,
        rollback_targets: Dict[str, Any],
        reason: str = "Manual rollback",
    ) -> None:
        """
        Start a rollback deployment.

        This is a simplified implementation for v2 API.
        """
        # For now, just log the rollback request
        logger.info(f"Rollback requested for {deployment_id}: {reason}")
        logger.info(f"Target version: {target_version}, targets: {rollback_targets}")

        # TODO: Implement actual rollback logic
        # This would involve:
        # 1. Creating a new deployment with rollback flag
        # 2. Setting target versions from version history
        # 3. Executing the rollback deployment
        pass

    # Note: Helper functions _format_changelog_for_agent, _get_risk_indicator,
    # and _build_version_reason have been moved to ciris_manager.deployment.helpers
