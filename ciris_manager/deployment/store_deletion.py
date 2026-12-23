"""
The gate on releases that delete an agent's store.

Agent 3.0 (ciris-server 0.6, persist v62) deletes a 2.x store at its first
start: the SQLite file, or on Postgres the schemas persist owns. Nothing is
migrated and the manager's rollback only swaps the image, so the data is gone
for good. Occurrences of one agent share one database, so the first occurrence
to start 3.0 drops the schemas the others are still running on.

The rule: such an upgrade happens one agent at a time, by name, with the
operator saying so, and with the agent's other occurrences stopped. A staged
or canary rollout never performs it.
"""

import re
from typing import Any, Dict, Iterable, List, Optional

#: The first major version whose first start deletes an older store.
STORE_DELETING_MAJOR = 3

#: Set by the single-agent deploy route when the operator passed
#: --accept-store-deletion. Stripped from every other source of metadata.
ACCEPT_KEY = "accept_store_deletion"

#: Set by the same route for --fresh-data; it means nothing without ACCEPT_KEY.
FRESH_DATA_KEY = "fresh_data"

DATA_PATH = "/app/data"
IDENTITY_PATH = "/app/identity"

_VERSION = re.compile(r"^v?(\d+)\.\d+")


def major_of(version: Optional[str]) -> Optional[int]:
    """The major version of '2.18.0-stable', 'v3.0.0' or an image reference; None when it has none."""
    if not version:
        return None
    text = version.strip()
    # An image reference: take the tag. A digest or a bare name has no version.
    if "/" in text or "@" in text:
        if "@" in text:
            return None
        name = text.rsplit("/", 1)[-1]
        if ":" not in name:
            return None
        text = name.rsplit(":", 1)[-1]
    match = _VERSION.match(text)
    return int(match.group(1)) if match else None


def target_major(notification_version: Optional[str], agent_image: Optional[str]) -> Optional[int]:
    """The major version an update installs: the stated version, else the image tag."""
    stated = major_of(notification_version)
    return stated if stated is not None else major_of(agent_image)


def deletes_store(
    current_version: Optional[str],
    notification_version: Optional[str],
    agent_image: Optional[str],
) -> bool:
    """
    Whether installing this image on this agent may delete its store.

    Unknown counts as yes: an agent that did not report its version, or an image
    named by `latest` or a digest, may be exactly this upgrade. An agent already
    on the new edition has nothing left to delete.
    """
    current = major_of(current_version)
    if current is not None and current >= STORE_DELETING_MAJOR:
        return False
    target = target_major(notification_version, agent_image)
    if target is None:
        return True
    return target >= STORE_DELETING_MAJOR


def accepted(metadata: Optional[Dict[str, Any]]) -> bool:
    """Only the single-agent route's own flag counts, and only as a literal True."""
    if not metadata:
        return False
    return metadata.get("single_agent_deployment") is True and metadata.get(ACCEPT_KEY) is True


def without_acceptance(metadata: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Metadata from outside the manager (CD, a request body) cannot carry the acceptance."""
    return {k: v for k, v in (metadata or {}).items() if k not in (ACCEPT_KEY, FRESH_DATA_KEY)}


def fresh_data(metadata: Optional[Dict[str, Any]]) -> bool:
    """Whether the operator asked for empty data and identity folders with this upgrade."""
    return accepted(metadata) and (metadata or {}).get(FRESH_DATA_KEY) is True


def with_fresh_data(
    binds: Optional[Iterable[str]],
    env: Iterable[str],
    container_name: str,
    stamp: str,
    identity_dir: str,
) -> List[str]:
    """
    The container's binds with a new, empty named volume at /app/data and
    `identity_dir`, an empty directory on the agent's host, at /app/identity.

    Agent 3.x started on a 2.x data folder deletes the store but keeps the old
    accounts. The old ROOT then closes the claim, no claim PIN is written, and
    the agent never runs (rehearsed 2026-12-23 on a copy of datum). The agent
    team advises against keeping the node keys too: under a new owner a kept key
    has read as unowned. What was mounted is only unmounted, never touched.

    Raises ValueError when a new folder would not give the agent an empty store.
    """
    for entry in env:
        key, _, value = entry.partition("=")
        if key.endswith(("DATABASE_URL", "DB_URL")) and value.startswith("postgres"):
            raise ValueError(f"{container_name} keeps its store in Postgres, not in {DATA_PATH}")
    result = []
    replaced = False
    for bind in binds or []:
        parts = bind.split(":")
        if len(parts) >= 2 and parts[1] == DATA_PATH:
            result.append(f"{container_name}-data-{stamp}:{DATA_PATH}:rw")
            replaced = True
        elif len(parts) >= 2 and parts[1] == IDENTITY_PATH:
            continue
        else:
            result.append(bind)
    if not replaced:
        raise ValueError(f"{container_name} has nothing mounted at {DATA_PATH}")
    return result + [f"{identity_dir}:{IDENTITY_PATH}"]


def running_siblings(agent: Any, agents: Iterable[Any]) -> List[str]:
    """Other running occurrences of the same agent, as 'server/occurrence' labels."""
    siblings = []
    for other in agents:
        if other.agent_id != agent.agent_id:
            continue
        same = (other.occurrence_id or None) == (agent.occurrence_id or None) and (
            other.server_id == agent.server_id
        )
        if same or other.status != "running":
            continue
        siblings.append(f"{other.server_id}/{other.occurrence_id or 'default'}")
    return sorted(siblings)


def refusal(
    agent: Any,
    notification_version: Optional[str],
    agent_image: Optional[str],
    metadata: Optional[Dict[str, Any]],
    all_agents: Optional[Iterable[Any]],
) -> Optional[str]:
    """
    Why this update must not run, or None when it may.

    `all_agents` None means the other occurrences could not be listed; that
    refuses too, because a running one would lose its database.
    """
    if not deletes_store(agent.version, notification_version, agent_image):
        return None

    target = target_major(notification_version, agent_image)
    what = (
        f"version {STORE_DELETING_MAJOR}.0 or later deletes the agent's existing store at first start"
        if target is not None
        else "the image has no version tag, so it may be a release that deletes the agent's store"
    )
    current = agent.version or "an unknown version"
    if not accepted(metadata):
        return (
            f"{agent.agent_id} runs {current}; {what}. Nothing is migrated and a rollback "
            "cannot restore it. Harvest what must be kept, then deploy this agent by name "
            "with --accept-store-deletion (and a version tag)."
        )
    if all_agents is None:
        return (
            f"could not list the other occurrences of {agent.agent_id}; they share its "
            "database, which this upgrade deletes. Try again when every server answers."
        )
    siblings = running_siblings(agent, all_agents)
    if siblings:
        return (
            f"other occurrences of {agent.agent_id} are running ({', '.join(siblings)}). "
            "They share one database and this upgrade deletes it under them. Stop them first."
        )
    return None
