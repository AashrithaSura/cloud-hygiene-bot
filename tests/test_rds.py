"""Tests for the RDS idle-instance scanner.

CloudWatch metric responses are mocked (moto does not emit real RDS
metrics); the RDS API itself is moto-backed. Realistic sample responses
are stored in tests/fixtures/cloudwatch_*.json.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

from src.discovery.rds_scanner import scan_rds

FIXTURES = Path(__file__).parent / "fixtures"


def _create_db(rds, identifier="idle-db", engine="mysql",
               tags=None, instance_class="db.t3.micro"):
    tag_list = [{"Key": k, "Value": v} for k, v in (tags or {}).items()]
    rds.create_db_instance(
        DBInstanceIdentifier=identifier,
        DBInstanceClass=instance_class,
        Engine=engine,
        AllocatedStorage=20,
        MasterUsername="admin",
        MasterUserPassword="Passw0rd123!",
        Tags=tag_list,
    )


def _cw_with(avg_cpu: float, avg_conn: float) -> MagicMock:
    cw = MagicMock()
    cw.get_metric_statistics.side_effect = [
        {"Datapoints": [{"Average": avg_cpu, "Timestamp": "t"}]},
        {"Datapoints": [{"Average": avg_conn, "Timestamp": "t"}]},
    ]
    return cw


def test_idle_detection_with_sample_cloudwatch_responses(aws_session, config):
    """Uses the saved sample GetMetricStatistics responses (low CPU and
    low connections over four days) -> flagged idle."""
    rds = aws_session.client("rds")
    _create_db(rds, tags={"owner": "team-b", "environment": "dev"})
    cpu = json.loads((FIXTURES / "cloudwatch_cpu_response.json").read_text())
    conn = json.loads(
        (FIXTURES / "cloudwatch_connections_response.json").read_text())
    cw = MagicMock()
    cw.get_metric_statistics.side_effect = [cpu, conn]

    results = scan_rds("us-east-1", rds, cw, config)
    assert len(results) == 1
    assert any("avg CPU 0.85%" in e for e in results[0].evidence)
    assert any("avg connections 0.50" in e for e in results[0].evidence)


def test_idle_instance_detected(aws_session, config):
    rds = aws_session.client("rds")
    _create_db(rds, tags={"owner": "team-b", "environment": "dev"})
    cw = _cw_with(avg_cpu=1.2, avg_conn=0.5)

    results = scan_rds("us-east-1", rds, cw, config)
    assert len(results) == 1
    resource = results[0]
    assert resource.resource_id == "idle-db"
    assert resource.resource_type == "rds"
    assert resource.environment == "dev"
    assert resource.extra["instance_class"] == "db.t3.micro"
    assert any("avg CPU" in e for e in resource.evidence)


def test_busy_instance_not_flagged(aws_session, config):
    rds = aws_session.client("rds")
    _create_db(rds, identifier="busy-db",
               tags={"environment": "dev"})
    cw = _cw_with(avg_cpu=45.0, avg_conn=25.0)

    assert scan_rds("us-east-1", rds, cw, config) == []


def test_no_metric_data_not_flagged(aws_session, config):
    """No CloudWatch data is NOT proof of idleness."""
    rds = aws_session.client("rds")
    _create_db(rds, tags={"environment": "dev"})
    cw = MagicMock()
    cw.get_metric_statistics.return_value = {"Datapoints": []}

    assert scan_rds("us-east-1", rds, cw, config) == []


def test_production_database_never_flagged(aws_session, config):
    rds = aws_session.client("rds")
    _create_db(rds, identifier="prod-db",
               tags={"environment": "prod"})
    cw = _cw_with(avg_cpu=0.1, avg_conn=0.0)

    assert scan_rds("us-east-1", rds, cw, config) == []


def test_protected_database_never_flagged(aws_session, config):
    rds = aws_session.client("rds")
    _create_db(rds, identifier="kept-db",
               tags={"environment": "dev", "do-not-delete": "true"})
    cw = _cw_with(avg_cpu=0.1, avg_conn=0.0)

    assert scan_rds("us-east-1", rds, cw, config) == []


def test_unsupported_engine_skipped(aws_session, config):
    rds = aws_session.client("rds")
    _create_db(rds, engine="oracle-ee", tags={"environment": "dev"})
    cw = _cw_with(avg_cpu=0.1, avg_conn=0.0)

    assert scan_rds("us-east-1", rds, cw, config) == []


def test_metric_fetch_failure_is_safe(aws_session, config):
    """A CloudWatch outage must not crash the scan."""
    rds = aws_session.client("rds")
    _create_db(rds, tags={"environment": "dev"})
    cw = MagicMock()
    cw.get_metric_statistics.side_effect = RuntimeError("throttled")

    assert scan_rds("us-east-1", rds, cw, config) == []