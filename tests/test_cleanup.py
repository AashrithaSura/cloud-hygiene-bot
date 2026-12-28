"""Tests for the safe cleanup manager (moto-backed EC2/RDS/S3).

No destructive test ever runs against real AWS: everything is inside
mock_aws, and dry-run is asserted as the default behavior.
"""

import pytest

from src.cleanup.cleanup_manager import CleanupManager
from src.monitoring.logger import AuditLogger
from tests.conftest import make_resource

DEV_TAGS = [{"Key": "environment", "Value": "dev"},
            {"Key": "owner", "Value": "team-test"}]


def _manager(repo, audit, *, dry_run=True, archive_bucket="test-archive",
             ec2=None, rds=None, s3=None, app_config=None):
    return CleanupManager(
        repo=repo, audit=audit, dry_run=dry_run,
        archive_bucket=archive_bucket,
        final_snapshot_prefix="test-snapshot",
        never_delete_rds_patterns=["prod"],
        clients={"ec2": ec2, "rds": rds, "s3": s3},
        app_config=app_config,
    )


def _seed_approved(repo, resource, **overrides):
    repo.upsert_discovered(resource)
    repo.update_state(resource.resource_id, resource.region, "NOTIFIED",
                      expected_state="DISCOVERED")
    repo.update_state(resource.resource_id, resource.region,
                      "PENDING_APPROVAL", expected_state="NOTIFIED")
    repo.update_state(resource.resource_id, resource.region, "APPROVED",
                      expected_state="PENDING_APPROVAL")


def _create_volume(ec2, tags=None):
    """Unattached volume tagged as dev (live-tag revalidation requires it)."""
    return ec2.create_volume(
        AvailabilityZone="us-east-1a", Size=10, VolumeType="gp3",
        TagSpecifications=[{"ResourceType": "volume",
                            "Tags": tags or DEV_TAGS}])


def _tag_bucket(s3, bucket, tags=None):
    s3.put_bucket_tagging(Bucket=bucket, Tagging={
        "TagSet": tags or DEV_TAGS})


# --------------------------------------------------------------------- EBS
def test_dry_run_does_not_delete(aws_session, dynamodb_tables, config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    resource = make_resource(volume["VolumeId"], "ebs")
    _seed_approved(repo, resource)

    manager = _manager(repo, AuditLogger(), dry_run=True, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["dry_run"] == 1
    assert summary["cleaned"] == 0
    # Volume still exists.
    state = ec2.describe_volumes(
        VolumeIds=[volume["VolumeId"]])["Volumes"][0]["State"]
    assert state == "available"
    # Still APPROVED (dry run must not transition state).
    item = repo.get(volume["VolumeId"], "us-east-1")
    assert item["state"] == "APPROVED"


def test_execute_deletes_unattached_volume(aws_session, dynamodb_tables,
                                           config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource(volume["VolumeId"], "ebs"))

    manager = _manager(repo, AuditLogger(), dry_run=False, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["cleaned"] == 1
    with pytest.raises(Exception):
        ec2.describe_volumes(VolumeIds=[volume["VolumeId"]])
    item = repo.get(volume["VolumeId"], "us-east-1")
    assert item["state"] == "CLEANED_UP"


def test_cleanup_idempotent_when_volume_deleted_externally(
        aws_session, dynamodb_tables, config):
    """Re-running cleanup after the resource is already gone is a safe
    no-op (CANCELLED via revalidation), never an error."""
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    vol_a = _create_volume(ec2)
    vol_b = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource(vol_a["VolumeId"], "ebs"))
    _seed_approved(repo, make_resource(vol_b["VolumeId"], "ebs"))

    # Someone deleted vol_a outside the bot before cleanup ran.
    ec2.delete_volume(VolumeId=vol_a["VolumeId"])

    manager = _manager(repo, AuditLogger(), dry_run=False, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["cleaned"] == 1     # vol_b deleted by the bot
    assert summary["cancelled"] == 1   # vol_a revalidated as gone
    assert summary["failed"] == 0
    assert repo.get(vol_a["VolumeId"], "us-east-1")["state"] == "CANCELLED"
    assert repo.get(vol_b["VolumeId"], "us-east-1")["state"] == "CLEANED_UP"


def test_protected_resource_never_deleted(aws_session, dynamodb_tables,
                                          config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource(volume["VolumeId"], "ebs",
                                       protected=True))

    manager = _manager(repo, AuditLogger(), dry_run=False, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["skipped"] == 1
    assert summary["cleaned"] == 0
    assert ec2.describe_volumes(
        VolumeIds=[volume["VolumeId"]])["Volumes"][0]["State"] == "available"


def test_live_protection_tag_added_during_grace_period_cancels_cleanup(
        aws_session, dynamodb_tables, config):
    """Owner tags the volume do-not-delete AFTER approval: the live-tag
    recheck must cancel the deletion."""
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource(volume["VolumeId"], "ebs"))

    ec2.create_tags(Resources=[volume["VolumeId"]], Tags=[
        {"Key": "do-not-delete", "Value": "true"}])

    manager = _manager(repo, AuditLogger(), dry_run=False, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["cancelled"] == 1
    assert summary["cleaned"] == 0
    assert ec2.describe_volumes(
        VolumeIds=[volume["VolumeId"]])["Volumes"][0]["State"] == "available"
    assert repo.get(volume["VolumeId"], "us-east-1")["state"] == "CANCELLED"


def test_revalidation_cancels_reattached_volume(aws_session,
                                               dynamodb_tables, config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource(volume["VolumeId"], "ebs"))

    # Owner re-attached the volume after approval (public API).
    instance = ec2.run_instances(ImageId="ami-0abcdef1234567890",
                                 MinCount=1, MaxCount=1)["Instances"][0]
    ec2.attach_volume(VolumeId=volume["VolumeId"],
                      InstanceId=instance["InstanceId"], Device="/dev/sdf")
    manager = _manager(repo, AuditLogger(), dry_run=False, ec2=ec2,
                       app_config=config)
    summary = manager.cleanup_approved()

    assert summary["cancelled"] == 1
    assert summary["cleaned"] == 0
    item = repo.get(volume["VolumeId"], "us-east-1")
    assert item["state"] == "CANCELLED"


# --------------------------------------------------------------------- RDS
def test_rds_cleanup_takes_final_snapshot_first(aws_session,
                                                dynamodb_tables, config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    rds = aws_session.client("rds")
    rds.create_db_instance(
        DBInstanceIdentifier="idle-test-db", DBInstanceClass="db.t3.micro",
        Engine="mysql", AllocatedStorage=20,
        MasterUsername="admin", MasterUserPassword="Passw0rd123!",
        Tags=DEV_TAGS)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource("idle-test-db", "rds"))

    manager = _manager(repo, AuditLogger(), dry_run=False, rds=rds,
                       app_config=config)
    summary = manager.cleanup_approved()
    assert summary["cleaned"] == 1

    snapshots = rds.describe_db_snapshots(
        SnapshotType="manual")["DBSnapshots"]
    assert len(snapshots) == 1
    assert snapshots[0]["DBSnapshotIdentifier"].startswith("test-snapshot-")


def test_rds_name_rule_blocks_deletion(aws_session, dynamodb_tables, config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    rds = aws_session.client("rds")
    rds.create_db_instance(
        DBInstanceIdentifier="prod-like-db", DBInstanceClass="db.t3.micro",
        Engine="mysql", AllocatedStorage=20,
        MasterUsername="admin", MasterUserPassword="Passw0rd123!",
        Tags=DEV_TAGS)
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource("prod-like-db", "rds"))

    manager = _manager(repo, AuditLogger(), dry_run=False, rds=rds,
                       app_config=config)
    summary = manager.cleanup_approved()
    assert summary["skipped"] == 1
    assert summary["cleaned"] == 0


# --------------------------------------------------------------------- S3
def test_s3_cleanup_archives_then_deletes(aws_session, dynamodb_tables,
                                          config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="stale-test-bucket")
    s3.create_bucket(Bucket="test-archive")
    _tag_bucket(s3, "stale-test-bucket")
    s3.put_object(Bucket="stale-test-bucket", Key="a.txt", Body=b"hello")
    s3.put_object(Bucket="stale-test-bucket", Key="nested/b.txt",
                  Body=b"world")
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource("stale-test-bucket", "s3"))

    manager = _manager(repo, AuditLogger(), dry_run=False, s3=s3,
                       app_config=config)
    summary = manager.cleanup_approved()
    assert summary["cleaned"] == 1

    # Objects archived under "<bucket>/<YYYY>/<MM>/<DD>/" prefix.
    archived = s3.list_objects_v2(Bucket="test-archive")["Contents"]
    assert len(archived) == 2
    suffixes = {"/".join(o["Key"].split("/")[4:]) for o in archived}
    assert suffixes == {"a.txt", "nested/b.txt"}
    assert all(o["Key"].startswith("stale-test-bucket/") for o in archived)

    # Bucket deleted.
    with pytest.raises(Exception):
        s3.head_bucket(Bucket="stale-test-bucket")


def test_s3_cleanup_refuses_without_archive_bucket(aws_session,
                                                   dynamodb_tables, config):
    from src.storage.dynamodb_repository import DynamoDbRepository
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="no-archive-bucket")
    _tag_bucket(s3, "no-archive-bucket")
    s3.put_object(Bucket="no-archive-bucket", Key="a.txt", Body=b"x")
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource("no-archive-bucket", "s3"))

    manager = _manager(repo, AuditLogger(), dry_run=False,
                       archive_bucket="", s3=s3, app_config=config)
    summary = manager.cleanup_approved()
    assert summary["failed"] == 1
    # Bucket untouched.
    s3.head_bucket(Bucket="no-archive-bucket")


def test_s3_bucket_untagged_live_is_cancelled(aws_session, dynamodb_tables,
                                              config):
    """Someone removed the environment tag (or re-tagged to prod) during the
    grace period -> fail-safe: cancel, do not delete."""
    from src.storage.dynamodb_repository import DynamoDbRepository
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="retagged-bucket")
    _tag_bucket(s3, "retagged-bucket",
                tags=[{"Key": "environment", "Value": "prod"}])
    s3.create_bucket(Bucket="test-archive")
    repo = DynamoDbRepository(dynamodb_tables, "test-resources", "test-audit")
    _seed_approved(repo, make_resource("retagged-bucket", "s3"))

    manager = _manager(repo, AuditLogger(), dry_run=False, s3=s3,
                       app_config=config)
    summary = manager.cleanup_approved()
    assert summary["cancelled"] == 1
    assert summary["cleaned"] == 0
    s3.head_bucket(Bucket="retagged-bucket")