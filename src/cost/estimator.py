"""Estimate monthly USD cost for discovered resources.

All prices come from config/config.yaml (per-resource-type tables with a
default-region fallback). These are ESTIMATES for prioritization - they are
not actual AWS billing figures. Actual savings depend on billing details
(savings plans, committed instance discounts, request charges, etc.).
"""

from __future__ import annotations

import logging
from typing import Any

from src.models import Resource
from src.settings import Config

logger = logging.getLogger(__name__)

HOURS_PER_MONTH = 730  # AWS pricing convention


class CostEstimator:
    def __init__(self, config: Config):
        self.config = config

    # ------------------------------------------------------------------
    def _region_price(self, section: str, key: str, default: Any = None) -> float:
        """Look up a price. Optional per-region override:
        pricing.<section>.<region>.<key>; otherwise the baseline
        pricing.<section>.<key>; otherwise the supplied default.

        Uses direct dict access because price keys (e.g. "db.t3.micro")
        contain dots and cannot go through the dot-path helper."""
        pricing = self.config.raw.get("pricing", {})
        section_cfg = pricing.get(section, {})
        region = pricing.get("default_region", "us-east-1")

        per_region = section_cfg.get(region)
        if isinstance(per_region, dict) and key in per_region:
            return float(per_region[key])
        if key in section_cfg and not isinstance(section_cfg[key], dict):
            return float(section_cfg[key])
        if default is None:
            raise KeyError(f"Missing price pricing.{section}.{key}")
        return float(default)

    # ------------------------------------------------------------------
    def estimate_ebs(self, resource: Resource) -> float:
        volume_type = resource.extra.get("volume_type", "gp3")
        price_per_gb = self._region_price("ebs", volume_type, default=0.08)
        return round(resource.size_gb * price_per_gb, 2)

    def estimate_rds(self, resource: Resource) -> float:
        instance_class = resource.extra.get("instance_class", "unknown")
        hourly = self._region_price("rds", instance_class,
                                    default=self.config.get(
                                        "pricing.rds.default_instance_hourly", 0.05))
        instance_cost = round(hourly * HOURS_PER_MONTH, 2)
        # Rough storage add-on at gp2 pricing.
        storage_price = self._region_price("ebs", "gp2", default=0.10)
        storage_cost = round(resource.size_gb * storage_price, 2)
        multiplier = 2 if resource.extra.get("multi_az") else 1
        return round((instance_cost * multiplier) + storage_cost, 2)

    def estimate_s3(self, resource: Resource) -> float:
        price_per_gb = self._region_price("s3", "standard", default=0.023)
        return round(resource.size_gb * price_per_gb, 2)

    # ------------------------------------------------------------------
    def estimate(self, resource: Resource) -> float:
        """Dispatch by resource type and cache the result on the resource."""
        try:
            cost = {
                "ebs": self.estimate_ebs,
                "rds": self.estimate_rds,
                "s3": self.estimate_s3,
            }[resource.resource_type](resource)
        except KeyError:
            logger.warning("No pricing for %s (%s); defaulting to 0",
                           resource.resource_type, resource.resource_id)
            cost = 0.0
        resource.estimated_monthly_cost = cost
        return cost

    def total_monthly_savings(self, resources: list[Resource]) -> float:
        """Sum over eligible (non-protected, non-production) resources only."""
        return round(sum(
            r.estimated_monthly_cost for r in resources
            if not r.protected and not r.is_production
        ), 2)