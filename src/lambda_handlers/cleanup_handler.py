"""Lambda handler: scheduled cleanup + approval intake.

Two modes, selected by the event shape:

1. Scheduled run (EventBridge): cleans every APPROVED item past its grace
   period. Dry-run by default.
2. Approval message (SNS -> Lambda, e.g. an owner replies "approve" or
   "reject" from an email/SNS subscription, or an ops tool posts JSON):
   {"action": "approve"|"reject", "resource_id": "...", "region": "..."}

Never deletes protected or production resources, and revalidates every
resource against live AWS state before acting.
"""

from __future__ import annotations

from typing import Any

from src.monitoring.logger import get_logger
from src.services import Services
from src.settings import load_config

logger = get_logger("cleanup_handler")

_services: Services | None = None


def _get_services() -> Services:
    global _services
    if _services is None:
        _services = Services(load_config())
    return _services


def _handle_approval(event: dict[str, Any], services: Services) -> dict[str, Any]:
    action = str(event.get("action", "")).lower()
    resource_id = event.get("resource_id", "")
    region = event.get("region", "")
    actor = event.get("actor", "api")

    if action not in ("approve", "reject") or not resource_id or not region:
        return {"statusCode": 400,
                "error": "expected {action: approve|reject, resource_id, region}"}

    services.audit.log(f"APPROVAL_{action.upper()}", resource_id,
                       event.get("resource_type", "unknown"), region,
                       {"actor": actor})
    if action == "approve":
        ok = services.lifecycle.approve(resource_id, region, actor=actor)
    else:
        ok = services.lifecycle.reject(resource_id, region, actor=actor)
    return {"statusCode": 200 if ok else 409, "ok": ok,
            "resource_id": resource_id, "action": action}


def _unwrap_sns(event: dict[str, Any]) -> dict[str, Any] | None:
    """Extract an approval JSON payload from an SNS-wrapped event, if present."""
    for record in event.get("Records", []):
        if record.get("EventSource") == "aws:sns":
            try:
                import json
                body = json.loads(record["Sns"]["Message"])
                if isinstance(body, dict) and body.get("action"):
                    return body
            except (KeyError, ValueError):
                continue
    return None


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    services = _get_services()

    if event.get("Records"):
        approval = _unwrap_sns(event)
    elif "action" in event:
        approval = event
    else:
        approval = None
    if isinstance(approval, dict):
        return _handle_approval(approval, services)

    # Scheduled cleanup run.
    summary = services.run_cleanup()
    logger.info("Cleanup run complete (dry_run=%s): %s",
                services.config.dry_run, summary)
    return {"statusCode": 200, "dry_run": services.config.dry_run,
            "summary": summary}