"""
Agent lifecycle management commands for CIRIS CLI.

This module provides commands for managing CIRIS agents including
creation, deletion, lifecycle operations, and monitoring.
"""

import os
import sys
from argparse import Namespace
from datetime import datetime
from typing import Dict, Any

from ciris_manager_sdk import APIError, AuthenticationError
from ciris_manager_client.protocols import (
    CommandContext,
    EXIT_SUCCESS,
    EXIT_ERROR,
    EXIT_AUTH_ERROR,
    EXIT_API_ERROR,
    EXIT_NOT_FOUND,
)
from ciris_manager_client.output import formatter


class AgentCommands:
    """Agent lifecycle management commands."""

    @staticmethod
    def list(ctx: CommandContext, args: Namespace) -> int:
        """
        List agents with optional filtering.

        Args:
            ctx: Command context
            args: Parsed arguments (server, deployment, status, format)

        Returns:
            Exit code
        """
        try:
            if not ctx.quiet:
                print("Fetching agents...", file=sys.stderr)

            # Get all agents
            agents = ctx.client.list_agents()

            # Apply filters if provided
            if hasattr(args, "server") and args.server:
                agents = [a for a in agents if a.get("server_id") == args.server]

            if hasattr(args, "deployment") and args.deployment:
                agents = [a for a in agents if a.get("deployment") == args.deployment]

            if hasattr(args, "status") and args.status:
                agents = [a for a in agents if a.get("status") == args.status]

            if not agents:
                if not ctx.quiet:
                    print("No agents found")
                return EXIT_SUCCESS

            # Define columns for table view
            columns = [
                "agent_id",
                "agent_name",
                "status",
                "health",
                "cognitive_state",
                "version",
                "server_id",
            ]

            # Format and print output
            output = formatter.format_output(agents, ctx.output_format, columns)
            print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error listing agents: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def get(ctx: CommandContext, args: Namespace) -> int:
        """
        Get detailed agent information.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, occurrence_id, server_id, format)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            if not ctx.quiet:
                print(f"Fetching agent '{agent_id}'...", file=sys.stderr)

            agent = ctx.client.get_agent(agent_id, occurrence_id=occurrence_id, server_id=server_id)

            # Format and print output
            output = formatter.format_output(agent, ctx.output_format)
            print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error getting agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def create(ctx: CommandContext, args: Namespace) -> int:
        """
        Create a new agent.

        Args:
            ctx: Command context
            args: Parsed arguments (name, template, env, env_file, server, etc.)

        Returns:
            Exit code
        """
        try:
            # Build environment dict from --env-file if provided
            environment = {}
            file_server_id = None

            if hasattr(args, "env_file") and args.env_file:
                import json

                try:
                    with open(args.env_file, "r") as f:
                        file_data = json.load(f)
                        if "environment" in file_data:
                            environment = file_data["environment"].copy()
                        if "server_id" in file_data:
                            file_server_id = file_data["server_id"]
                except FileNotFoundError:
                    print(f"Error: Environment file not found: {args.env_file}", file=sys.stderr)
                    return EXIT_ERROR
                except json.JSONDecodeError as e:
                    print(f"Error: Invalid JSON in environment file: {e}", file=sys.stderr)
                    return EXIT_ERROR

            # Override with --env arguments (these take precedence)
            if hasattr(args, "env") and args.env:
                for env_var in args.env:
                    if "=" in env_var:
                        key, value = env_var.split("=", 1)
                        environment[key] = value
                    else:
                        print(
                            f"Warning: Skipping invalid environment variable: {env_var}",
                            file=sys.stderr,
                        )

            # Build create arguments
            create_args: Dict[str, Any] = {
                "name": args.name,
                "template": getattr(args, "template", "basic"),
                "environment": environment,
            }

            # Add optional arguments
            # Command-line --server takes precedence over file server_id
            if hasattr(args, "server") and args.server:
                create_args["server_id"] = args.server
            elif file_server_id:
                create_args["server_id"] = file_server_id

            if hasattr(args, "use_mock_llm") and args.use_mock_llm:
                create_args["use_mock_llm"] = args.use_mock_llm

            if hasattr(args, "enable_discord") and args.enable_discord:
                create_args["enable_discord"] = args.enable_discord

            if hasattr(args, "billing_enabled") and args.billing_enabled:
                create_args["billing_enabled"] = args.billing_enabled

            if hasattr(args, "billing_api_key") and args.billing_api_key:
                create_args["billing_api_key"] = args.billing_api_key

            if hasattr(args, "occurrence_id") and args.occurrence_id:
                create_args["agent_occurrence_id"] = args.occurrence_id

            if not ctx.quiet:
                print(f"Creating agent '{args.name}'...")

            result = ctx.client.create_agent(**create_args)

            if not ctx.quiet:
                print(f"Agent created successfully: {result.get('agent_id')}")

            # Format and print full result
            output = formatter.format_output(result, ctx.output_format)
            print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error creating agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def delete(ctx: CommandContext, args: Namespace) -> int:
        """
        Delete an agent.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, force)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            force = getattr(args, "force", False)

            # Get agent details for confirmation prompt
            if not force:
                try:
                    agent = ctx.client.get_agent(agent_id)
                    print(
                        f"About to delete agent: {agent.get('agent_id')} "
                        f"({agent.get('agent_name', 'Unknown')})"
                    )
                    print(f"Status: {agent.get('status', 'Unknown')}")

                    confirm = input("Are you sure? [y/N]: ")
                    if confirm.lower() != "y":
                        print("Cancelled.")
                        return EXIT_SUCCESS
                except APIError as e:
                    if e.status_code == 404:
                        print(f"Agent '{agent_id}' not found", file=sys.stderr)
                        return EXIT_NOT_FOUND
                    raise

            if not ctx.quiet:
                print(f"Deleting agent '{agent_id}'...")

            result = ctx.client.delete_agent(agent_id)

            if not ctx.quiet:
                print(f"Agent '{agent_id}' deleted successfully")

            # Print result details
            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error deleting agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def start(ctx: CommandContext, args: Namespace) -> int:
        """
        Start an agent.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            if not ctx.quiet:
                print(f"Starting agent '{agent_id}'...", file=sys.stderr)

            result = ctx.client.start_agent(
                agent_id, occurrence_id=occurrence_id, server_id=server_id
            )

            if not ctx.quiet:
                print(f"Agent '{agent_id}' started successfully")

            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error starting agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def stop(ctx: CommandContext, args: Namespace) -> int:
        """
        Stop an agent.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            if not ctx.quiet:
                print(f"Stopping agent '{agent_id}'...", file=sys.stderr)

            result = ctx.client.stop_agent(
                agent_id, occurrence_id=occurrence_id, server_id=server_id
            )

            if not ctx.quiet:
                print(f"Agent '{agent_id}' stopped successfully")

            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error stopping agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def restart(ctx: CommandContext, args: Namespace) -> int:
        """
        Restart an agent.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            if not ctx.quiet:
                print(f"Restarting agent '{agent_id}'...", file=sys.stderr)

            result = ctx.client.restart_agent(
                agent_id, occurrence_id=occurrence_id, server_id=server_id
            )

            if not ctx.quiet:
                print(f"Agent '{agent_id}' restarted successfully")

            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error restarting agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def shutdown(ctx: CommandContext, args: Namespace) -> int:
        """
        Gracefully shutdown an agent.

        Note: This command sends a shutdown request to the agent, which is
        different from 'stop' which forcefully stops the container.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, message)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            message = getattr(args, "message", "")

            if not ctx.quiet:
                print(f"Sending shutdown request to agent '{agent_id}'...")

            # Get agent info to construct API endpoint
            agent = ctx.client.get_agent(agent_id)
            port = agent.get("api_port")

            if not port:
                print(
                    f"Error: Agent '{agent_id}' does not have an API port assigned",
                    file=sys.stderr,
                )
                return EXIT_ERROR

            # Make direct request to agent's shutdown endpoint
            # Note: The SDK doesn't have a shutdown method, so we construct the request manually
            base_url = ctx.client.base_url
            url = f"{base_url}/api/{agent_id}/v1/system/shutdown"

            import requests

            headers = {}
            if ctx.client.token:
                headers["Authorization"] = f"Bearer {ctx.client.token}"

            payload = {}
            if message:
                payload["message"] = message

            response = requests.post(url, json=payload, headers=headers)

            if response.status_code == 401:
                raise AuthenticationError("Authentication failed")
            elif response.status_code == 404:
                print(f"Agent '{agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            elif response.status_code >= 400:
                try:
                    error_data = response.json()
                    error_msg = error_data.get("detail", f"API error: {response.status_code}")
                except Exception:
                    error_msg = f"API error: {response.status_code}"
                raise APIError(error_msg, response.status_code)

            result = response.json()

            if not ctx.quiet:
                print(f"Shutdown request sent to agent '{agent_id}'")

            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error sending shutdown request: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def logs(ctx: CommandContext, args: Namespace) -> int:
        """
        View agent logs.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, lines, follow, source, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            lines = getattr(args, "lines", 100)
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)
            source = getattr(args, "source", "all")

            # Note: --follow is not implemented yet
            if hasattr(args, "follow") and args.follow:
                print(
                    "Warning: --follow option not yet implemented. Showing last logs only.",
                    file=sys.stderr,
                )

            if not ctx.quiet:
                print(f"Fetching logs for agent '{agent_id}'...", file=sys.stderr)

            logs = ctx.client.get_agent_logs(
                agent_id,
                lines=lines,
                occurrence_id=occurrence_id,
                server_id=server_id,
                source=source,
            )

            # Print logs directly (not formatted as JSON/YAML)
            print(logs)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error fetching logs: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def deploy(ctx: CommandContext, args: Namespace) -> int:
        """
        Deploy a specific version to an agent.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, version, message, strategy)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            version = args.version
            message = getattr(args, "message", "CLI deployment")
            strategy = getattr(args, "strategy", "docker")

            # Construct the full image name
            if version == "latest":
                agent_image = "ghcr.io/cirisai/ciris-agent:latest"
            else:
                # Remove 'v' prefix if present
                clean_version = version[1:] if version.startswith("v") else version
                agent_image = f"ghcr.io/cirisai/ciris-agent:{clean_version}"

            if not ctx.quiet:
                print(f"Deploying {agent_image} to agent '{agent_id}'...", file=sys.stderr)
                print(f"Strategy: {strategy}")
                print(f"Message: {message}")

            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            result = ctx.client.deploy_single_agent(
                agent_id=agent_id,
                agent_image=agent_image,
                message=message,
                strategy=strategy,
                metadata={"source": "cli"},
                occurrence_id=occurrence_id,
                server_id=server_id,
                accept_store_deletion=getattr(args, "accept_store_deletion", False),
                fresh_data=getattr(args, "fresh_data", False),
            )

            if not ctx.quiet:
                print("\nDeployment started successfully!")
                print(f"Deployment ID: {result.get('deployment_id')}")
                print(f"Status: {result.get('status')}")

            if ctx.verbose:
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error deploying to agent: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def versions(ctx: CommandContext, args: Namespace) -> int:
        """
        Show agent version information.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id - optional)

        Returns:
            Exit code
        """
        try:
            agent_id = getattr(args, "agent_id", None)

            if agent_id:
                # Show version for specific agent
                if not ctx.quiet:
                    print(f"Fetching version info for agent '{agent_id}'...", file=sys.stderr)

                agent = ctx.client.get_agent(agent_id)

                # Extract version-related fields
                version_info = {
                    "agent_id": agent.get("agent_id"),
                    "agent_name": agent.get("agent_name"),
                    "version": agent.get("version"),
                    "codename": agent.get("codename"),
                    "code_hash": agent.get("code_hash"),
                    "image": agent.get("image"),
                    "status": agent.get("status"),
                    "update_available": agent.get("update_available", False),
                }

                output = formatter.format_output(version_info, ctx.output_format)
                print(output)
            else:
                # Show version for all agents
                if not ctx.quiet:
                    print("Fetching version info for all agents...", file=sys.stderr)

                agents = ctx.client.list_agents()

                # Extract version-related fields from all agents
                version_list = []
                for agent in agents:
                    version_list.append(
                        {
                            "agent_id": agent.get("agent_id"),
                            "agent_name": agent.get("agent_name"),
                            "version": agent.get("version"),
                            "codename": agent.get("codename"),
                            "status": agent.get("status"),
                            "update_available": agent.get("update_available", False),
                        }
                    )

                if not version_list:
                    if not ctx.quiet:
                        print("No agents found")
                    return EXIT_SUCCESS

                # Define columns for table view
                columns = [
                    "agent_id",
                    "agent_name",
                    "version",
                    "codename",
                    "status",
                    "update_available",
                ]

                output = formatter.format_output(version_list, ctx.output_format, columns)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404 and agent_id:
                print(f"Agent '{agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error fetching version info: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def maintenance(ctx: CommandContext, args: Namespace) -> int:
        """
        Get or set maintenance mode for an agent.

        When maintenance mode is enabled:
        - Container manager will not automatically restart the agent
        - Deployments will skip this agent

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, enable, disable, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            enable = getattr(args, "enable", False)
            disable = getattr(args, "disable", False)
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            # If neither --enable nor --disable, just show current status
            if not enable and not disable:
                if not ctx.quiet:
                    print(f"Fetching maintenance status for agent '{agent_id}'...", file=sys.stderr)

                result = ctx.client.get_maintenance_status(
                    agent_id, occurrence_id=occurrence_id, server_id=server_id
                )

                # Format output
                status = result.get("maintenance_mode", "unknown")
                do_not_autostart = result.get("do_not_autostart", False)

                if ctx.output_format == "table":
                    print(f"Agent: {agent_id}")
                    print(f"Maintenance Mode: {status}")
                    print(f"do_not_autostart: {do_not_autostart}")
                else:
                    output = formatter.format_output(result, ctx.output_format)
                    print(output)

                return EXIT_SUCCESS

            # Set maintenance mode
            enable_value = enable if enable else not disable

            if not ctx.quiet:
                action = "Enabling" if enable_value else "Disabling"
                print(f"{action} maintenance mode for agent '{agent_id}'...")

            result = ctx.client.set_maintenance_mode(
                agent_id,
                enable=enable_value,
                occurrence_id=occurrence_id,
                server_id=server_id,
            )

            if not ctx.quiet:
                status = "enabled" if enable_value else "disabled"
                print(f"Maintenance mode {status} for agent '{agent_id}'")

            if ctx.verbose or ctx.output_format != "table":
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error managing maintenance mode: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def pull_logs(ctx: CommandContext, args: Namespace) -> int:
        """
        Pull log files from all agents.

        Downloads latest.log and incidents_latest.log from each running agent
        and saves them to a local directory.

        Args:
            ctx: Command context
            args: Parsed arguments (output_dir, agent_id, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            # Determine output directory
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            base_dir = getattr(args, "output_dir", None) or f"/tmp/agent_logs_{timestamp}"

            # Get list of agents to pull logs from
            target_agent_id = getattr(args, "agent_id", None)
            target_occurrence_id = getattr(args, "occurrence_id", None)
            target_server_id = getattr(args, "server_id", None)

            if target_agent_id:
                # Single agent mode - use provided occurrence_id and server_id
                agents = [
                    ctx.client.get_agent(
                        target_agent_id,
                        occurrence_id=target_occurrence_id,
                        server_id=target_server_id,
                    )
                ]
                if not ctx.quiet:
                    print(f"Pulling logs for agent: {target_agent_id}")
            else:
                # All agents mode
                agents = ctx.client.list_agents()
                if not ctx.quiet:
                    print(f"Found {len(agents)} agents")

            # Filter to only running agents
            running_agents = [a for a in agents if a.get("status") == "running"]
            if not running_agents:
                print("No running agents found", file=sys.stderr)
                return EXIT_SUCCESS

            if not ctx.quiet:
                print(f"Pulling logs from {len(running_agents)} running agents...")
                print(f"Output directory: {base_dir}")

            # Create base directory
            os.makedirs(base_dir, exist_ok=True)

            success_count = 0
            error_count = 0

            for agent in running_agents:
                agent_id = agent.get("agent_id")
                server_id = agent.get("server_id", "main")
                occurrence_id = agent.get("occurrence_id")

                # Build unique directory name
                if occurrence_id:
                    dir_name = f"{agent_id}_{occurrence_id}_{server_id}"
                else:
                    dir_name = f"{agent_id}_{server_id}"

                agent_dir = os.path.join(base_dir, dir_name)
                os.makedirs(agent_dir, exist_ok=True)

                if not ctx.quiet:
                    print(f"  Fetching logs for {agent_id} ({server_id})...", end=" ")

                # Fetch both log files
                files_saved = 0
                for filename in ["latest.log", "incidents_latest.log"]:
                    try:
                        content = ctx.client.get_agent_log_file(
                            agent_id,
                            filename=filename,
                            occurrence_id=occurrence_id,
                            server_id=server_id,
                        )

                        # Save to file
                        filepath = os.path.join(agent_dir, filename)
                        with open(filepath, "w") as f:
                            f.write(content)
                        files_saved += 1

                    except APIError as e:
                        if ctx.verbose:
                            print(
                                f"\n    Warning: Could not fetch {filename}: {e}", file=sys.stderr
                            )
                    except Exception as e:
                        if ctx.verbose:
                            print(f"\n    Warning: Error fetching {filename}: {e}", file=sys.stderr)

                if files_saved > 0:
                    success_count += 1
                    if not ctx.quiet:
                        print(f"saved {files_saved} file(s)")
                else:
                    error_count += 1
                    if not ctx.quiet:
                        print("failed")

            # Summary
            if not ctx.quiet:
                print(f"\nCompleted: {success_count} agents succeeded, {error_count} failed")
                print(f"Logs saved to: {base_dir}")

            return EXIT_SUCCESS if error_count == 0 else EXIT_ERROR

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error pulling logs: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR

    @staticmethod
    def access(ctx: CommandContext, args: Namespace) -> int:
        """
        Get access details for an agent including service token and database info.

        Returns connection details needed to interact with the agent directly.

        Args:
            ctx: Command context
            args: Parsed arguments (agent_id, occurrence_id, server_id)

        Returns:
            Exit code
        """
        try:
            agent_id = args.agent_id
            occurrence_id = getattr(args, "occurrence_id", None)
            server_id = getattr(args, "server_id", None)

            if not ctx.quiet:
                print(f"Fetching access details for agent '{agent_id}'...", file=sys.stderr)

            result = ctx.client.get_agent_access(
                agent_id, occurrence_id=occurrence_id, server_id=server_id
            )

            # For table format, show a nice summary
            if ctx.output_format == "table":
                print(f"\nAgent: {result.get('agent_id')}")
                print(f"Registry Key: {result.get('registry_key')}")
                print(f"Server: {result.get('server_id')}")
                if result.get("occurrence_id"):
                    print(f"Occurrence: {result.get('occurrence_id')}")
                print(f"Container: {result.get('container_name')}")
                print(f"Port: {result.get('port')}")
                print(f"\nAPI Endpoint: {result.get('api_endpoint')}")

                # Service token
                token = result.get("service_token")
                if token and token not in ("[decryption failed]", None):
                    print(f"\nService Token: {token}")
                elif token == "[decryption failed]":
                    print("\nService Token: [decryption failed]")
                else:
                    print("\nService Token: [not set]")

                # Database info
                db = result.get("database", {})
                print("\nDatabase:")
                if db.get("error"):
                    print(f"  Error: {db.get('error')}")
                elif db.get("type") == "postgresql":
                    print("  Type: PostgreSQL")
                    if db.get("env_var"):
                        print(f"  Env Var: {db.get('env_var')}")
                    print(f"  URL: {db.get('url')}")
                elif db.get("type") == "sqlite":
                    print("  Type: SQLite")
                    print(f"  Host Path: {db.get('path')}")
                    print(f"  Container Path: {db.get('container_path')}")
                elif db.get("type") == "database":
                    print(f"  Type: {db.get('type')}")
                    if db.get("env_var"):
                        print(f"  Env Var: {db.get('env_var')}")
                    print(f"  URL: {db.get('url')}")
                else:
                    print("  Type: Unknown")

                # Server info
                server = result.get("server")
                if server:
                    print("\nServer:")
                    print(f"  Hostname: {server.get('hostname')}")
                    print(f"  VPC IP: {server.get('vpc_ip')}")

                # SSH access info
                ssh = result.get("ssh")
                if ssh:
                    print("\nSSH Access:")
                    print(f"  Command: {ssh.get('command')}")
                    print(f"  IP: {ssh.get('ip')}")

                # Environment variables
                env = result.get("environment")
                if env:
                    print("\nEnvironment Variables:")
                    # Sort keys for consistent output
                    for key in sorted(env.keys()):
                        value = env[key]
                        # Truncate long values
                        if len(str(value)) > 80:
                            value = str(value)[:77] + "..."
                        print(f"  {key}={value}")
            else:
                # JSON/YAML format
                output = formatter.format_output(result, ctx.output_format)
                print(output)

            return EXIT_SUCCESS

        except AuthenticationError as e:
            print(f"Authentication error: {e}", file=sys.stderr)
            return EXIT_AUTH_ERROR
        except APIError as e:
            if e.status_code == 404:
                print(f"Agent '{args.agent_id}' not found", file=sys.stderr)
                return EXIT_NOT_FOUND
            print(f"API error: {e}", file=sys.stderr)
            return EXIT_API_ERROR
        except Exception as e:
            print(f"Error fetching access details: {e}", file=sys.stderr)
            if ctx.verbose:
                import traceback

                traceback.print_exc()
            return EXIT_ERROR
