"""Tests for the cost estimator."""

from src.cost.estimator import CostEstimator
from tests.conftest import make_resource


def test_ebs_cost(config):
    estimator = CostEstimator(config)
    resource = make_resource("vol-123", "ebs", size_gb=100,
                             extra={"volume_type": "gp3"})
    # 100 GiB * $0.08 = $8.00
    assert estimator.estimate(resource) == 8.0
    assert resource.estimated_monthly_cost == 8.0


def test_ebs_cost_volume_type_matters(config):
    estimator = CostEstimator(config)
    gp3 = make_resource("vol-a", "ebs", size_gb=100,
                        extra={"volume_type": "gp3"})
    gp2 = make_resource("vol-b", "ebs", size_gb=100,
                        extra={"volume_type": "gp2"})
    assert estimator.estimate(gp3) == 8.0
    assert estimator.estimate(gp2) == 10.0


def test_rds_cost_with_known_instance_class(config):
    estimator = CostEstimator(config)
    resource = make_resource("db-1", "rds", size_gb=20,
                             extra={"instance_class": "db.t3.micro",
                                    "multi_az": False})
    # 0.017/hr * 730 = 12.41 + 20 GiB * 0.10 = 2.00 -> 14.41
    assert estimator.estimate(resource) == 14.41


def test_rds_multi_az_doubles_instance_cost(config):
    estimator = CostEstimator(config)
    single = make_resource("db-a", "rds", size_gb=0,
                           extra={"instance_class": "db.t3.micro"})
    multi = make_resource("db-b", "rds", size_gb=0,
                          extra={"instance_class": "db.t3.micro",
                                 "multi_az": True})
    assert estimator.estimate(multi) == round(
        round(estimator.estimate(single), 2) * 2, 2)


def test_rds_unknown_instance_class_uses_default(config):
    estimator = CostEstimator(config)
    resource = make_resource("db-x", "rds", size_gb=0,
                             extra={"instance_class": "db.r7g.mega"})
    # default_instance_hourly 0.05 * 730 = 36.5
    assert estimator.estimate(resource) == 36.5


def test_s3_cost(config):
    estimator = CostEstimator(config)
    resource = make_resource("bucket-1", "s3", size_gb=500)
    # 500 * 0.023 = 11.5
    assert estimator.estimate(resource) == 11.5


def test_total_savings_excludes_protected_and_production(config):
    estimator = CostEstimator(config)
    eligible = make_resource("vol-1", "ebs", size_gb=100)
    protected = make_resource("vol-2", "ebs", size_gb=100, protected=True)
    prod = make_resource("vol-3", "ebs", size_gb=100,
                         environment="production")
    for r in (eligible, protected, prod):
        estimator.estimate(r)
    # Only the eligible one counts.
    assert estimator.total_monthly_savings([eligible, protected, prod]) == 8.0


def test_unknown_resource_type_defaults_to_zero(config):
    estimator = CostEstimator(config)
    resource = make_resource("thing", "lambda")
    assert estimator.estimate(resource) == 0.0