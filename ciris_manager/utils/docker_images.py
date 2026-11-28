"""Docker image helpers shared by the deployment paths."""

from typing import Any

# Same rotation the compose generator writes for agents. Containers created
# through the Docker API get no log options unless given these, and their
# json-file logs then grow without bound (main's disk filled on 2026-11-28).
LOG_MAX_SIZE = "10m"
LOG_MAX_FILE = "3"


def rotated_log_config() -> Any:
    """LogConfig for containers.create/run: json-file, size-capped."""
    from docker.types import LogConfig

    return LogConfig(
        type=LogConfig.types.JSON,
        config={"max-size": LOG_MAX_SIZE, "max-file": LOG_MAX_FILE},
    )


def pull_image(client: Any, reference: str) -> Any:
    """Pull reference and return the Image, raising if the pull failed.

    docker-py's images.pull() discards the progress stream, including any
    error in it, and then returns whatever the tag already points to locally.
    A pull that fails for lack of disk therefore "succeeds" with the old image.
    """
    from docker.utils import parse_repository_tag

    repository, tag = parse_repository_tag(reference)
    tag = tag or "latest"
    for event in client.api.pull(repository, tag=tag, stream=True, decode=True):
        if isinstance(event, dict) and event.get("error"):
            raise RuntimeError(f"Pull of {reference} failed: {event['error']}")
    sep = "@" if tag.startswith("sha256:") else ":"
    return client.images.get(f"{repository}{sep}{tag}")
