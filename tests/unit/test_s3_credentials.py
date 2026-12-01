"""AWS S3 without configured keys signs with AWS's own credentials (the environment's, else the instance's or ECS
task's role), not as an anonymous caller. Before, empty keys were passed as they were: every request was unsigned
and S3 answered AccessDenied at startup, so document uploads and the files endpoint ran without storage on ECS."""

import pytest

pytest.importorskip("minio")

from minio.credentials import ChainedProvider, EnvAWSProvider, IamAwsProvider  # noqa: E402

import vitalgraph.storage.s3_file_manager as fm  # noqa: E402


@pytest.fixture
def made(monkeypatch):
    calls = []

    class FakeMinio:
        def __init__(self, endpoint, **kw):
            calls.append((endpoint, kw))

        def bucket_exists(self, name):
            return True

    monkeypatch.setattr(fm, "Minio", FakeMinio)
    return calls


def test_aws_without_keys_uses_the_environment_then_the_role(made):
    fm.S3FileManager(endpoint_url=None, bucket_name="vital-saas-test-vitalgraph-files", region="us-east-1")
    (endpoint, kw), = made
    assert endpoint == "s3.us-east-1.amazonaws.com" and kw["region"] == "us-east-1" and kw["secure"] is True
    assert "access_key" not in kw and isinstance(kw["credentials"], ChainedProvider)
    kinds = [type(p) for p in kw["credentials"]._providers]
    assert kinds == [EnvAWSProvider, IamAwsProvider]


def test_aws_with_keys_signs_with_them(made):
    fm.S3FileManager(endpoint_url=None, access_key_id="AKIAEXAMPLE", secret_access_key="s", bucket_name="b", region="eu-west-1")
    (endpoint, kw), = made
    assert endpoint == "s3.eu-west-1.amazonaws.com" and kw["access_key"] == "AKIAEXAMPLE" and kw["secret_key"] == "s"
    assert "credentials" not in kw


def test_minio_is_unchanged(made):
    fm.S3FileManager(endpoint_url="http://minio:9000", access_key_id="minioadmin", secret_access_key="minioadmin",
                     bucket_name="b", use_ssl=False)
    (endpoint, kw), = made
    assert endpoint == "minio:9000" and kw == {"access_key": "minioadmin", "secret_key": "minioadmin", "secure": False}
