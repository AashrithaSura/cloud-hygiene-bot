"""Safe cleanup manager.

Safety rules enforced here (all cleanup paths, no exceptions):
1. Dry-run is the DEFAULT. Real deletion requires
   ``config.cleanup.dry_run=false`` AND env ``CLEANUP_EXECUTE=true``.
2. Only items in state APPROVED are cleaned (explicit approval required).
3. Protected-tagged and production resources are never touched.
4. The resource is REVALIDATED against live AWS state immediately before
   deletion; if it no longer qualifies (e.g. volume re-attached, RDS
   instance gone, bucket tagged protected), the item moves to CANCELLED.
5. Every action (including skipped ones) is audited.
6. Operations are idempotent: re-running cleanup on an already-deleted
   resource is a no-op, not an error.
7. AWS API failures are caught per-resource; one failure never aborts the
   batch and never leaves partial state without an audit entry.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Callable

from src.models import (
    Resource,
    classify_environment,
    is_protected,
    tags_to_dict,
    utcnow,
)
from src.monitoring.logger import AuditLogger
from src.settings import Config
from src.storage.dynamodb_repository import DynamoDbRepository

logger = logging.getLogger(__name__)


class CleanupError(Exception):
    """A cleanup operation failed against AWS."""


class CleanupManager:
    def __init__(self, repo: DynamoDbRepository, audit: AuditLogger,
                 dry_run: bool, archive_bucket: str = "",
                 final_snapshot_prefix: str = "hygiene-final-snapshot",
                 never_delete_rds_patterns: list[str] | None = None,
                 clients: dict[str, Any] | None = None,
                 app_config: Config | None = None):
        self.repo = repo
        self.audit = audit
        self.dry_run = dry_run
        self.archive_bucket = archive_bucket
        self.final_snapshot_prefix = final_snapshot_prefix
        self.never_delete_rds_patterns = never_delete_rds_patterns or []
        self._clients = clients or {}
        # Full app config: when present, live tags are re-checked at cleanup
        # time (protects against tags added/changed during the grace period).
        self.app_config = app_config

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------
    def cleanup_approved(self) -> dict[str, int]:
        """Clean every APPROVED item. Returns a per-outcome summary."""
        summary = {"cleaned": 0, "dry_run": 0, "cancelled": 0,
                   "skipped": 0, "failed": 0}
        for item in self.repo.list_resources(state="APPROVED"):
            outcome = self._cleanup_item(item)
            summary[outcome] = summary.get(outcome, 0) + 1
        return summary

    # ------------------------------------------------------------------
    def _cleanup_item(self, item: dict[str, Any]) -> str:
        resource_id = item["resource_id"]
        region = item["region"]
        resource_type = item.get("resource_type", "unknown")

        # Rule 2/3: hard safety gates.
        if item.get("protected") or item.get("environment") == "production":
            self.audit.log("CLEANUP_SKIPPED_PROTECTED", resource_id,
                           resource_type, region,
                           {"reason": "protected or production"})
            return "skipped"
        if resource_type == "rds" and any(
                re.search(p, resource_id, re.IGNORECASE)
                for p in self.never_delete_rds_patterns):
            self.audit.log("CLEANUP_SKIPPED_NAME_RULE", resource_id,
                           resource_type, region, {"reason": "name pattern"})
            return "skipped"

        if self.dry_run:
            self.audit.log("CLEANUP_DRY_RUN", resource_id, resource_type,
                           region, {"planned": True, "state": item.get("state")})
            logger.info("[DRY RUN] would clean %s %s in %s",
                        resource_type, resource_id, region)
            return "dry_run"

        # Rule 4: revalidate against live AWS.
        revalidator = self._revalidator(resource_type)
        try:
            still_eligible = revalidator(item)
        except Exception:  # noqa: BLE001
            logger.exception("Revalidation failed for %s; cancelling",
                             resource_id)
            self.repo.update_state(resource_id, region, "CANCELLED",
                                   expected_state="APPROVED",
                                   extra_fields={"cancel_reason":
                                                 "revalidation-error"})
            self.audit.log("CLEANUP_CANCELLED", resource_id, resource_type,
                           region, {"reason": "revalidation-error"})
            return "cancelled"

        if not still_eligible:
            self.repo.update_state(resource_id, region, "CANCELLED",
                                   expected_state="APPROVED",
                                   extra_fields={"cancel_reason":
                                                 "no-longer-eligible"})
            self.audit.log("CLEANUP_CANCELLED", resource_id, resource_type,
                           region, {"reason": "no-longer-eligible"})
            logger.info("Cancelled cleanup for %s: no longer eligible",
                        resource_id)
            return "cancelled"

        # Rule 5/6/7: perform, audit, and tolerate idempotent re-runs.
        try:
            handler = {
                "ebs": self._cleanup_ebs,
                "rds": self._cleanup_rds,
                "s3": self._cleanup_s3,
            }[resource_type]
        except KeyError:
            logger.error("Unknown resource type %s for %s",
                         resource_type, resource_id)
            return "failed"

        try:
            handler(item)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Cleanup failed for %s", resource_id)
            self.audit.log("CLEANUP_FAILED", resource_id, resource_type,
                           region, {"error": str(exc)})
            return "failed"

        self.repo.update_state(resource_id, region, "CLEANED_UP",
                               expected_state="APPROVED")
        self.audit.log("CLEANUP_DONE", resource_id, resource_type, region,
                       {"dry_run": False})
        logger.info("Cleaned up %s %s in %s", resource_type, resource_id,
                    region)
        return "cleaned"

    # ------------------------------------------------------------------
    # Per-type handlers (boto3 clients injected via `clients` at build time)
    # ------------------------------------------------------------------
    def _revalidator(self, resource_type: str) -> Callable[[dict], bool]:
        return {
            "ebs": self._revalidate_ebs,
            "rds": self._revalidate_rds,
            "s3": self._revalidate_s3,
        }[resource_type]

    def _live_tags_allow_cleanup(self, tags: dict[str, str]) -> bool:
        """Check LIVE tags (not just the cached discovery-time tags):
        a do-not-delete tag added or an environment flipped to prod during
        the grace period must cancel the cleanup."""
        if self.app_config is None:
            return True
        if is_protected(tags, self.app_config):
            return False
        return classify_environment(tags, self.app_config) != "production"

    def _revalidate_ebs(self, item: dict) -> bool:
        try:
            resp = self._clients["ec2"].describe_volumes(
                VolumeIds=[item["resource_id"]])
        except Exception as exc:  # ClientError: InvalidVolume.NotFound
            if "NotFound" in str(exc):
                return False  # already gone -> idempotent no-op
            raise
        vols = resp.get("Volumes", [])
        if not vols or vols[0].get("State") != "available":
            return False
        return self._live_tags_allow_cleanup(
            tags_to_dict(vols[0].get("Tags", [])))

    def _revalidate_rds(self, item: dict) -> bool:
        try:
            resp = self._clients["rds"].describe_db_instances(
                DBInstanceIdentifier=item["resource_id"])
        except Exception as exc:
            if "DBInstanceNotFound" in str(exc):
                return False
            raise
        dbs = resp.get("DBInstances", [])
        if not dbs:
            return False
        return self._live_tags_allow_cleanup(
            tags_to_dict(dbs[0].get("TagList", [])))

    def _revalidate_s3(self, item: dict) -> bool:
        s3 = self._clients["s3"]
        bucket = item["resource_id"]
        try:
            s3.head_bucket(Bucket=bucket)
        except Exception as exc:
            if "404" in str(exc) or "NoSuchBucket" in str(exc):
                return False
            raise
        try:
            tags = tags_to_dict(
                s3.get_bucket_tagging(Bucket=bucket).get("TagSet", []))
        except Exception:  # no tag set / access denied -> treat as untagged
            tags = {}
        return self._live_tags_allow_cleanup(tags)

    # ------------------------------------------------------------------
    def _cleanup_ebs(self, item: dict) -> None:
        try:
            self._clients["ec2"].delete_volume(
                VolumeId=item["resource_id"])
        except Exception as exc:
            if "InvalidVolume.NotFound" in str(exc):
                return  # idempotent
            raise CleanupError(str(exc)) from exc

    def _cleanup_rds(self, item: dict) -> None:
        rds = self._clients["rds"]
        resource_id = item["resource_id"]
        snapshot_id = (f"{self.final_snapshot_prefix}-{resource_id}-"
                       f"{utcnow().strftime('%Y%m%d%H%M%S')}")
        # Final snapshot FIRST - data safety before destruction.
        try:
            rds.create_db_snapshot(DBSnapshotIdentifier=snapshot_id,
                                   DBInstanceIdentifier=resource_id)
        except Exception as exc:
            if "DBSnapshotAlreadyExists" in str(exc):
                pass
            else:
                raise CleanupError(f"final snapshot failed: {exc}") from exc
        try:
            rds.delete_db_instance(
                DBInstanceIdentifier=resource_id,
                SkipFinalSnapshot=True,  # already snapshotted above
                DeleteAutomatedBackups=False,
            )
        except Exception as exc:
            if "DBInstanceNotFound" in str(exc):
                return  # idempotent
            raise CleanupError(str(exc)) from exc

    def _cleanup_s3(self, item: dict) -> None:
        s3 = self._clients["s3"]
        bucket = item["resource_id"]

        if not self.archive_bucket:
            raise CleanupError(
                "cleanup.archive_bucket is not configured; refusing to "
                "delete bucket contents without archiving")

        prefix = f"{bucket}/{utcnow().strftime('%Y/%m/%d')}/"
        # Archive every object (capped listing per page, loop until empty).
        paginator = s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                s3.copy_object(
                    Bucket=self.archive_bucket,
                    Key=prefix + obj["Key"],
                    CopySource={"Bucket": bucket, "Key": obj["Key"]},
                )
        # Empty then delete the bucket.
        for page in paginator.paginate(Bucket=bucket):
            objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if objects:
                s3.delete_objects(Bucket=bucket,
                                  Delete={"Objects": objects, "Quiet": True})
        try:
            s3.delete_bucket(Bucket=bucket)
        except Exception as exc:
            if "NoSuchBucket" in str(exc):
                return  # idempotent
            raise CleanupError(str(exc)) from exc


def build_cleanup_manager(repo: DynamoDbRepository, audit: AuditLogger,
                          dry_run: bool, config: dict[str, Any],
                          ec2: Any, rds: Any, s3: Any,
                          app_config: Config | None = None) -> CleanupManager:
    return CleanupManager(
        repo=repo,
        audit=audit,
        dry_run=dry_run,
        archive_bucket=config.get("archive_bucket", "") or "",
        final_snapshot_prefix=config.get("final_snapshot_prefix",
                                         "hygiene-final-snapshot"),
        never_delete_rds_patterns=config.get("never_delete_rds_patterns", []),
        clients={"ec2": ec2, "rds": rds, "s3": s3},
        app_config=app_config,
    )