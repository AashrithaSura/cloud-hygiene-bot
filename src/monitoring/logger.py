"""Structured JSON logging + CloudWatch custom metrics + audit trail.

* ``get_logger`` - console/JSON logger (Lambda captures stdout automatically).
* ``MetricsReporter`` - thin wrapper around cloudwatch.put_metric_data that
  never crashes the caller (metrics are best-effort).
* ``AuditLogger`` - append-only JSON lines to CloudWatch logs plus an
  in-memory buffer used by the dashboard/demo.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from typing import Any

from src.settings import Config


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if hasattr(record, "context"):
            payload.update(record.context)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def get_logger(name: str, config: Config | None = None) -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    level = getattr(logging, (config.get("monitoring.log_level", "INFO")
                              if config else "INFO").upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False
    return logger


class MetricsReporter:
    """Best-effort CloudWatch custom metrics."""

    def __init__(self, cloudwatch: Any, config: Config):
        self.cloudwatch = cloudwatch
        self.namespace = config.get("monitoring.metrics_namespace", "CloudHygieneBot")
        self.logger = get_logger("metrics")

    def put(self, metric_name: str, value: float, unit: str = "Count",
            dimensions: list[dict[str, str]] | None = None) -> None:
        try:
            self.cloudwatch.put_metric_data(
                Namespace=self.namespace,
                MetricData=[{
                    "MetricName": metric_name,
                    "Value": value,
                    "Unit": unit,
                    "Dimensions": dimensions or [],
                }],
            )
        except Exception:  # noqa: BLE001 - metrics must never break a scan
            self.logger.exception("Failed to publish metric %s", metric_name)


class AuditLogger:
    """Append-only audit entries; also writes JSON lines to CloudWatch logs."""

    def __init__(self, logger: logging.Logger | None = None):
        self.logger = logger or get_logger("audit")
        self.entries: list[dict[str, Any]] = []

    def log(self, action: str, resource_id: str, resource_type: str,
            region: str, details: dict[str, Any] | None = None,
            actor: str = "system") -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "resource_id": resource_id,
            "resource_type": resource_type,
            "region": region,
            "actor": actor,
            "details": details or {},
        }
        self.entries.append(entry)
        self.logger.info(json.dumps(entry, default=str),
                         extra={"context": {"audit": True}})