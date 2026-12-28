"""End-to-end tests for the Lambda handlers and the Services orchestration,
running the exact production code path against moto-mocked AWS.

Sample AWS payloads (EventBridge scheduled event, SNS approval envelope and
CloudWatch metric responses) live in tests/fixtures/.
"""

import json
from pathlib import Path
from unittest.mock import patch

from src.lambda_handlers import cleanup_handler, scan_handler
from src.services import Services
from tests.conftest import make_resource

FIXTURES = Path(__file__).parent / "fixtures"
DEV_TAGS = [{"Key": "environment", "Value": "dev"},
            {"Key": "owner", "Value": "team-a"}]


def _services(aws_session, config, monkeypatch=None, tmp_path=None) -> Services:
    if tmp_path is not None:
        config.raw.setdefault("monitoring", {})[
            "report_dir"] = str(tmp_path / "reports")
    return Services(config, session=aws_session)


def _seed_state(repo, resource, target_state: str) -> None:
    """Drive a resource through the legal state machine to target_state."""
    repo.upsert_discovered(resource)
    path = ["NOTIFIED", "PENDING_APPROVAL", "APPROVED"]
    current = "DISCOVERED"
    for state in path[:path.index(target_state) + 1]:
        repo.update_state(resource.resource_id, resource.region, state,
                          expected_state=current)
        current = state


# ----------------------------------------------------------------- scan handler
def test_scan_handler_discovers_notifies_and_reports(
        aws_session, dynamodb_tables, config, monkeypatch, tmp_path):
    config.raw["ebs"]["min_available_hours"] = 0
    ec2 = aws_session.client("ec2")
    volume = ec2.create_volume(
        AvailabilityZone="us-east-1a", Size=50, VolumeType="gp3",
        TagSpecifications=[{"ResourceType": "volume", "Tags": DEV_TAGS}])
    services = _services(aws_session, config, tmp_path=tmp_path)
    monkeypatch.setattr(scan_handler, "_services", services)

    event = json.loads((FIXTURES / "eventbridge_scan_event.json").read_text())
    result = scan_handler.lambda_handler(event, None)

    assert result["statusCode"] == 200
    assert result["discovered"] == 1
    assert result["eligible"] == 1
    assert result["estimated_monthly_savings_usd"] == 4.0  # 50 GiB * $0.08
    assert result["errors"] == []

    item = services.repo.get(volume["VolumeId"], "us-east-1")
    assert item["state"] == "NOTIFIED"
    assert item["notified_at"] is not None
    assert item["discovered_at"] is not None

    reports = list((tmp_path / "reports").glob("scan-report-*.json"))
    assert len(reports) == 1
    report = json.loads(reports[0].read_text())
    assert report["discovered"][0]["resource_id"] == volume["VolumeId"]
    assert report["estimated_monthly_savings_usd"] == 4.0


def test_rescan_does_not_duplicate_notifications(
        aws_session, dynamodb_tables, config, monkeypatch, tmp_path):
    config.raw["ebs"]["min_available_hours"] = 0
    ec2 = aws_session.client("ec2")
    ec2.create_volume(
        AvailabilityZone="us-east-1a", Size=50, VolumeType="gp3",
        TagSpecifications=[{"ResourceType": "volume", "Tags": DEV_TAGS}])
    services = _services(aws_session, config, tmp_path=tmp_path)
    monkeypatch.setattr(scan_handler, "_services", services)

    with patch.object(services.notifier, "notify",
                      wraps=services.notifier.notify) as spy:
        scan_handler.lambda_handler({}, None)
        scan_handler.lambda_handler({}, None)

    assert spy.call_count == 1  # second scan found it already NOTIFIED


# -------------------------------------------------------------- cleanup handler
def test_cleanup_handler_approval_from_sns_event(
        aws_session, dynamodb_tables, config, monkeypatch):
    services = _services(aws_session, config)
    _seed_state(services.repo, make_resource("vol-1", "ebs"), "NOTIFIED")
    monkeypatch.setattr(cleanup_handler, "_services", services)

    event = json.loads((FIXTURES / "sns_approval_event.json").read_text())
    result = cleanup_handler.lambda_handler(event, None)

    assert result["statusCode"] == 200
    assert result["ok"] is True
    assert services.repo.get("vol-1", "us-east-1")["state"] == "APPROVED"
    assert services.repo.get("vol-1", "us-east-1")["approved_at"] is not None


def test_cleanup_handler_reject_direct_event(
        aws_session, dynamodb_tables, config, monkeypatch):
    services = _services(aws_session, config)
    _seed_state(services.repo, make_resource("vol-2", "ebs"), "NOTIFIED")
    monkeypatch.setattr(cleanup_handler, "_services", services)

    result = cleanup_handler.lambda_handler(
        {"action": "reject", "resource_id": "vol-2", "region": "us-east-1"},
        None)

    assert result["statusCode"] == 200
    assert services.repo.get("vol-2", "us-east-1")["state"] == "REJECTED"


def test_cleanup_handler_rejects_malformed_approval(
        aws_session, dynamodb_tables, config, monkeypatch):
    services = _services(aws_session, config)
    monkeypatch.setattr(cleanup_handler, "_services", services)

    result = cleanup_handler.lambda_handler({"action": "nuke"}, None)
    assert result["statusCode"] == 400


def test_cleanup_handler_scheduled_run_is_dry_run_by_default(
        aws_session, dynamodb_tables, config, monkeypatch, tmp_path):
    services = _services(aws_session, config, tmp_path=tmp_path)
    _seed_state(services.repo, make_resource("vol-dry", "ebs"), "APPROVED")
    monkeypatch.setattr(cleanup_handler, "_services", services)

    result = cleanup_handler.lambda_handler({}, None)

    assert result["statusCode"] == 200
    assert result["dry_run"] is True
    assert result["summary"]["dry_run"] == 1
    assert result["summary"]["cleaned"] == 0


def test_cleanup_handler_scheduled_execute_removes_volume(
        aws_session, dynamodb_tables, config, monkeypatch, tmp_path):
    """Explicit execute mode through Services: volume with dev tags is
    revalidated, deleted, and moved to CLEANED_UP."""
    ec2 = aws_session.client("ec2")
    volume = ec2.create_volume(
        AvailabilityZone="us-east-1a", Size=10,
        TagSpecifications=[{"ResourceType": "volume", "Tags": DEV_TAGS}])
    config.raw["cleanup"]["dry_run"] = False   # explicit execute
    services = _services(aws_session, config, tmp_path=tmp_path)
    _seed_state(services.repo,
                make_resource(volume["VolumeId"], "ebs"), "APPROVED")
    monkeypatch.setattr(cleanup_handler, "_services", services)

    result = cleanup_handler.lambda_handler({}, None)

    assert result["dry_run"] is False
    assert result["summary"]["cleaned"] == 1
    assert services.repo.get(volume["VolumeId"], "us-east-1")["state"] \
        == "CLEANED_UP"
    assert ec2.describe_volumes()["Volumes"] == []