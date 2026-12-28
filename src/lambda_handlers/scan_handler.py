"""Lambda handler: scheduled resource scan (EventBridge -> scan).

Event payload (from EventBridge schedule) is ignored; the scan runs over all
configured regions. Emits a JSON summary that CloudWatch Logs keeps as the
invocation result, and writes a detailed report to the reports/ directory
(bundled with the Lambda layer or S3, depending on deployment choice).
"""

from __future__ import annotations

from typing import Any

from src.monitoring.logger import get_logger
from src.services import Services
from src.settings import load_config

logger = get_logger("scan_handler")

_services: Services | None = None


def _get_services() -> Services:
    global _services
    if _services is None:  # reuse across warm invocations
        _services = Services(load_config())
    return _services


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    services = _get_services()

    scan_report = services.run_scan()
    lifecycle_summary = services.run_lifecycle()

    logger.info("Scan complete: %d discovered, lifecycle %s",
                len(scan_report["discovered"]), lifecycle_summary)
    return {
        "statusCode": 200,
        "discovered": len(scan_report["discovered"]),
        "eligible": scan_report["eligible_count"],
        "estimated_monthly_savings_usd":
            scan_report["estimated_monthly_savings_usd"],
        "lifecycle": lifecycle_summary,
        "errors": scan_report["errors"],
    }