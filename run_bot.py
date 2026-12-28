#!/usr/bin/env python3
"""Local CLI runner - same code path as the Lambda handlers.

Usage:
    python run_bot.py scan                 # discover + notify + report
    python run_bot.py lifecycle            # reminders + grace expiry
    python run_bot.py cleanup              # clean APPROVED items (dry-run default)
    python run_bot.py approve <id> <region>
    python run_bot.py reject  <id> <region>
    python run_bot.py report               # print latest scan report
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from src.monitoring.logger import get_logger
from src.services import Services
from src.settings import load_config

logger = get_logger("cli")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Cloud Hygiene Bot CLI")
    parser.add_argument("command",
                        choices=["scan", "lifecycle", "cleanup",
                                 "approve", "reject", "report"])
    parser.add_argument("resource_id", nargs="?")
    parser.add_argument("region", nargs="?")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    args = parser.parse_args(argv)

    config = load_config(args.config)

    if args.command == "report":
        report_dir = Path(config.get("monitoring.report_dir", "reports"))
        reports = sorted(report_dir.glob("scan-report-*.json"))
        if not reports:
            print("No scan reports found. Run 'scan' first.")
            return 1
        print(reports[-1].read_text(encoding="utf-8"))
        return 0

    services = Services(config)

    if args.command == "scan":
        result = services.run_scan()
        print(json.dumps({
            "discovered": len(result["discovered"]),
            "eligible": result["eligible_count"],
            "estimated_monthly_savings_usd":
                result["estimated_monthly_savings_usd"],
        }, indent=2))
        for item in result["discovered"]:
            flag = "PROTECTED" if item["protected"] else item["environment"]
            print(f"  {item['resource_type'].upper():4} {item['resource_id']:30} "
                  f"{item['region']:12} ${item['estimated_monthly_cost']:>8}/mo "
                  f"[{flag}] -> {item['state']}")
        return 0

    if args.command == "lifecycle":
        print(json.dumps(services.run_lifecycle(), indent=2))
        return 0

    if args.command == "cleanup":
        summary = services.run_cleanup()
        mode = "DRY RUN" if config.dry_run else "EXECUTE"
        print(f"Cleanup ({mode}): {json.dumps(summary, indent=2)}")
        return 0

    # approve / reject
    if not args.resource_id or not args.region:
        parser.error("approve/reject require <resource_id> <region>")
    ok = (services.lifecycle.approve(args.resource_id, args.region)
          if args.command == "approve"
          else services.lifecycle.reject(args.resource_id, args.region))
    print(f"{args.command}: {'ok' if ok else 'not applied (see logs)'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())