"""파일 저장소 버킷·CORS 설정 테스트."""

from types import SimpleNamespace
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.core import storage
from app.core.config import Settings


class _FakeS3:
    def __init__(self, *, bucket_exists: bool) -> None:
        self.bucket_exists = bucket_exists
        self.created_buckets: list[str] = []
        self.cors_calls: list[dict[str, Any]] = []

    def head_bucket(self, *, Bucket: str) -> None:  # noqa: N803
        if not self.bucket_exists:
            raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")

    def create_bucket(self, *, Bucket: str) -> None:  # noqa: N803
        self.created_buckets.append(Bucket)

    def put_bucket_cors(
        self,
        *,
        Bucket: str,  # noqa: N803
        CORSConfiguration: dict[str, Any],  # noqa: N803
    ) -> None:
        self.cors_calls.append({"Bucket": Bucket, "CORSConfiguration": CORSConfiguration})


def test_default_cors_origins_includes_vite_dev() -> None:
    s = Settings(_env_file=None)
    assert "http://localhost:5173" in s.cors_origin_list


def test_ensure_bucket_creates_and_sets_cors_when_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_s3 = _FakeS3(bucket_exists=False)
    fake_settings = SimpleNamespace(
        s3_bucket="capstone",
        cors_origin_list=["http://localhost:3000", "http://localhost:5173"],
    )
    monkeypatch.setattr(storage, "get_s3", lambda: fake_s3)
    monkeypatch.setattr(storage, "get_settings", lambda: fake_settings)

    storage.ensure_bucket()

    assert fake_s3.created_buckets == ["capstone"]
    assert len(fake_s3.cors_calls) == 1
    rule = fake_s3.cors_calls[0]["CORSConfiguration"]["CORSRules"][0]
    assert fake_s3.cors_calls[0]["Bucket"] == "capstone"
    assert rule["AllowedOrigins"] == ["http://localhost:3000", "http://localhost:5173"]
    assert rule["AllowedMethods"] == ["GET", "HEAD"]
    assert rule["AllowedHeaders"] == ["*"]
    assert "Content-Length" in rule["ExposeHeaders"]


def test_ensure_bucket_sets_cors_even_when_bucket_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_s3 = _FakeS3(bucket_exists=True)
    fake_settings = SimpleNamespace(
        s3_bucket="capstone",
        cors_origin_list=["http://localhost:5173"],
    )
    monkeypatch.setattr(storage, "get_s3", lambda: fake_s3)
    monkeypatch.setattr(storage, "get_settings", lambda: fake_settings)

    storage.ensure_bucket()

    assert fake_s3.created_buckets == []
    assert len(fake_s3.cors_calls) == 1


def test_ensure_bucket_cors_skips_when_origins_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_s3 = _FakeS3(bucket_exists=True)
    fake_settings = SimpleNamespace(s3_bucket="capstone", cors_origin_list=[])
    monkeypatch.setattr(storage, "get_s3", lambda: fake_s3)
    monkeypatch.setattr(storage, "get_settings", lambda: fake_settings)

    storage.ensure_bucket_cors()

    assert fake_s3.cors_calls == []
