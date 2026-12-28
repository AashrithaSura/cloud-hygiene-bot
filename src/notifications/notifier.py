"""Owner notifications via SNS (email) and optional Slack webhooks.

Every notification contains: resource ID, type, region, owner, reason,
estimated monthly cost, suggested action, and grace-period expiration.

Duplicate prevention
--------------------
The grace-period module only asks us to notify when the tracked item has not
been notified yet (state DISCOVERED -> NOTIFIED transition) or when a new
reminder day is due. This module additionally keeps an in-process set of
(resource_id, notified_at-date) keys so a single Lambda invocation never
double-sends, and SNS publishes are idempotent per item state.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from src.models import Resource, utcnow

logger = logging.getLogger(__name__)

SUGGESTED_ACTIONS = {
    "ebs": "Delete the volume if unneeded, or re-attach and tag it "
           "(do-not-delete=true to protect it).",
    "rds": "Take a final snapshot, then delete the instance if truly idle.",
    "s3": "Objects will be archived to the hygiene archive bucket before "
          "the bucket is emptied and deleted.",
}


class Notifier:
    def __init__(self, sns_client: Any, config: dict[str, Any]):
        self.sns = sns_client
        self.topic_arn = config.get("sns_topic_arn", "") or None
        self.slack_enabled = bool(config.get("slack_enabled", True))
        self.slack_webhook_url = os.getenv("SLACK_WEBHOOK_URL", "")
        self._sent: set[tuple[str, str]] = set()

    # ------------------------------------------------------------------
    def build_message(self, resource: Resource, grace_days: int,
                      reminder_day: int | None = None) -> dict[str, Any]:
        notified_at = utcnow()
        expires_at = notified_at + timedelta(days=grace_days)
        kind = "Reminder" if reminder_day else "Action required"
        return {
            "title": f"[{kind}] Idle/orphaned {resource.resource_type.upper()} "
                     f"{resource.resource_id} in {resource.region}",
            "resource_id": resource.resource_id,
            "resource_type": resource.resource_type,
            "region": resource.region,
            "owner": resource.owner,
            "environment": resource.environment,
            "reason": resource.reason,
            "evidence": resource.evidence,
            "estimated_monthly_cost_usd": resource.estimated_monthly_cost,
            "suggested_action": SUGGESTED_ACTIONS.get(resource.resource_type,
                                                     "Review and act."),
            "notified_at": notified_at.isoformat(),
            "grace_period_days": grace_days,
            "expires_at": expires_at.isoformat(),
            "reminder_day": reminder_day,
            "note": "Cost figures are estimates from configured price lists, "
                    "not actual AWS billing amounts.",
        }

    # ------------------------------------------------------------------
    def notify(self, resource: Resource, grace_days: int,
               reminder_day: int | None = None) -> bool:
        """Send one notification. Returns True when at least one channel
        delivered (or dry-logged)."""
        dedupe_key = (resource.resource_id,
                      f"reminder-{reminder_day}" if reminder_day else "initial")
        today = utcnow().date().isoformat()
        dedupe_key = (dedupe_key[0], f"{dedupe_key[1]}-{today}")
        if dedupe_key in self._sent:
            logger.info("Suppressing duplicate notification for %s",
                        resource.resource_id)
            return False

        message = self.build_message(resource, grace_days, reminder_day)
        delivered = False

        if self.topic_arn:
            try:
                self.sns.publish(
                    TopicArn=self.topic_arn,
                    Subject=message["title"][:100],
                    Message=json.dumps(message, indent=2, default=str),
                )
                delivered = True
                logger.info("SNS notification sent for %s", resource.resource_id)
            except Exception:  # noqa: BLE001
                logger.exception("SNS publish failed for %s", resource.resource_id)
        else:
            logger.info("SNS topic not configured; logging notification only: %s",
                        json.dumps(message, default=str))
            delivered = True

        if self.slack_enabled and self.slack_webhook_url:
            delivered = self._send_slack(message) or delivered

        if delivered:
            self._sent.add(dedupe_key)
        return delivered

    # ------------------------------------------------------------------
    def _send_slack(self, message: dict[str, Any]) -> bool:
        try:
            import urllib.request
            payload = json.dumps({"text": (
                f"*{message['title']}*\n"
                f"Owner: {message['owner']} | Region: {message['region']}\n"
                f"Reason: {message['reason']}\n"
                f"Estimated cost: ${message['estimated_monthly_cost_usd']}/month\n"
                f"Action: {message['suggested_action']}\n"
                f"Respond (approve/reject) before {message['expires_at']}"
            )}).encode("utf-8")
            req = urllib.request.Request(
                self.slack_webhook_url, data=payload,
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status == 200
        except Exception:  # noqa: BLE001
            logger.exception("Slack notification failed for %s",
                             message.get("resource_id"))
            return False