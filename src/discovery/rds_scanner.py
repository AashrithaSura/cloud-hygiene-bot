"""RDS scanner: find idle database instances using CloudWatch metrics.

An instance is idle when, over the configured lookback window:
* average CPUUtilization < ``idle_thresholds.max_avg_cpu_percent``, AND
* average DatabaseConnections < ``idle_thresholds.max_avg_connections``.

Production instances (environment tag missing from the allow-list, or
identifier matching ``cleanup.never_delete_rds_patterns``) are NEVER flagged
as eligible for cleanup - they are reported but always ``protected``.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from src.models import (
    Resource,
    classify_environment,
    get_owner,
    is_protected,
    name_matches_any,
    tags_to_dict,
    utcnow,
)
from src.settings import Config

logger = logging.getLogger(__name__)

METRIC_CPU = "CPUUtilization"
METRIC_CONNECTIONS = "DatabaseConnections"


def _avg_metric(cloudwatch: Any, instance_id: str, metric: str,
                start: Any, end: Any) -> float | None:
    """Average of a CloudWatch metric over the window; None when no data."""
    try:
        response = cloudwatch.get_metric_statistics(
            Namespace="AWS/RDS",
            MetricName=metric,
            Dimensions=[{"Name": "DBInstanceIdentifier", "Value": instance_id}],
            StartTime=start,
            EndTime=end,
            Period=3600,
            Statistics=["Average"],
        )
    except Exception:  # noqa: BLE001 - metric fetch must never kill the scan
        logger.exception("Failed to fetch %s for %s", metric, instance_id)
        return None

    points = response.get("Datapoints", [])
    if not points:
        return None
    total = sum(p["Average"] for p in points)
    return total / len(points)


def is_idle_instance(cloudwatch: Any, instance_id: str, config: Config,
                     region: str) -> tuple[bool, list[str]]:
    """Return (idle?, evidence list)."""
    lookback_days = int(config.get("rds.lookback_days", 14))
    end = utcnow()
    start = end - timedelta(days=lookback_days)
    max_cpu = float(config.get("rds.idle_thresholds.max_avg_cpu_percent", 5.0))
    max_conn = float(config.get("rds.idle_thresholds.max_avg_connections", 3.0))

    avg_cpu = _avg_metric(cloudwatch, instance_id, METRIC_CPU, start, end)
    avg_conn = _avg_metric(cloudwatch, instance_id, METRIC_CONNECTIONS, start, end)

    evidence: list[str] = []
    if avg_cpu is None or avg_conn is None:
        # No CloudWatch data at all is NOT proof of idleness -> not idle.
        evidence.append("insufficient CloudWatch data; treated as active")
        return False, evidence

    evidence.append(
        f"avg CPU {avg_cpu:.2f}% over {lookback_days}d (threshold {max_cpu}%)"
    )
    evidence.append(
        f"avg connections {avg_conn:.2f} over {lookback_days}d "
        f"(threshold {max_conn})"
    )
    idle = avg_cpu < max_cpu and avg_conn < max_conn
    return idle, evidence


def scan_rds(region: str, rds_client: Any, cloudwatch: Any,
             config: Config) -> list[Resource]:
    """Return candidate idle RDS instances for one region."""
    if not config.get("rds.enabled", True):
        logger.info("RDS scanning disabled by config for %s", region)
        return []

    supported = set(config.get("rds.supported_engines", []))
    never_delete = config.get("cleanup.never_delete_rds_patterns", [])
    resources: list[Resource] = []

    paginator = rds_client.get_paginator("describe_db_instances")
    for page in paginator.paginate():
        for db in page.get("DBInstances", []):
            instance_id = db["DBInstanceIdentifier"]
            engine = db.get("Engine", "").lower()
            tags = tags_to_dict(db.get("TagList", []))
            environment = classify_environment(tags, config)
            protected = is_protected(tags, config)

            # Hard safety rails for databases.
            name_blocked = name_matches_any(instance_id.lower(), never_delete)
            is_prod = environment == "production"
            if protected or is_prod or name_blocked:
                logger.debug(
                    "Skipping DB %s (env=%s protected=%s name_blocked=%s)",
                    instance_id, environment, protected, name_blocked,
                )
                continue
            if supported and engine not in supported:
                logger.debug("Skipping DB %s: unsupported engine %s", instance_id, engine)
                continue
            if db.get("DBInstanceStatus") != "available":
                continue

            idle, evidence = is_idle_instance(cloudwatch, instance_id, config, region)
            if not idle:
                continue

            storage_gb = float(db.get("AllocatedStorage", 0) or 0)
            resources.append(Resource(
                resource_id=instance_id,
                resource_type="rds",
                region=region,
                size_gb=storage_gb,
                extra={
                    "engine": engine,
                    "instance_class": db.get("DBInstanceClass", "unknown"),
                    "multi_az": bool(db.get("MultiAZ", False)),
                    "status": db.get("DBInstanceStatus"),
                },
                tags=tags,
                created_at=db.get("InstanceCreateTime"),
                last_modified=db.get("InstanceCreateTime"),
                reason=f"Idle RDS instance ({engine}, "
                       f"{db.get('DBInstanceClass', '?')}) - low CPU and connections",
                evidence=evidence,
                owner=get_owner(tags),
                environment=environment,
                protected=protected,
            ))

    logger.info("RDS scan %s: %d candidate instance(s)", region, len(resources))
    return resources