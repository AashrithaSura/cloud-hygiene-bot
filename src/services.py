"""Composition root: builds all services from config + boto3 clients.

Both the Lambda handlers and the local CLI/demo use this module, so local
runs exercise exactly the same code path as production.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import timezone
from pathlib import Path
from typing import Any

import boto3

from src.cleanup.cleanup_manager import build_cleanup_manager
from src.cost.estimator import CostEstimator
from src.lifecycle.grace_period import GracePeriodManager
from src.monitoring.logger import AuditLogger, MetricsReporter, get_logger
from src.notifications.notifier import Notifier
from src.settings import Config
from src.storage.dynamodb_repository import DynamoDbRepository

logger = get_logger("bootstrap")


def _in_lambda() -> bool:
    return "AWS_LAMBDA_FUNCTION_NAME" in os.environ


class Services:
    """All collaborators for one scan or cleanup run."""

    def __init__(self, config: Config, session: boto3.session.Session | None = None):
        self.config = config
        self.session = session or boto3.session.Session()

        # --- storage -------------------------------------------------
        table = config.get("lifecycle.table_name", "cloud-hygiene-resources")
        audit_table = config.get("lifecycle.audit_table_name",
                                 "cloud-hygiene-audit")
        dynamodb = self.session.resource("dynamodb")
        self.repo = DynamoDbRepository(dynamodb, table, audit_table)
        self.audit = AuditLogger()

        # --- discovery / costing --------------------------------------
        self.estimator = CostEstimator(config)

        # --- notifications + lifecycle ---------------------------------
        notif_cfg = {
            "sns_topic_arn": config.get("notifications.sns_topic_arn", ""),
            "slack_enabled": config.get("notifications.slack_enabled", True),
        }
        self.notifier = Notifier(self.session.client("sns"), notif_cfg)
        self.lifecycle = GracePeriodManager(
            repo=self.repo,
            notifier=self.notifier,
            grace_days=config.grace_period_days,
            reminder_days=config.get("notifications.reminder_days", [3, 6]),
        )

        # --- metrics ----------------------------------------------------
        self.metrics = MetricsReporter(self.session.client("cloudwatch"), config)

    # ------------------------------------------------------------------
    def run_scan(self) -> dict[str, Any]:
        """Scan every configured region, estimate costs, register + notify,
        write a JSON report, and publish metrics."""
        discovered: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        total_savings = 0.0

        for region in self.config.regions:
            try:
                resources = self._scan_region(region)
            except Exception as exc:  # noqa: BLE001 - one region fails, others continue
                logger.exception("Scan failed for region %s", region)
                errors.append({"region": region, "error": str(exc)})
                continue

            for resource in resources:
                self.estimator.estimate(resource)
                if not resource.protected and not resource.is_production:
                    total_savings += resource.estimated_monthly_cost
                state = self.lifecycle.register_and_notify(resource)
                discovered.append({
                    "resource_id": resource.resource_id,
                    "resource_type": resource.resource_type,
                    "region": region,
                    "owner": resource.owner,
                    "environment": resource.environment,
                    "protected": resource.protected,
                    "estimated_monthly_cost": resource.estimated_monthly_cost,
                    "reason": resource.reason,
                    "state": state,
                })

        self.metrics.put("ResourcesDiscovered", len(discovered),
                         dimensions=[{"Name": "Region",
                                      "Value": ",".join(self.config.regions)}])
        self.metrics.put("EstimatedMonthlySavingsUSD", round(total_savings, 2),
                         unit="None")
        # Wired to the cloud-hygiene-scan-errors CloudWatch alarm.
        self.metrics.put("Errors", len(errors))

        report = {
            "generated_at": _now_iso(),
            "regions": self.config.regions,
            "discovered": discovered,
            "eligible_count": sum(1 for d in discovered
                                  if not d["protected"]
                                  and d["environment"] != "production"),
            "estimated_monthly_savings_usd": round(total_savings, 2),
            "errors": errors,
            "note": "Estimated savings are computed from configured price "
                    "lists, not actual AWS billing.",
        }
        self._write_report(report)
        return report

    def run_lifecycle(self) -> dict[str, int]:
        """Send reminders / expire grace periods for tracked resources."""
        summary = self.lifecycle.process_tracked()
        self.metrics.put("RemindersSent", summary["reminders_sent"])
        self.metrics.put("MovedToPendingApproval", summary["moved_to_pending"])
        return summary

    def run_cleanup(self) -> dict[str, int]:
        summary_total: dict[str, int] = {}
        for region in self.config.regions:
            ec2 = self.session.client("ec2", region_name=region)
            rds = self.session.client("rds", region_name=region)
            s3 = self.session.client("s3", region_name=region)
            manager = build_cleanup_manager(
                repo=self.repo, audit=self.audit,
                dry_run=self.config.dry_run,
                config=self.config.raw.get("cleanup", {}),
                ec2=ec2, rds=rds, s3=s3,
                app_config=self.config)
            result = manager.cleanup_approved()
            for key, value in result.items():
                summary_total[key] = summary_total.get(key, 0) + value
        self.metrics.put("ResourcesCleanedUp",
                         summary_total.get("cleaned", 0))
        self.metrics.put("Errors", summary_total.get("failed", 0))
        return summary_total

    # ------------------------------------------------------------------
    def _scan_region(self, region: str) -> list:
        from src.discovery.ebs_scanner import scan_ebs
        from src.discovery.rds_scanner import scan_rds
        from src.discovery.s3_scanner import scan_s3

        ec2 = self.session.client("ec2", region_name=region)
        rds = self.session.client("rds", region_name=region)
        cloudwatch = self.session.client("cloudwatch", region_name=region)
        s3 = self.session.client("s3", region_name=region)
        s3control = self.session.client("s3control", region_name=region)
        account_id = self.session.client("sts").get_caller_identity()["Account"]

        resources = []
        resources += scan_ebs(region, ec2, self.config)
        resources += scan_rds(region, rds, cloudwatch, self.config)
        resources += scan_s3(region, s3, self.config,
                             account_id=account_id, s3control=s3control)
        return resources

    def _write_report(self, report: dict[str, Any]) -> None:
        """Write the JSON report. In Lambda the code directory is read-only,
        so reports go to /tmp; a report failure must never fail the scan
        (the report is always emitted to CloudWatch Logs as a fallback)."""
        report_dir = Path(self.config.get("monitoring.report_dir", "reports"))
        if _in_lambda() and not report_dir.is_absolute():
            report_dir = Path(tempfile.gettempdir()) / report_dir
        try:
            report_dir.mkdir(parents=True, exist_ok=True)
            filename = report_dir / f"scan-report-{_now_iso().replace(':', '-')}.json"
            filename.write_text(json.dumps(report, indent=2, default=str),
                                encoding="utf-8")
            logger.info("Scan report written to %s", filename)
        except OSError:
            logger.exception("Could not write scan report file; "
                             "emitting report to logs instead")
            logger.info(json.dumps(report, default=str))


def _now_iso() -> str:
    from datetime import datetime
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%SZ")