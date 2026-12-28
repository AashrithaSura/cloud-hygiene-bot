"""Headless smoke test for the Streamlit dashboard.

Runs dashboard/app.py through streamlit.testing.AppTest against
moto-mocked DynamoDB (the dashboard reads the real config's table names),
and checks the KPIs, breakdown charts, tables and audit section render.
"""

import pytest

pytest.importorskip("streamlit")
pytest.importorskip("pandas")

from streamlit.testing.v1 import AppTest  # noqa: E402

from src.storage.dynamodb_repository import DynamoDbRepository  # noqa: E402
from tests.conftest import make_resource  # noqa: E402

APP_PATH = "dashboard/app.py"


def _create_prod_tables(aws_session):
    dynamodb = aws_session.resource("dynamodb")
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
    return DynamoDbRepository(dynamodb, "cloud-hygiene-resources",
                              "cloud-hygiene-audit")


def _seed(repo):
    # One EBS cleaned up, one RDS pending approval, one protected S3.
    ebs = make_resource("vol-1", "ebs", size_gb=100,
                        estimated_monthly_cost=8.0)
    repo.upsert_discovered(ebs)
    for state in ("NOTIFIED", "PENDING_APPROVAL", "APPROVED", "CLEANED_UP"):
        prev = {"NOTIFIED": "DISCOVERED", "PENDING_APPROVAL": "NOTIFIED",
                "APPROVED": "PENDING_APPROVAL",
                "CLEANED_UP": "APPROVED"}[state]
        repo.update_state("vol-1", "us-east-1", state, expected_state=prev)

    rds = make_resource("db-1", "rds", estimated_monthly_cost=14.41)
    repo.upsert_discovered(rds)
    for state in ("NOTIFIED", "PENDING_APPROVAL"):
        prev = "DISCOVERED" if state == "NOTIFIED" else "NOTIFIED"
        repo.update_state("db-1", "us-east-1", state, expected_state=prev)

    repo.upsert_discovered(make_resource("bucket-1", "s3",
                                         estimated_monthly_cost=1.15,
                                         protected=True))


def test_dashboard_renders_with_tracked_resources(aws_session):
    repo = _create_prod_tables(aws_session)
    _seed(repo)

    at = AppTest.from_file(APP_PATH, default_timeout=60).run()

    assert not at.exception
    assert not at.error  # no connection-error banner
    assert "Cloud Hygiene" in at.title[0].value
    # 4 headline KPIs rendered.
    assert len(at.metric) == 4
    # Resources table + audit table.
    assert len(at.dataframe) >= 2
    assert len(at.dataframe[0].value) == 3  # all three tracked resources


def test_dashboard_renders_empty_state(aws_session):
    _create_prod_tables(aws_session)

    at = AppTest.from_file(APP_PATH, default_timeout=60).run()

    assert not at.exception
    assert not at.error
    assert any("No resources tracked yet" in i.value for i in at.info)