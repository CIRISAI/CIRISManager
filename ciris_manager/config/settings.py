"""
Configuration settings for CIRISManager.
"""

from pathlib import Path
from typing import Optional, List, Literal
from pydantic import BaseModel, Field, field_validator


class WatchdogConfig(BaseModel):
    """Watchdog configuration."""

    check_interval: int = Field(default=30, description="Seconds between checks")
    crash_threshold: int = Field(default=3, description="Number of crashes to trigger intervention")
    crash_window: int = Field(default=300, description="Time window in seconds to count crashes")


class UpdateConfig(BaseModel):
    """Update checking configuration."""

    check_interval: int = Field(default=300, description="Seconds between update checks")
    auto_notify: bool = Field(default=True, description="Automatically notify agents of updates")


class ContainerConfig(BaseModel):
    """Container management configuration."""

    interval: int = Field(default=60, description="Seconds between health checks (no auto-updates)")
    pull_images: bool = Field(
        default=False, description="DEPRECATED - Image pulls only via deployments"
    )


class PortConfig(BaseModel):
    """Port allocation configuration."""

    start: int = Field(default=8080, description="Start of port range")
    end: int = Field(default=8200, description="End of port range")
    reserved: List[int] = Field(
        default=[8888, 3000, 80, 443], description="Ports to never allocate"
    )


class DockerConfig(BaseModel):
    """Docker configuration."""

    compose_file: str = Field(
        default="/home/ciris/CIRISAgent/deployment/docker-compose.yml",
        description="Path to docker-compose.yml",
    )
    registry: str = Field(default="ghcr.io/cirisai", description="Docker registry for images")
    image: str = Field(default="ciris-agent:latest", description="Default agent image")


class ManagerConfig(BaseModel):
    """Manager API configuration."""

    port: int = Field(default=8888, description="API port")
    socket: Optional[str] = Field(
        default="/var/run/ciris-manager.sock", description="Unix socket path"
    )
    host: str = Field(default="0.0.0.0", description="API host")
    agents_directory: str = Field(
        default="/etc/ciris-manager/agents", description="Directory for agent configurations"
    )
    templates_directory: str = Field(
        default="/home/ciris/CIRISAgent/ciris_templates",
        description="Directory containing agent templates",
    )
    manifest_path: str = Field(
        default="/etc/ciris-manager/pre-approved-templates.json",
        description="Path to pre-approved templates manifest",
    )


class NginxConfig(BaseModel):
    """Nginx configuration."""

    enabled: bool = Field(default=True, description="Whether nginx integration is enabled")
    config_dir: str = Field(
        default="/home/ciris/nginx", description="Directory for nginx configuration files"
    )
    container_name: str = Field(
        default="ciris-nginx", description="Name of the nginx Docker container"
    )


class AuthConfig(BaseModel):
    """Authentication configuration."""

    mode: Literal["development", "production"] = Field(
        default="production",
        description=(
            "Authentication mode - 'development' disables auth, 'production' requires OAuth"
        ),
    )


class ServerConfig(BaseModel):
    """Configuration for a remote agent host server."""

    server_id: str = Field(description="Unique identifier for the server (e.g., 'main', 'scout')")
    hostname: str = Field(description="Public hostname (e.g., 'scout.ciris.ai')")
    is_local: bool = Field(default=False, description="Whether this is the local server")
    vpc_ip: Optional[str] = Field(
        default=None, description="VPC private IP for Docker API access (e.g., '10.2.96.4')"
    )
    docker_host: Optional[str] = Field(
        default=None,
        description="Docker API endpoint (e.g., 'tcp://10.2.96.4:2376' or None for local socket)",
    )
    tls_ca: Optional[str] = Field(
        default=None, description="Path to TLS CA certificate for Docker API"
    )
    tls_cert: Optional[str] = Field(
        default=None, description="Path to TLS client certificate for Docker API"
    )
    tls_key: Optional[str] = Field(
        default=None, description="Path to TLS client key for Docker API"
    )
    web_client_origin: Optional[str] = Field(
        default=None,
        description=(
            "Origin of the web client for this host's agents (e.g. "
            "'https://scout.ciris.ai'). An agent accepts only a same-origin path "
            "as its OAuth return, so the client sends a path; this host's nginx "
            "forwards /oauth-complete.html and /oauth/* to this origin."
        ),
    )

    manager_hostname: Optional[str] = Field(
        default=None,
        description=(
            "Main server only: a hostname of the manager's own (e.g. "
            "'manager.ciris-services-1.ai'). nginx serves everything under "
            "/manager/ on it and nothing else, so the manager API does not depend "
            "on the web GUI's hostname. Its certificate must already exist at "
            "/etc/letsencrypt/live/<manager_hostname>/ on that server."
        ),
    )

    @field_validator("manager_hostname")
    @classmethod
    def _plain_hostname(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        import re

        # The value is written into nginx.conf and a certificate path.
        if not re.fullmatch(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", v):
            raise ValueError(
                "manager_hostname must be a plain lowercase hostname, "
                "e.g. manager.ciris-services-1.ai"
            )
        return v

    @field_validator("web_client_origin")
    @classmethod
    def _bare_https_origin(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        from urllib.parse import urlsplit

        parts = urlsplit(v)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path not in ("", "/")
            or parts.query
            or parts.fragment
            or parts.username
            or any(c in v for c in " ;{}$\"'\\")
        ):
            raise ValueError(
                "web_client_origin must be a bare https origin, e.g. https://scout.ciris.ai"
            )
        return f"https://{parts.netloc}"


class CIRISManagerConfig(BaseModel):
    """Complete CIRISManager configuration."""

    manager: ManagerConfig = Field(default_factory=ManagerConfig)
    docker: DockerConfig = Field(default_factory=DockerConfig)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)
    ports: PortConfig = Field(default_factory=PortConfig)
    nginx: NginxConfig = Field(default_factory=NginxConfig)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    updates: UpdateConfig = Field(default_factory=UpdateConfig)
    container_management: ContainerConfig = Field(default_factory=ContainerConfig)
    servers: List[ServerConfig] = Field(
        default_factory=lambda: [
            ServerConfig(
                server_id="main",
                hostname="agents.ciris.ai",
                is_local=True,
                vpc_ip=None,
                docker_host=None,  # Use local socket
            ),
            # Example remote server (uncomment and configure to enable):
            # ServerConfig(
            #     server_id="scout",
            #     hostname="scoutapi.ciris.ai",
            #     is_local=False,
            #     vpc_ip="10.2.96.4",
            #     docker_host="tcp://10.2.96.4:2376",
            #     tls_ca="/etc/ciris-manager/docker-certs/scoutapi.ciris.ai/ca.pem",
            #     tls_cert="/etc/ciris-manager/docker-certs/scoutapi.ciris.ai/client-cert.pem",
            #     tls_key="/etc/ciris-manager/docker-certs/scoutapi.ciris.ai/client-key.pem",
            # ),
        ],
        description="List of agent host servers (main + remote servers)",
    )

    @classmethod
    def from_file(cls, path: str) -> "CIRISManagerConfig":
        """Load configuration from YAML file."""
        import yaml

        config_path = Path(path)
        if not config_path.exists():
            # Return default config
            return cls()

        with open(config_path) as f:
            data = yaml.safe_load(f)

        return cls(**data)

    def save(self, path: str) -> None:
        """Save configuration to YAML file."""
        import yaml

        config_path = Path(path)
        config_path.parent.mkdir(parents=True, exist_ok=True)

        with open(config_path, "w") as f:
            yaml.dump(self.model_dump(), f, default_flow_style=False)
