"""Tests for the S3 stale-bucket scanner.

moto does not expose bucket CreationDate through list_buckets, so bucket
metadata is patched into the response where age matters; object listing and
tagging use real moto S3.
"""

from datetime import timedelta
from unittest.mock import patch

from src.discovery import s3_scanner
from src.discovery.s3_scanner import scan_s3


def _tag(s3, bucket, tags):
    s3.put_bucket_tagging(Bucket=bucket, Tagging={"TagSet": [
        {"Key": k, "Value": v} for k, v in tags.items()]})


def _put_object(s3, bucket, key, body=b"data"):
    s3.put_object(Bucket=bucket, Key=key, Body=body)


def _patch_bucket_creation(s3, bucket_name, age_days):
    """Wrap list_buckets to inject a CreationDate moto doesn't return."""
    real = s3.list_buckets
    creation = s3_scanner.utcnow() - timedelta(days=age_days)

    def fake_list_buckets(**kwargs):
        resp = real(**kwargs)
        for b in resp.get("Buckets", []):
            if b["Name"] == bucket_name:
                b["CreationDate"] = creation
        return resp

    return patch.object(s3, "list_buckets", side_effect=fake_list_buckets)


def _age_objects(s3, age_days):
    """Patch list_objects_v2 so every object looks `age_days` old."""
    real = s3.list_objects_v2
    old = s3_scanner.utcnow() - timedelta(days=age_days)

    def fake_list(**kwargs):
        resp = real(**kwargs)
        for obj in resp.get("Contents", []):
            obj["LastModified"] = old
        return resp

    return patch.object(s3, "list_objects_v2", side_effect=fake_list)


def test_stale_bucket_flagged(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="old-project-bucket")
    _put_object(s3, "old-project-bucket", "file.txt")
    _tag(s3, "old-project-bucket",
         {"owner": "team-c", "environment": "staging"})

    with _patch_bucket_creation(s3, "old-project-bucket", 120), \
         _age_objects(s3, 100):
        results = scan_s3("us-east-1", s3, config)

    assert len(results) == 1
    resource = results[0]
    assert resource.resource_id == "old-project-bucket"
    assert resource.resource_type == "s3"
    assert resource.owner == "team-c"
    assert resource.environment == "staging"
    assert resource.last_modified is not None


def test_recent_bucket_not_flagged(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="new-project-bucket")
    _put_object(s3, "new-project-bucket", "file.txt")
    _tag(s3, "new-project-bucket", {"environment": "dev"})

    with _patch_bucket_creation(s3, "new-project-bucket", 10):
        assert scan_s3("us-east-1", s3, config) == []  # too young


def test_active_bucket_not_flagged(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="active-bucket")
    _put_object(s3, "active-bucket", "recent.txt")  # LastModified = now
    _tag(s3, "active-bucket", {"environment": "dev"})

    with _patch_bucket_creation(s3, "active-bucket", 200):
        assert scan_s3("us-east-1", s3, config) == []


def test_protected_bucket_never_flagged(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="precious-bucket")
    _put_object(s3, "precious-bucket", "keep.txt")
    _tag(s3, "precious-bucket",
         {"environment": "dev", "hygiene-protected": "true"})

    with _patch_bucket_creation(s3, "precious-bucket", 400), \
         _age_objects(s3, 400):
        assert scan_s3("us-east-1", s3, config) == []


def test_name_exclusion(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="team-logs")
    _tag(s3, "team-logs", {"environment": "dev"})

    with _patch_bucket_creation(s3, "team-logs", 400):
        assert scan_s3("us-east-1", s3, config) == []


def test_empty_old_bucket_uses_creation_date(aws_session, config):
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="empty-old-bucket")
    _tag(s3, "empty-old-bucket", {"environment": "dev"})

    with _patch_bucket_creation(s3, "empty-old-bucket", 200):
        results = scan_s3("us-east-1", s3, config)
    assert len(results) == 1
    assert any("empty" in e for e in results[0].evidence)


def test_disabled_by_config(aws_session, config):
    config.raw["s3"]["enabled"] = False
    s3 = aws_session.client("s3")
    s3.create_bucket(Bucket="whatever-bucket")
    assert scan_s3("us-east-1", s3, config) == []