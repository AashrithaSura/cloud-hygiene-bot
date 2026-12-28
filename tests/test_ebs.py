"""Tests for the EBS scanner (moto-backed, no real AWS calls)."""

from src.discovery.ebs_scanner import scan_ebs


def _create_volume(ec2, size=100, tags=None):
    kwargs = dict(AvailabilityZone="us-east-1a", Size=size, VolumeType="gp3")
    if tags:
        kwargs["TagSpecifications"] = [
            {"ResourceType": "volume", "Tags": tags}]
    return ec2.create_volume(**kwargs)


def test_finds_unattached_volume(aws_session, config):
    ec2 = aws_session.client("ec2")
    _create_volume(ec2, size=50,
                   tags=[{"Key": "owner", "Value": "team-a"},
                         {"Key": "environment", "Value": "dev"}])

    results = scan_ebs("us-east-1", ec2, config)
    # min_available_hours=24 and the volume was just created -> filtered out.
    assert results == []

    config.raw["ebs"]["min_available_hours"] = 0
    results = scan_ebs("us-east-1", ec2, config)
    assert len(results) == 1
    resource = results[0]
    assert resource.resource_type == "ebs"
    assert resource.size_gb == 50.0
    assert resource.owner == "team-a"
    assert resource.environment == "dev"
    assert not resource.protected
    assert "available" in resource.reason


def test_ignores_attached_volumes(aws_session, config):
    ec2 = aws_session.client("ec2")
    volume = _create_volume(ec2)
    # Attach the volume to a (moto-simulated) instance so its state
    # becomes "in-use" through the public API.
    instance = ec2.run_instances(ImageId="ami-0abcdef1234567890",
                                 MinCount=1, MaxCount=1)["Instances"][0]
    ec2.create_tags(Resources=[instance["InstanceId"]], Tags=[
        {"Key": "environment", "Value": "dev"}])
    ec2.attach_volume(VolumeId=volume["VolumeId"],
                      InstanceId=instance["InstanceId"], Device="/dev/sdf")
    config.raw["ebs"]["min_available_hours"] = 0

    results = scan_ebs("us-east-1", ec2, config)
    assert results == []


def test_protected_volume_flagged(aws_session, config):
    ec2 = aws_session.client("ec2")
    _create_volume(ec2, tags=[{"Key": "do-not-delete", "Value": "true"},
                              {"Key": "environment", "Value": "dev"}])
    config.raw["ebs"]["min_available_hours"] = 0

    results = scan_ebs("us-east-1", ec2, config)
    assert len(results) == 1
    assert results[0].protected is True


def test_production_volume_flagged(aws_session, config):
    ec2 = aws_session.client("ec2")
    _create_volume(ec2, tags=[{"Key": "environment", "Value": "prod"}])
    config.raw["ebs"]["min_available_hours"] = 0

    results = scan_ebs("us-east-1", ec2, config)
    assert len(results) == 1
    assert results[0].is_production is True
    assert results[0].environment == "production"


def test_disabled_by_config(aws_session, config):
    config.raw["ebs"]["enabled"] = False
    ec2 = aws_session.client("ec2")
    assert scan_ebs("us-east-1", ec2, config) == []