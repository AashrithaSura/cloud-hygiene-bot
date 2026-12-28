#!/usr/bin/env python3
"""End-to-end demo of the Cloud Hygiene Bot against mocked AWS (moto).

Creates fake unattached EBS volumes, an idle RDS instance and a stale S3
bucket in us-east-1, then runs the FULL pipeline:

  scan -> notify -> reminders -> grace expiry -> approve -> cleanup

Dry-run cleanup first (nothing is touched), then a simulated execute run.
No AWS credentials or network access required.

Usage:
    python scripts/demo.py
"""

from __future__ import annotations

import json
import sys
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import boto3
from moto import mock_aws

from src.cleanup.cleanup_manager import build_cleanup_manager
from src.cost.estimator import CostEstimator
from src.discovery.ebs_scanner import scan_ebs
from src.discovery.rds_scanner import scan_rds
from src.discovery.s3_scanner import scan_s3
from src.lifecycle.grace_period import GracePeriodManager
from src.monitoring.logger import AuditLogger, get_logger
from src.notifications.notifier import Notifier
from src.settings import load_config
from src.storage.dynamodb_repository import DynamoDbRepository

logger = get_logger("demo")
REGION = "us-east-1"


def banner(text: str) -> None:
    print(f"\n{'=' * 70}\n{text}\n{'=' * 70}")


@mock_aws
def main() -> None:
    config = load_config()
    # Demo resources are created "just now"; disable the age gate so the
    # scan sees them (in production this stays at 24h).
    config.raw.setdefault("ebs", {})["min_available_hours"] = 0
    session = boto3.session.Session(region_name=REGION)
    ec2 = session.client("ec2", region_name=REGION)
    rds = session.client("rds", region_name=REGION)
    s3 = session.client("s3", region_name=REGION)
    dynamodb = session.resource("dynamodb")

    # ---------------------------------------------------------- fake AWS world
    banner("1. Creating simulated AWS resources (moto mocks)")
    ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=100, VolumeType="gp3",
                      TagSpecifications=[{"ResourceType": "volume", "Tags": [
                          {"Key": "owner", "Value": "team-payments"},
                          {"Key": "environment", "Value": "dev"},
                          {"Key": "Name", "Value": "abandoned-test-volume"}]}])
    ec2.create_volume(AvailabilityZone=f"{REGION}a", Size=500, VolumeType="gp2",
                      TagSpecifications=[{"ResourceType": "volume", "Tags": [
                          {"Key": "owner", "Value": "team-data"},
                          {"Key": "environment", "Value": "dev"},
                          {"Key": "do-not-delete", "Value": "true"}]}])
    rds.create_db_instance(
        DBInstanceIdentifier="analytics-sandbox-db",
        DBInstanceClass="db.t3.micro", Engine="mysql", AllocatedStorage=20,
        MasterUsername="admin", MasterUserPassword="Passw0rd123!",
        Tags=[{"Key": "owner", "Value": "team-analytics"},
              {"Key": "environment", "Value": "staging"}])
    s3.create_bucket(Bucket="old-marketing-site-assets")
    s3.put_object(Bucket="old-marketing-site-assets", Key="index.html",
                  Body=b"<h1>2024 site</h1>")
    s3.put_bucket_tagging(Bucket="old-marketing-site-assets",
                          Tagging={"TagSet": [
                              {"Key": "owner", "Value": "team-marketing"},
                              {"Key": "environment", "Value": "dev"}]})
    print("Created: 2 EBS volumes (1 protected), 1 RDS instance, "
          "1 stale S3 bucket")

    # Age the S3 bucket/object so the scanner sees it as stale.
    from src.discovery import s3_scanner
    old = s3_scanner.utcnow() - timedelta(days=120)
    creation = s3_scanner.utcnow() - timedelta(days=200)
    real_list_buckets = s3.list_buckets
    real_list_objects = s3.list_objects_v2

    def fake_list_buckets(**kw):
        resp = real_list_buckets(**kw)
        for b in resp.get("Buckets", []):
            if b["Name"] == "old-marketing-site-assets":
                b["CreationDate"] = creation
        return resp

    def fake_list_objects(**kw):
        resp = real_list_objects(**kw)
        for obj in resp.get("Contents", []):
            obj["LastModified"] = old
        return resp

    # Mock idle CloudWatch metrics for the RDS instance.
    cw = session.client("cloudwatch", region_name=REGION)
    idle_stats = [
        {"Datapoints": [{"Average": 0.8, "Timestamp": "t"}]},   # CPU
        {"Datapoints": [{"Average": 0.2, "Timestamp": "t"}]},   # connections
    ]
    call = {"n": 0}

    def fake_metrics(**kw):
        stats = idle_stats[call["n"] % 2]
        call["n"] += 1
        return stats

    # ------------------------------------------------------------- storage
    dynamodb.create_table(
        TableName="cloud-hygiene-resources",
        KeySchema=[{"AttributeName": "resource_id", "KeyType": "HASH"},
                   {"AttributeName": "region", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "resource_id", "AttributeType": "S"},
            {"AttributeName": "region", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")
    dynamodb.create_table(
        TableName="cloud-hygiene-audit",
        KeySchema=[{"AttributeName": "resource_id", "KeyType": "HASH"},
                   {"AttributeName": "sort_key", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "resource_id", "AttributeType": "S"},
            {"AttributeName": "sort_key", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST")
    repo = DynamoDbRepository(dynamodb, "cloud-hygiene-resources",
                              "cloud-hygiene-audit")
    audit = AuditLogger()

    # ------------------------------------------------------------ pipeline
    banner("2. Discovery scan (EBS + RDS + S3)")
    estimator = CostEstimator(config)
    resources = []
    resources += scan_ebs(REGION, ec2, config)
    with patch.object(cw, "get_metric_statistics", side_effect=fake_metrics):
        resources += scan_rds(REGION, rds, cw, config)
    with patch.object(s3, "list_buckets", side_effect=fake_list_buckets), \
         patch.object(s3, "list_objects_v2", side_effect=fake_list_objects):
        resources += scan_s3(REGION, s3, config)
    for r in resources:
        estimator.estimate(r)
        tag = "PROTECTED" if r.protected else r.environment
        print(f"  {r.resource_type.upper():4} {r.resource_id:32} "
              f"${r.estimated_monthly_cost:>7.2f}/mo  [{tag}]")
        print(f"       reason: {r.reason}")

    banner("3. Owner notification + 7-day grace period")
    notifier = Notifier(session.client("sns"), {  # topic empty -> log-only
        "sns_topic_arn": "", "slack_enabled": False})
    lifecycle = GracePeriodManager(repo, notifier,
                                   grace_days=config.grace_period_days,
                                   reminder_days=[3, 6])
    for r in resources:
        state = lifecycle.register_and_notify(r)
        print(f"  {r.resource_id:32} -> {state}")

    banner("4. Simulate 4 days passing -> day-3 reminder fires")
    _backdate(repo, "analytics-sandbox-db", days=4)
    print("  lifecycle summary:", lifecycle.process_tracked())

    banner("5. Simulate 8 days passing -> grace expired, PENDING_APPROVAL")
    _backdate(repo, "analytics-sandbox-db", days=8)
    summary = lifecycle.process_tracked()
    print("  lifecycle summary:", summary)

    banner("6. Owner approves eligible items (manual approval)")
    approved = []
    for r in resources:
        if r.protected or r.is_production:
            continue
        item = repo.get(r.resource_id, r.region)
        if item and item["state"] in ("NOTIFIED", "PENDING_APPROVAL"):
            if item["state"] == "NOTIFIED":
                repo.update_state(r.resource_id, r.region,
                                  "PENDING_APPROVAL",
                                  expected_state="NOTIFIED")
            if lifecycle.approve(r.resource_id, r.region,
                                 actor="owner-reply"):
                approved.append(r.resource_id)
    print(f"  approved: {approved}")
    for rid in approved:
        print(f"  {rid:32} state: "
              f"{repo.get(rid, REGION)['state']}")

    s3.create_bucket(Bucket="demo-hygiene-archive")
    config.raw.setdefault("cleanup", {})["archive_bucket"] = \
        "demo-hygiene-archive"

    banner("7. Cleanup run - DRY RUN (default, nothing deleted)")
    manager = build_cleanup_manager(repo, audit, dry_run=True,
                                    config=config.raw.get("cleanup", {}),
                                    ec2=ec2, rds=rds, s3=s3,
                                    app_config=config)
    print("  dry-run summary:", manager.cleanup_approved())

    banner("8. Cleanup run - EXECUTE (CLEANUP_EXECUTE=true, still mocked)")
    manager = build_cleanup_manager(repo, audit, dry_run=False,
                                    config=config.raw.get("cleanup", {}),
                                    ec2=ec2, rds=rds, s3=s3,
                                    app_config=config)
    print("  execute summary:", manager.cleanup_approved())
    state = repo.get("analytics-sandbox-db", REGION)["state"]
    print(f"  analytics-sandbox-db final state: {state}")
    snaps = rds.describe_db_snapshots(
        SnapshotType="manual")["DBSnapshots"]
    print(f"  final snapshots kept: "
          f"{[s['DBSnapshotIdentifier'] for s in snaps]}")

    banner("9. Audit trail (last entries)")
    for entry in repo.list_audit(limit=8):
        print(f"  {entry.get('sort_key', '')[:40]:42} {entry.get('action')}")

    banner("Demo complete - all steps ran against mocked AWS (moto).")


def _backdate(repo: DynamoDbRepository, resource_id: str, days: int) -> None:
    from datetime import datetime, timezone
    ts = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    repo.table.update_item(
        Key={"resource_id": resource_id, "region": REGION},
        UpdateExpression="SET notified_at = :t",
        ExpressionAttributeValues={":t": ts})


if __name__ == "__main__":
    main()