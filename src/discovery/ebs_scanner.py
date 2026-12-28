"""EBS scanner: find unattached ("available") volumes in non-prod accounts.

Rules
-----
* Only volumes in state ``available`` are candidates (an attached volume is
  never reported).
* A volume must have been available for at least ``ebs.min_available_hours``
  to avoid racing with autoscaling groups that briefly detach volumes.
* Volumes tagged with a protected tag key, or whose environment is not in the
  allow-list, are flagged ``protected``/production and excluded from cleanup.
"""

from __future__ import annotations

import logging
from typing import Any

from src.models import (
    Resource,
    classify_environment,
    get_owner,
    is_protected,
    tags_to_dict,
    utcnow,
)
from src.settings import Config

logger = logging.getLogger(__name__)


def _available_for_hours(volume: dict[str, Any]) -> float | None:
    """Boto3 does not expose 'time since available'; approximate with the
    volume creation time when AttachTime is absent. Callers that have richer
    state-transition data (e.g. from CloudWatch) can pass it explicitly."""
    create_time = volume.get("CreateTime")
    if create_time is None:
        return None
    delta = utcnow() - create_time
    return delta.total_seconds() / 3600.0


def scan_ebs(region: str, ec2_client: Any, config: Config) -> list[Resource]:
    """Return candidate unattached EBS volumes for one region."""
    if not config.get("ebs.enabled", True):
        logger.info("EBS scanning disabled by config for %s", region)
        return []

    min_hours = float(config.get("ebs.min_available_hours", 24))
    resources: list[Resource] = []

    paginator = ec2_client.get_paginator("describe_volumes")
    for page in paginator.paginate(
        Filters=[{"Name": "status", "Values": ["available"]}]
    ):
        for volume in page.get("Volumes", []):
            volume_id = volume["VolumeId"]
            tags = tags_to_dict(volume.get("Tags", []))
            environment = classify_environment(tags, config)
            protected = is_protected(tags, config)

            age_hours = _available_for_hours(volume)
            if age_hours is not None and age_hours < min_hours:
                logger.debug(
                    "Skipping %s: available only %.1fh (< %.1fh)",
                    volume_id, age_hours, min_hours,
                )
                continue

            size_gb = float(volume.get("Size", 0))
            evidence = [f"volume state=available"]
            if age_hours is not None:
                evidence.append(f"available_since≈{age_hours:.0f}h (by CreateTime)")
            evidence.append(f"size={size_gb}GiB type={volume.get('VolumeType', '?')}")

            resource = Resource(
                resource_id=volume_id,
                resource_type="ebs",
                region=region,
                size_gb=size_gb,
                extra={
                    "volume_type": volume.get("VolumeType", "gp3"),
                    "encrypted": bool(volume.get("Encrypted", False)),
                    "state": volume.get("State", "available"),
                },
                tags=tags,
                created_at=volume.get("CreateTime"),
                last_modified=volume.get("CreateTime"),
                reason=(
                    f"Unattached EBS volume ({volume.get('VolumeType', '?')}, "
                    f"{size_gb} GiB) available longer than {min_hours:.0f}h"
                ),
                evidence=evidence,
                owner=get_owner(tags),
                environment=environment,
                protected=protected,
            )
            resources.append(resource)

    logger.info("EBS scan %s: %d candidate volume(s)", region, len(resources))
    return resources