"""Common resource model and safety rules shared by all scanners."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from src.settings import Config

OWNER_TAG_KEYS = ("owner", "Owner", "team", "Team", "contact")
ENV_TAG_KEYS = ("environment", "Environment", "env", "Env")


@dataclass
class Resource:
    """A candidate resource discovered by one of the scanners."""

    resource_id: str
    resource_type: str  # ebs | rds | s3
    region: str
    size_gb: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)
    tags: dict[str, str] = field(default_factory=dict)
    created_at: datetime | None = None
    last_modified: datetime | None = None
    reason: str = ""
    evidence: list[str] = field(default_factory=list)
    owner: str = "unknown"
    environment: str = "unknown"
    protected: bool = False
    estimated_monthly_cost: float = 0.0
    detected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def is_production(self) -> bool:
        return self.environment == "production"


def tags_to_dict(tag_list: list[dict[str, str]]) -> dict[str, str]:
    """Convert a boto3 TagDescription/Tags shape to a plain dict."""
    return {t["Key"]: t["Value"] for t in tag_list or []}


def get_owner(tags: dict[str, str]) -> str:
    for key in OWNER_TAG_KEYS:
        if tags.get(key):
            return tags[key]
    return "unknown"


def classify_environment(tags: dict[str, str], config: Config) -> str:
    """Map the environment tag to 'production' when it is missing from the
    allow-list (fail-safe: unknown environments are treated as production)."""
    env = "unknown"
    for key in ENV_TAG_KEYS:
        if tags.get(key):
            env = tags[key].lower()
            break
    if env == "unknown" or env not in config.allowed_environments:
        return "production"
    return env


def is_protected(tags: dict[str, str], config: Config) -> bool:
    """True when any protected tag key carries a protected value."""
    protected_values = config.protected_tag_values
    for key, value in tags.items():
        if key.lower() in config.protected_tag_keys and value.lower() in protected_values:
            return True
    return False


def name_matches_any(name: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, pattern) for pattern in patterns)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)