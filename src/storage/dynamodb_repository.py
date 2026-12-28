"""DynamoDB repository: resource tracking + audit log.

Tables
------
* ``<table_name>`` (PK: resource_id, SK: region) - one item per tracked
  resource with lifecycle state and timestamps.
* ``<audit_table_name>`` (PK: resource_id, SK: timestamp#action) - append-only
  audit entries for every state transition and cleanup action.

State machine (see src/lifecycle/grace_period.py):
    DISCOVERED -> NOTIFIED -> PENDING_APPROVAL -> APPROVED -> CLEANED_UP
                              (or REJECTED from PENDING_APPROVAL)
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from src.models import Resource, utcnow

logger = logging.getLogger(__name__)


def _dynamodb_safe(value: Any) -> Any:
    """DynamoDB rejects floats; convert to Decimal via str for exactness."""
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, dict):
        return {k: _dynamodb_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_dynamodb_safe(v) for v in value]
    return value

STATES = (
    "DISCOVERED", "NOTIFIED", "PENDING_APPROVAL",
    "APPROVED", "REJECTED", "CLEANED_UP", "CANCELLED",
)

# Allowed transitions of the lifecycle state machine. Anything else raises.
VALID_TRANSITIONS: dict[str, set[str]] = {
    "DISCOVERED": {"NOTIFIED", "CANCELLED"},
    # APPROVED from NOTIFIED = owner explicitly approved during the grace
    # period (early reply), so we don't make them wait for day 7.
    "NOTIFIED": {"PENDING_APPROVAL", "APPROVED", "REJECTED", "CANCELLED"},
    "PENDING_APPROVAL": {"APPROVED", "REJECTED", "CANCELLED"},
    "APPROVED": {"CLEANED_UP", "CANCELLED"},
    "REJECTED": set(),
    "CLEANED_UP": set(),
    "CANCELLED": set(),
}


def _iso(dt: datetime | str | None) -> str | None:
    """Tolerate both datetime objects and already-serialized ISO strings
    (DynamoDB returns strings)."""
    if dt is None:
        return None
    if isinstance(dt, str):
        return dt
    return dt.isoformat()


def _sort_key(prefix: str) -> str:
    return f"{prefix}#{utcnow().isoformat()}"


class DynamoDbRepository:
    def __init__(self, dynamodb_resource: Any, table_name: str,
                 audit_table_name: str):
        self.table = dynamodb_resource.Table(table_name)
        self.audit_table = dynamodb_resource.Table(audit_table_name)

    # ------------------------------------------------------------------
    # Resource items
    # ------------------------------------------------------------------
    def get(self, resource_id: str, region: str) -> dict[str, Any] | None:
        return self.table.get_item(
            Key={"resource_id": resource_id, "region": region}).get("Item")

    def upsert_discovered(self, resource: Resource) -> dict[str, Any]:
        """Insert a newly discovered resource, or refresh metadata of an
        existing NON-terminal item (never overwrite APPROVED/CLEANED_UP)."""
        now = utcnow()
        existing = self.get(resource.resource_id, resource.region)

        if existing and existing.get("state") in ("APPROVED", "CLEANED_UP",
                                                  "REJECTED"):
            logger.debug("Keeping terminal/existing state %s for %s",
                         existing["state"], resource.resource_id)
            return existing

        if existing:
            # Already tracked (DISCOVERED or mid-lifecycle): refresh
            # metadata only - NEVER reset the lifecycle state.
            refresh = {
                "resource_type": resource.resource_type,
                "owner": resource.owner,
                "environment": resource.environment,
                "protected": resource.protected,
                "size_gb": resource.size_gb,
                "extra": resource.extra,
                "reason": resource.reason,
                "evidence": resource.evidence,
                "estimated_monthly_cost": resource.estimated_monthly_cost,
                "last_seen_at": _iso(now),
                "version": int(existing.get("version", 0)) + 1,
            }
            self.table.update_item(
                Key={"resource_id": resource.resource_id,
                     "region": resource.region},
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}"
                                                    for k in refresh),
                ExpressionAttributeNames={f"#{k}": k for k in refresh},
                ExpressionAttributeValues={f":{k}": _dynamodb_safe(v)
                                           for k, v in refresh.items()},
                ConditionExpression="attribute_exists(resource_id)",
            )
            return {**existing, **refresh}

        item = {
            "resource_id": resource.resource_id,
            "region": resource.region,
            "resource_type": resource.resource_type,
            "state": "DISCOVERED",
            "owner": resource.owner,
            "environment": resource.environment,
            "protected": resource.protected,
            "size_gb": resource.size_gb,
            "extra": resource.extra,
            "reason": resource.reason,
            "evidence": resource.evidence,
            "estimated_monthly_cost": resource.estimated_monthly_cost,
            "grace_period_days": 0,  # set when NOTIFIED
            "discovered_at": _iso(resource.detected_at or now),
            "last_seen_at": _iso(now),
            "notified_at": None,
            "reminders_sent": [],
            "approved_at": None,
            "cleaned_up_at": None,
            "version": 1,
        }
        self.table.put_item(Item=_dynamodb_safe(item))
        self._audit("DISCOVERED", resource, {"state": "DISCOVERED"})
        return item

    def update_state(self, resource_id: str, region: str, new_state: str,
                     expected_state: str | None = None,
                     extra_fields: dict[str, Any] | None = None) -> bool:
        """Atomic conditional state transition with optimistic locking.

        Returns False when the item is missing or its state/version changed
        concurrently (idempotency: safe to retry).
        """
        if new_state not in STATES:
            raise ValueError(f"Unknown state: {new_state}")

        key = {"resource_id": resource_id, "region": region}
        item = self.get(resource_id, region)
        if item is None:
            logger.warning("update_state: %s/%s not found", resource_id, region)
            return False
        current = item.get("state")
        if new_state not in VALID_TRANSITIONS.get(current, set()):
            logger.warning("Illegal transition %s -> %s for %s",
                           current, new_state, resource_id)
            return False
        if expected_state and current != expected_state:
            logger.info("State conflict for %s: expected %s, found %s",
                        resource_id, expected_state, item.get("state"))
            return False

        updates = {
            "state": new_state,
            "version": int(item.get("version", 0)) + 1,
            "last_modified_at": _iso(utcnow()),
        }
        if new_state == "NOTIFIED":
            updates["notified_at"] = _iso(utcnow())
        if new_state == "APPROVED":
            updates["approved_at"] = _iso(utcnow())
        if new_state == "CLEANED_UP":
            updates["cleaned_up_at"] = _iso(utcnow())
        if extra_fields:
            updates.update(extra_fields)

        names = {f"#{k}": k for k in updates}
        values = {f":{k}": _dynamodb_safe(v) for k, v in updates.items()}
        condition = "attribute_exists(resource_id)"
        if expected_state:
            names["#state"] = "state"
            values[":expected"] = expected_state
            condition += " AND #state = :expected"

        try:
            self.table.update_item(
                Key=key,
                UpdateExpression="SET " + ", ".join(f"#{k} = :{k}" for k in updates),
                ExpressionAttributeNames=names,
                ExpressionAttributeValues=values,
                ConditionExpression=condition,
            )
        except self.table.meta.client.exceptions.ConditionalCheckFailedException:
            logger.info("Conditional update failed (concurrent change) for %s",
                        resource_id)
            return False

        resource_like = {**item, **updates}
        self._audit(f"STATE->{new_state}",
                    Resource(resource_id=resource_id, resource_type=item.get(
                        "resource_type", "?"), region=region),
                    {"from": item.get("state"), "to": new_state})
        return True

    def add_reminder(self, resource_id: str, region: str, day: int) -> None:
        item = self.get(resource_id, region) or {}
        reminders = item.get("reminders_sent", [])
        if day in reminders:
            return
        reminders.append(day)
        self.table.update_item(
            Key={"resource_id": resource_id, "region": region},
            UpdateExpression="SET reminders_sent = :r",
            ExpressionAttributeValues={":r": reminders},
            ConditionExpression="attribute_exists(resource_id)",
        )

    def list_resources(self, state: str | None = None,
                       resource_type: str | None = None) -> list[dict[str, Any]]:
        scan_kwargs: dict[str, Any] = {}
        if state:
            scan_kwargs["FilterExpression"] = "#s = :state"
            scan_kwargs["ExpressionAttributeNames"] = {"#s": "state"}
            scan_kwargs["ExpressionAttributeValues"] = {":state": state}
        items: list[dict[str, Any]] = []
        paginator = self.table.meta.client.get_paginator("scan")
        for page in paginator.paginate(TableName=self.table.name, **scan_kwargs):
            items.extend(page.get("Items", []))
        if resource_type:
            items = [i for i in items if i.get("resource_type") == resource_type]
        return items

    # ------------------------------------------------------------------
    # Audit
    # ------------------------------------------------------------------
    def list_audit(self, resource_id: str | None = None,
                   limit: int = 100) -> list[dict[str, Any]]:
        if resource_id:
            from boto3.dynamodb.conditions import Key
            client = self.audit_table.meta.client
            paginator = client.get_paginator("query")
            items = []
            for page in paginator.paginate(
                TableName=self.audit_table.name,
                KeyConditionExpression=Key("resource_id").eq(resource_id),
                Limit=limit,
            ):
                items.extend(page.get("Items", []))
        else:
            client = self.audit_table.meta.client
            paginator = client.get_paginator("scan")
            items = []
            for page in paginator.paginate(
                TableName=self.audit_table.name, Limit=limit):
                items.extend(page.get("Items", []))
        return sorted(items, key=lambda i: i.get("sort_key", ""), reverse=True)

    def _audit(self, action: str, resource: Resource,
               details: dict[str, Any]) -> None:
        try:
            self.audit_table.put_item(Item={
                "resource_id": resource.resource_id,
                "sort_key": _sort_key(action),
                "action": action,
                "resource_type": resource.resource_type,
                "region": resource.region,
                "actor": "system",
                "details": details,
                "ttl": int((utcnow() + timedelta(days=90)).timestamp()),
            })
        except Exception:  # noqa: BLE001 - audit failure must not stop work
            logger.exception("Failed to write audit entry for %s",
                             resource.resource_id)