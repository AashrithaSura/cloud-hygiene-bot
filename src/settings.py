"""Shared configuration loading and validation for the hygiene bot.

Config comes from config/config.yaml with environment-variable overrides so
the same code runs locally, in tests, and inside Lambda (where the YAML file
is bundled with the deployment package).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "config.yaml"


class ConfigError(ValueError):
    """Raised when the configuration file is missing or invalid."""


@dataclass
class Config:
    raw: dict[str, Any] = field(default_factory=dict)

    # -- generic access ----------------------------------------------------
    def get(self, path: str, default: Any = None) -> Any:
        """Dot-path lookup, e.g. config.get("ebs.min_available_hours", 24)."""
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # -- typed convenience -------------------------------------------------
    @property
    def regions(self) -> list[str]:
        return list(self.get("scan.regions", ["us-east-1"]))

    @property
    def allowed_environments(self) -> set[str]:
        return {e.lower() for e in self.get("scan.allowed_environments", [])}

    @property
    def protected_tag_keys(self) -> set[str]:
        return {k.lower() for k in self.get("scan.protected_tag_keys", [])}

    @property
    def protected_tag_values(self) -> set[str]:
        return {v.lower() for v in self.get("scan.protected_tag_values", ["true"])}

    @property
    def grace_period_days(self) -> int:
        return int(self.get("lifecycle.grace_period_days", 7))

    @property
    def dry_run(self) -> bool:
        """Dry-run is the default. Execution requires CLEANUP_EXECUTE=true
        AND cleanup.dry_run false in config (belt and suspenders)."""
        env = os.getenv("CLEANUP_EXECUTE", "").lower()
        if env in ("true", "1", "yes"):
            return False
        return bool(self.get("cleanup.dry_run", True))


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config(path: str | os.PathLike | None = None) -> Config:
    """Load YAML config, then apply environment overrides."""
    config_path = Path(path or os.getenv("HYGIENE_CONFIG") or _DEFAULT_CONFIG_PATH)
    if not config_path.exists():
        raise ConfigError(f"Config file not found: {config_path}")
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Config root must be a mapping")

    env_overrides: dict[str, Any] = {}
    if os.getenv("SNS_TOPIC_ARN"):
        env_overrides.setdefault("notifications", {})["sns_topic_arn"] = os.environ["SNS_TOPIC_ARN"]
    if os.getenv("S3_ARCHIVE_BUCKET"):
        env_overrides.setdefault("cleanup", {})["archive_bucket"] = os.environ["S3_ARCHIVE_BUCKET"]
    if os.getenv("DYNAMODB_TABLE"):
        env_overrides.setdefault("lifecycle", {})["table_name"] = os.environ["DYNAMODB_TABLE"]
    if os.getenv("CLEANUP_EXECUTE", "").lower() in ("false", "0", "no"):
        env_overrides.setdefault("cleanup", {})["dry_run"] = True

    return Config(raw=_deep_merge(raw, env_overrides))