"""Tests for the grace-period lifecycle, DynamoDB repository, and notifier
duplicate suppression."""

from datetime import timedelta
from unittest.mock import MagicMock

from src.lifecycle.grace_period import GracePeriodManager
from src.notifications.notifier import Notifier
from src.storage.dynamodb_repository import DynamoDbRepository
from tests.conftest import make_resource, utcnow


def _repo(dynamodb_tables) -> DynamoDbRepository:
    return DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")


def _notifier() -> MagicMock:
    notifier = MagicMock(spec=Notifier)
    notifier.notify.return_value = True
    return notifier


# ------------------------------------------------------------- repository
def test_upsert_is_idempotent(dynamodb_tables):
    repo = _repo(dynamodb_tables)
    resource = make_resource("vol-1", "ebs")
    first = repo.upsert_discovered(resource)
    second = repo.upsert_discovered(resource)
    assert first["state"] == "DISCOVERED"
    assert second["version"] == first["version"] + 1  # metadata refreshed
    # Only one item exists.
    assert len(repo.list_resources()) == 1


def test_terminal_state_not_overwritten(dynamodb_tables):
    repo = _repo(dynamodb_tables)
    resource = make_resource("vol-1", "ebs")
    repo.upsert_discovered(resource)
    repo.update_state("vol-1", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    repo.update_state("vol-1", "us-east-1", "PENDING_APPROVAL",
                      expected_state="NOTIFIED")
    repo.update_state("vol-1", "us-east-1", "APPROVED",
                      expected_state="PENDING_APPROVAL")
    repo.upsert_discovered(resource)  # rediscovered
    item = repo.get("vol-1", "us-east-1")
    assert item["state"] == "APPROVED"  # unchanged


def test_conditional_update_prevents_double_transition(dynamodb_tables):
    repo = _repo(dynamodb_tables)
    resource = make_resource("vol-1", "ebs")
    repo.upsert_discovered(resource)
    assert repo.update_state("vol-1", "us-east-1", "NOTIFIED",
                             expected_state="DISCOVERED") is True
    # Second caller with stale expectation loses (idempotency).
    assert repo.update_state("vol-1", "us-east-1", "NOTIFIED",
                             expected_state="DISCOVERED") is False


def test_audit_entries_written(dynamodb_tables):
    repo = _repo(dynamodb_tables)
    repo.upsert_discovered(make_resource("vol-9", "ebs"))
    repo.update_state("vol-9", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    audit = repo.list_audit(resource_id="vol-9")
    actions = [e["action"] for e in audit]
    assert "DISCOVERED" in actions
    # Append-only: the later transition must not overwrite the earlier entry.
    assert "STATE->NOTIFIED" in actions


# -------------------------------------------------------------- lifecycle
def test_first_scan_notifies_and_moves_to_notified(dynamodb_tables, config):
    repo = _repo(dynamodb_tables)
    notifier = _notifier()
    manager = GracePeriodManager(repo, notifier, grace_days=7,
                                 reminder_days=[3, 6])
    resource = make_resource("vol-1", "ebs")

    state = manager.register_and_notify(resource)
    assert state == "NOTIFIED"
    notifier.notify.assert_called_once()
    assert repo.get("vol-1", "us-east-1")["state"] == "NOTIFIED"


def test_protected_resource_cancelled_without_notification(dynamodb_tables,
                                                            config):
    repo = _repo(dynamodb_tables)
    notifier = _notifier()
    manager = GracePeriodManager(repo, notifier, grace_days=7,
                                 reminder_days=[3, 6])
    resource = make_resource("vol-1", "ebs", protected=True)

    state = manager.register_and_notify(resource)
    assert state == "CANCELLED"
    notifier.notify.assert_not_called()


def test_no_duplicate_notification_on_rescan(dynamodb_tables, config):
    repo = _repo(dynamodb_tables)
    notifier = _notifier()
    manager = GracePeriodManager(repo, notifier, grace_days=7,
                                 reminder_days=[3, 6])
    resource = make_resource("vol-1", "ebs")

    manager.register_and_notify(resource)
    manager.register_and_notify(resource)  # second scan run
    assert notifier.notify.call_count == 1


def test_reminders_and_grace_expiry(dynamodb_tables, config):
    repo = _repo(dynamodb_tables)
    notifier = _notifier()
    manager = GracePeriodManager(repo, notifier, grace_days=7,
                                 reminder_days=[3, 6])

    # Seed a NOTIFIED item whose notification is 4 days old.
    repo.upsert_discovered(make_resource("vol-1", "ebs"))
    repo.update_state("vol-1", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    old = (utcnow() - timedelta(days=4)).isoformat()
    repo.table.update_item(
        Key={"resource_id": "vol-1", "region": "us-east-1"},
        UpdateExpression="SET notified_at = :t",
        ExpressionAttributeValues={":t": old})

    summary = manager.process_tracked()
    assert summary["reminders_sent"] == 1  # day-3 reminder due
    assert summary["moved_to_pending"] == 0  # only 4 days elapsed
    assert 3 in repo.get("vol-1", "us-east-1")["reminders_sent"]

    # Now push it past the grace period.
    very_old = (utcnow() - timedelta(days=8)).isoformat()
    repo.table.update_item(
        Key={"resource_id": "vol-1", "region": "us-east-1"},
        UpdateExpression="SET notified_at = :t",
        ExpressionAttributeValues={":t": very_old})
    summary = manager.process_tracked()
    assert summary["moved_to_pending"] == 1
    assert repo.get("vol-1", "us-east-1")["state"] == "PENDING_APPROVAL"


def test_approve_and_reject(dynamodb_tables, config):
    repo = _repo(dynamodb_tables)
    manager = GracePeriodManager(repo, _notifier(), grace_days=7,
                                 reminder_days=[3, 6])

    # Rejection path.
    repo.upsert_discovered(make_resource("vol-reject", "ebs"))
    repo.update_state("vol-reject", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    assert manager.reject("vol-reject", "us-east-1") is True
    assert repo.get("vol-reject", "us-east-1")["state"] == "REJECTED"
    # Rejected items cannot be approved afterwards.
    assert manager.approve("vol-reject", "us-east-1") is False

    # Approval path (from PENDING_APPROVAL).
    repo.upsert_discovered(make_resource("vol-approve", "ebs"))
    repo.update_state("vol-approve", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    repo.update_state("vol-approve", "us-east-1", "PENDING_APPROVAL",
                      expected_state="NOTIFIED")
    assert manager.approve("vol-approve", "us-east-1") is True
    assert repo.get("vol-approve", "us-east-1")["state"] == "APPROVED"


def test_production_item_cannot_be_approved(dynamodb_tables, config):
    repo = _repo(dynamodb_tables)
    manager = GracePeriodManager(repo, _notifier(), grace_days=7,
                                 reminder_days=[3, 6])
    repo.upsert_discovered(make_resource("vol-1", "ebs",
                                         environment="production"))
    repo.update_state("vol-1", "us-east-1", "NOTIFIED",
                      expected_state="DISCOVERED")
    assert manager.approve("vol-1", "us-east-1") is False


# --------------------------------------------------------------- notifier
def test_notifier_deduplicates_same_day():
    sns = MagicMock()
    notifier = Notifier(sns, {"sns_topic_arn": "", "slack_enabled": False})
    resource = make_resource("vol-1", "ebs")
    assert notifier.notify(resource, grace_days=7) is True
    assert notifier.notify(resource, grace_days=7) is False  # duplicate
    # A reminder is a different message class, so it is allowed.
    assert notifier.notify(resource, grace_days=7, reminder_day=3) is True


def test_notifier_includes_required_fields():
    sns = MagicMock()
    notifier = Notifier(sns, {"sns_topic_arn": "arn:aws:sns:us-east-1:1:t",
                              "slack_enabled": False})
    resource = make_resource("vol-1", "ebs")
    message = notifier.build_message(resource, grace_days=7)
    for field in ("resource_id", "resource_type", "region", "owner",
                  "reason", "estimated_monthly_cost_usd", "suggested_action",
                  "expires_at"):
        assert field in message
    notifier.notify(resource, grace_days=7)
    sns.publish.assert_called_once()