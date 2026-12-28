"""Shared pytest fixtures: fake AWS credentials, moto-backed clients, config."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from moto import mock_aws

from src.settings import Config

os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_SECURITY_TOKEN", "testing")
os.environ.setdefault("AWS_SESSION_TOKEN", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
# Force dry-run OFF only inside cleanup tests that ask for it explicitly;
# globally we keep execution impossible by accident.
os.environ.pop("CLEANUP_EXECUTE", None)


@pytest.fixture
def config() -> Config:
    return Config(raw={
        "scan": {
            "regions": ["us-east-1"],
            "allowed_environments": ["dev", "test", "staging"],
            "protected_tag_keys": ["do-not-delete", "hygiene-protected"],
            "protected_tag_values": ["true", "yes", "1"],
        },
        "ebs": {"enabled": True, "min_available_hours": 24},
        "rds": {
            "enabled": True,
            "idle_thresholds": {"max_avg_cpu_percent": 5.0,
                                "max_avg_connections": 3.0},
            "lookback_days": 14,
            "supported_engines": ["mysql", "postgres", "mariadb"],
        },
        "s3": {"enabled": True, "stale_days": 90,
               "min_bucket_age_days": 30,
               "name_exclude_patterns": ["*-logs"]},
        "pricing": {
            "default_region": "us-east-1",
            "ebs": {"gp3": 0.08, "gp2": 0.10},
            "rds": {"db.t3.micro": 0.017, "default_instance_hourly": 0.05},
            "s3": {"standard": 0.023},
        },
        "notifications": {"sns_topic_arn": "", "slack_enabled": False,
                          "reminder_days": [3, 6]},
        "lifecycle": {"grace_period_days": 7,
                      "table_name": "test-resources",
                      "audit_table_name": "test-audit"},
        "cleanup": {"dry_run": True, "archive_bucket": "test-archive",
                    "final_snapshot_prefix": "test-snapshot",
                    "never_delete_rds_patterns": ["prod"]},
        "monitoring": {"log_level": "INFO",
                       "metrics_namespace": "TestNamespace",
                       "report_dir": "reports-test"},
    })


@pytest.fixture
def aws_session():
    with mock_aws():
        session = boto3.session.Session(region_name="us-east-1")
        yield session


@pytest.fixture
def dynamodb_tables(aws_session, config):
    dynamodb = aws_session.resource("dynamodb")
    dynamodb.create_table(
        TableName=config.get("lifecycle.table_name"),
        KeySchema=[{"AttributeName": "resource_id", "KeyType": "HASH"},
                   {"AttributeName": "region", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "resource_id", "AttributeType": "S"},
            {"AttributeName": "region", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    dynamodb.create_table(
        TableName=config.get("lifecycle.audit_table_name"),
        KeySchema=[{"AttributeName": "resource_id", "KeyType": "HASH"},
                   {"AttributeName": "sort_key", "KeyType": "RANGE"}],
        AttributeDefinitions=[
            {"AttributeName": "resource_id", "AttributeType": "S"},
            {"AttributeName": "sort_key", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return dynamodb


def make_resource(resource_id: str, resource_type: str = "ebs",
                  region: str = "us-east-1", **overrides) -> "object":
    from src.models import Resource
    defaults = dict(size_gb=100.0, owner="team-test", environment="dev",
                    protected=False, reason="test discovery",
                    estimated_monthly_cost=8.0)
    defaults.update(overrides)
    return Resource(resource_id=resource_id, resource_type=resource_type,
                    region=region, **defaults)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)