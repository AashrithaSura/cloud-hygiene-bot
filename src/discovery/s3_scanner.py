"""S3 scanner: find stale buckets using available access evidence.

Detection strategy (evidence-based, never guesswork):
1. Bucket age: buckets younger than ``s3.min_bucket_age_days`` are skipped.
2. Last object modification: the newest LastModified across bucket objects
   (capped listing for huge buckets). An empty bucket falls back to the
   bucket creation date.
3. Access evidence: if the account has an S3 Access Analyzer analysis
   configured, ``findings`` are consulted for observed *access* activity,
   which is stronger evidence than modification time alone.

A bucket is only flagged stale when BOTH age and staleness thresholds are
met. Protected buckets and name-pattern exclusions are never flagged.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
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

# Cap the object listing so scanning a 10M-object bucket stays bounded.
_MAX_OBJECTS_LISTED = 1000


def _last_object_modified(s3_client: Any, bucket: str) -> datetime | None:
    """Newest LastModified among up to _MAX_OBJECTS_LISTED objects."""
    latest: datetime | None = None
    try:
        response = s3_client.list_objects_v2(Bucket=bucket, MaxKeys=_MAX_OBJECTS_LISTED)
    except Exception:  # noqa: BLE001
        logger.exception("list_objects_v2 failed for %s", bucket)
        return None
    for obj in response.get("Contents", []):
        modified = obj.get("LastModified")
        if modified and (latest is None or modified > latest):
            latest = modified
    return latest


def _access_analysis_last_access(s3control: Any, account_id: str,
                                 region: str, bucket: str) -> datetime | None:
    """Query S3 Access Analyzer findings for observed access to the bucket.

    Returns None when no analysis exists or the service is unavailable -
    callers then rely on modification time only.
    """
    try:
        analyses = s3control.list_access_analyses(accountId=account_id).get(
            "analyses", [])
    except Exception:  # noqa: BLE001 - feature may not be enabled
        logger.debug("Access Analyzer not available: %s", bucket)
        return None

    last_access: datetime | None = None
    for analysis in analyses:
        try:
            findings = s3control.list_findings(
                accountId=account_id,
                analysisArn=analysis["arn"],
                filter={
                    "test": "OR",
                    "limit": 50,
                    "conditions": [
                        {"key": "authAccess", "comparison": "EQUALS", "value": "GRANTED"},
                        {"key": "s3Arn", "comparison": "EQUALS", "value": f"bucket:{bucket}"},
                    ],
                },
            ).get("findings", [])
        except Exception:  # noqa: BLE001
            logger.debug("Access Analyzer findings query failed for %s", bucket)
            continue
        for finding in findings:
            ts = finding.get("updatedAt") or finding.get("createdAt")
            if ts:
                dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if last_access is None or dt > last_access:
                    last_access = dt
    return last_access


def scan_s3(region: str, s3_client: Any, config: Config,
            account_id: str = "", s3control: Any = None) -> list[Resource]:
    """Return candidate stale S3 buckets for one region."""
    if not config.get("s3.enabled", True):
        logger.info("S3 scanning disabled by config for %s", region)
        return []

    stale_days = int(config.get("s3.stale_days", 90))
    min_age_days = int(config.get("s3.min_bucket_age_days", 30))
    exclude_patterns = config.get("s3.name_exclude_patterns", [])
    cutoff = utcnow() - timedelta(days=stale_days)

    resources: list[Resource] = []
    try:
        buckets = s3_client.list_buckets().get("Buckets", [])
    except Exception:  # noqa: BLE001
        logger.exception("list_buckets failed in %s", region)
        return []

    for bucket in buckets:
        name = bucket["Name"]
        created = bucket.get("CreationDate")

        if name_matches_any(name, exclude_patterns):
            logger.debug("Skipping bucket %s: name exclusion pattern", name)
            continue

        # Bucket age gate.
        if created is not None:
            age_days = (utcnow() - created).days
            if age_days < min_age_days:
                logger.debug("Skipping bucket %s: only %d days old", name, age_days)
                continue

        tags: dict[str, str] = {}
        try:
            tags = tags_to_dict(
                s3_client.get_bucket_tagging(Bucket=name).get("TagSet", []))
        except Exception as exc:  # Tagging not supported / access denied
            logger.debug("get_bucket_tagging failed for %s: %s", name, exc)

        environment = classify_environment(tags, config)
        protected = is_protected(tags, config)
        if protected or environment == "production":
            logger.debug("Skipping bucket %s (env=%s protected=%s)",
                         name, environment, protected)
            continue

        evidence: list[str] = []
        last_activity: datetime | None = None

        # Evidence 1: access analysis (strongest signal when available).
        if s3control is not None and account_id:
            access_ts = _access_analysis_last_access(s3control, account_id, region, name)
            if access_ts is not None:
                evidence.append(f"Access Analyzer last observed access {access_ts.date()}")
                last_activity = access_ts

        # Evidence 2: last object modification (or bucket creation if empty).
        obj_ts = _last_object_modified(s3_client, name)
        if obj_ts is not None:
            evidence.append(f"newest object LastModified {obj_ts.date()}")
            last_activity = obj_ts if last_activity is None else max(last_activity, obj_ts)
        elif created is not None:
            evidence.append("bucket is empty; using bucket creation date")
            last_activity = created

        if last_activity is None:
            logger.debug("No usable activity evidence for %s; skipping", name)
            continue
        if last_activity >= cutoff:
            logger.debug("Bucket %s active as of %s; not stale", name, last_activity)
            continue

        # Storage estimate (best effort from a capped listing).
        size_bytes = 0.0
        try:
            listing = s3_client.list_objects_v2(Bucket=name, MaxKeys=_MAX_OBJECTS_LISTED)
            size_bytes = sum(o.get("Size", 0) for o in listing.get("Contents", []))
            if listing.get("KeyCount", 0) >= _MAX_OBJECTS_LISTED:
                evidence.append("size estimated from capped listing (>=1000 objects)")
        except Exception:  # noqa: BLE001
            logger.debug("size listing failed for %s", name)

        resources.append(Resource(
            resource_id=name,
            resource_type="s3",
            region=region,
            size_gb=round(size_bytes / (1024 ** 3), 3),
            extra={"object_count_sampled": _MAX_OBJECTS_LISTED},
            tags=tags,
            created_at=created,
            last_modified=last_activity,
            reason=f"Stale S3 bucket - no activity for >{stale_days} days",
            evidence=evidence,
            owner=get_owner(tags),
            environment=environment,
            protected=protected,
        ))

    logger.info("S3 scan %s: %d candidate bucket(s)", region, len(resources))
    return resources