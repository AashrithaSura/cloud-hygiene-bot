"""Seven-day grace-period lifecycle manager.

Owns all state transitions and the calendar logic around them:

    DISCOVERED --(notify)--> NOTIFIED --(grace expires / owner reply)-->
        PENDING_APPROVAL --> APPROVED --> CLEANED_UP
                        \\--> REJECTED (cleanup cancelled)
                        \\--> CANCELLED (resource no longer eligible)

The manager is the ONLY component allowed to move items between states;
it uses conditional DynamoDB updates so two concurrent Lambda invocations
cannot double-notify or double-clean the same resource.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from src.models import Resource, utcnow
from src.notifications.notifier import Notifier
from src.storage.dynamodb_repository import DynamoDbRepository

logger = logging.getLogger(__name__)


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class GracePeriodManager:
    def __init__(self, repo: DynamoDbRepository, notifier: Notifier,
                 grace_days: int, reminder_days: list[int]):
        self.repo = repo
        self.notifier = notifier
        self.grace_days = grace_days
        self.reminder_days = sorted(reminder_days)

    # ------------------------------------------------------------------
    def register_and_notify(self, resource: Resource) -> str:
        """Upsert a discovered resource and, when first seen, notify the
        owner and move it to NOTIFIED. Returns the resulting state."""
        item = self.repo.upsert_discovered(resource)
        state = item.get("state", "DISCOVERED")

        if state != "DISCOVERED":
            # Already tracked (NOTIFIED or beyond): nothing to do.
            return state

        if resource.protected or resource.is_production:
            # Never notify-and-schedule for protected/production items.
            self.repo.update_state(resource.resource_id, resource.region,
                                   "CANCELLED", expected_state="DISCOVERED",
                                   extra_fields={"cancel_reason":
                                                 "protected or production"})
            return "CANCELLED"

        sent = self.notifier.notify(resource, self.grace_days)
        if not sent:
            return "DISCOVERED"  # will retry next run
        self.repo.update_state(resource.resource_id, resource.region,
                               "NOTIFIED", expected_state="DISCOVERED",
                               extra_fields={"grace_period_days": self.grace_days})
        return "NOTIFIED"

    # ------------------------------------------------------------------
    def process_tracked(self) -> dict[str, int]:
        """Advance the lifecycle for every tracked resource.

        * NOTIFIED items past a reminder day -> send reminder.
        * NOTIFIED items past the grace period -> PENDING_APPROVAL
          (cleanup still requires an explicit APPROVED transition).
        """
        summary = {"reminders_sent": 0, "moved_to_pending": 0, "unchanged": 0}
        for item in self.repo.list_resources(state="NOTIFIED"):
            resource_id = item["resource_id"]
            region = item["region"]
            notified_at = _parse(item.get("notified_at"))
            if notified_at is None:
                summary["unchanged"] += 1
                continue

            elapsed_days = (utcnow() - notified_at).days

            # Reminders
            for day in self.reminder_days:
                if elapsed_days >= day and day not in item.get("reminders_sent", []):
                    resource = _item_to_resource(item)
                    if self.notifier.notify(resource, self.grace_days,
                                            reminder_day=day):
                        self.repo.add_reminder(resource_id, region, day)
                        summary["reminders_sent"] += 1

            # Grace expiry -> PENDING_APPROVAL
            if elapsed_days >= self.grace_days:
                if self.repo.update_state(resource_id, region,
                                          "PENDING_APPROVAL",
                                          expected_state="NOTIFIED"):
                    summary["moved_to_pending"] += 1
                else:
                    summary["unchanged"] += 1
            else:
                summary["unchanged"] += 1
        return summary

    # ------------------------------------------------------------------
    def approve(self, resource_id: str, region: str, actor: str = "manual") -> bool:
        """Manual approval: PENDING_APPROVAL or NOTIFIED -> APPROVED."""
        item = self.repo.get(resource_id, region)
        if item is None:
            return False
        if item.get("protected") or item.get("environment") == "production":
            logger.warning("Refusing approval for protected/production %s",
                           resource_id)
            return False
        state = item.get("state")
        if state not in ("PENDING_APPROVAL", "NOTIFIED"):
            logger.info("%s is in state %s; cannot approve", resource_id, state)
            return False
        return self.repo.update_state(resource_id, region, "APPROVED",
                                      expected_state=state,
                                      extra_fields={"approved_by": actor})

    def reject(self, resource_id: str, region: str,
               actor: str = "manual") -> bool:
        """Owner says keep it: any active state -> REJECTED (no cleanup)."""
        item = self.repo.get(resource_id, region)
        if item is None:
            return False
        state = item.get("state")
        if state in ("CLEANED_UP", "REJECTED", "APPROVED"):
            return False
        return self.repo.update_state(resource_id, region, "REJECTED",
                                      expected_state=state,
                                      extra_fields={"rejected_by": actor})


def _item_to_resource(item: dict[str, Any]) -> Resource:
    """Rebuild a Resource from a DynamoDB item (for reminder messages)."""
    return Resource(
        resource_id=item["resource_id"],
        resource_type=item.get("resource_type", "unknown"),
        region=item.get("region", "unknown"),
        size_gb=float(item.get("size_gb", 0.0)),
        extra=item.get("extra", {}),
        reason=item.get("reason", ""),
        evidence=item.get("evidence", []),
        owner=item.get("owner", "unknown"),
        environment=item.get("environment", "unknown"),
        protected=bool(item.get("protected", False)),
        estimated_monthly_cost=float(item.get("estimated_monthly_cost", 0.0)),
    )