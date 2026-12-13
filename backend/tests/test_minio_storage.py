"""Unit and integration-style tests for MinIO / Silo S3-compatible StorageManager behaviour."""

from types import SimpleNamespace

import pytest
from minio.error import S3Error

from app.core import storage as storage_mod
from app.core.storage import (
    StorageConfigurationError,
    StorageManager,
    StorageUnavailableError,
)


def _s3_error(code: str, message: str = "S3 error") -> S3Error:
    return S3Error(
        code=code,
        message=message,
        resource="/aicte-documents",
        request_id="req-test-1",
        host_id="host-test-1",
        response=SimpleNamespace(status=409 if code.startswith("BucketAlready") else 403, headers={}),
    )


class FakeMinioClient:
    """In-memory MinIO-compatible fake to test endpoint init, BucketAlreadyOwnedByYou, auth, and object ops."""

    def __init__(self, endpoint: str, access_key: str, secret_key: str, secure: bool = False):
        self.endpoint = endpoint
        self.access_key = access_key
        self.secret_key = secret_key
        self.secure = secure
        self.buckets: set[str] = set()
        self.objects: dict[tuple[str, str], tuple[bytes, str]] = {}
        self.simulate_race_owned = False
        self.fail_auth = False
        self.fail_connect = False

    def _guard(self) -> None:
        if self.fail_connect:
            raise ConnectionError("Connection refused to minio:9000")
        if self.fail_auth or self.access_key == "bad_key":
            raise _s3_error("InvalidAccessKeyId", "The AWS Access Key Id you provided does not exist.")

    def bucket_exists(self, bucket: str) -> bool:
        self._guard()
        if self.simulate_race_owned:
            return False
        return bucket in self.buckets

    def make_bucket(self, bucket: str) -> None:
        self._guard()
        if self.simulate_race_owned or bucket in self.buckets:
            self.buckets.add(bucket)
            raise _s3_error("BucketAlreadyOwnedByYou", "Your previous request to create the named bucket succeeded.")
        self.buckets.add(bucket)

    def put_object(self, bucket_name: str, object_name: str, data, length: int, content_type: str = "application/octet-stream"):
        self._guard()
        self.objects[(bucket_name, object_name)] = (data.read(length), content_type)

    def stat_object(self, bucket: str, key: str):
        self._guard()
        if (bucket, key) not in self.objects:
            raise _s3_error("NoSuchKey", "Not found")
        payload, ctype = self.objects[(bucket, key)]
        return SimpleNamespace(size=len(payload), content_type=ctype, etag='"etag-123"')

    def get_object(self, bucket: str, key: str):
        self._guard()
        if (bucket, key) not in self.objects:
            raise _s3_error("NoSuchKey", "Not found")
        payload, _ = self.objects[(bucket, key)]
        return SimpleNamespace(read=lambda: payload, close=lambda: None, release_conn=lambda: None)

    def remove_object(self, bucket: str, key: str):
        self._guard()
        self.objects.pop((bucket, key), None)


def _new_mgr(monkeypatch, tmp_path, *, endpoint="http://minio:9000", access_key="minio_admin", secret_key="minio_secret", require=True, fake_factory=None):
    monkeypatch.setattr(storage_mod.settings, "ENVIRONMENT", "development")
    monkeypatch.setattr(storage_mod.settings, "USE_MINIO", True)
    monkeypatch.setattr(storage_mod.settings, "REQUIRE_MINIO", require)
    monkeypatch.setattr(storage_mod.settings, "MINIO_ENDPOINT", endpoint)
    monkeypatch.setattr(storage_mod.settings, "MINIO_ACCESS_KEY", access_key)
    monkeypatch.setattr(storage_mod.settings, "MINIO_SECRET_KEY", secret_key)
    monkeypatch.setattr(storage_mod.settings, "MINIO_BUCKET", "aicte-documents")
    monkeypatch.setattr(storage_mod.settings, "MINIO_SECURE", False)
    monkeypatch.setattr(storage_mod, "HAS_MINIO", True)
    monkeypatch.setattr(storage_mod, "IS_WORKERS", False)
    if fake_factory is not None:
        monkeypatch.setattr(storage_mod, "Minio", fake_factory)

    mgr = StorageManager.__new__(StorageManager)
    mgr.bucket = "aicte-documents"
    mgr.r2_bucket = ""
    mgr.local_dir = str(tmp_path / "vault")
    mgr.client = None
    mgr.r2_client = None
    mgr._minio_verified = False
    mgr._last_minio_error = None
    return mgr


def test_minio_endpoint_parsing_and_bucket_creation(monkeypatch, tmp_path):
    created: list[FakeMinioClient] = []

    def factory(ep, access_key, secret_key, secure=False):
        inst = FakeMinioClient(ep, access_key, secret_key, secure=secure)
        created.append(inst)
        return inst

    mgr = _new_mgr(monkeypatch, tmp_path, endpoint="http://minio:9000", fake_factory=factory)
    status = mgr.check_minio_connection()

    assert status["connected"] is True
    assert status["backend"] == "minio"
    assert status["endpoint"] == "http://minio:9000"
    assert created[0].endpoint == "minio:9000"
    assert created[0].secure is False
    assert "aicte-documents" in created[0].buckets


def test_minio_existing_bucket_already_owned_is_idempotent(monkeypatch, tmp_path):
    def factory(ep, access_key, secret_key, secure=False):
        inst = FakeMinioClient(ep, access_key, secret_key, secure=secure)
        inst.simulate_race_owned = True
        return inst

    mgr = _new_mgr(monkeypatch, tmp_path, endpoint="http://minio:9000", fake_factory=factory)
    status = mgr.check_minio_connection()
    assert status["connected"] is True
    assert mgr.client is not None
    assert "aicte-documents" in mgr.client.buckets


def test_minio_invalid_credentials_raises_configuration_error(monkeypatch, tmp_path):
    mgr = _new_mgr(monkeypatch, tmp_path, access_key="bad_key", fake_factory=FakeMinioClient)
    with pytest.raises(StorageConfigurationError, match="authorization failed"):
        mgr.check_minio_connection()
    with pytest.raises(RuntimeError, match="Object storage"):
        mgr._require()


def test_minio_unavailable_refuses_disk_fallback(monkeypatch, tmp_path):
    def factory(ep, access_key, secret_key, secure=False):
        inst = FakeMinioClient(ep, access_key, secret_key, secure=secure)
        inst.fail_connect = True
        return inst

    mgr = _new_mgr(monkeypatch, tmp_path, fake_factory=factory, require=True)
    with pytest.raises(StorageUnavailableError, match="unreachable"):
        mgr._init_minio(retries=1, retry_delay=0.0)
    with pytest.raises(RuntimeError, match="Object storage"):
        mgr.upload_bytes(b"%PDF-1.4 test", "apps/1/doc.pdf", "application/pdf")


def test_minio_upload_head_download_and_delete(monkeypatch, tmp_path):
    fake = FakeMinioClient("minio:9000", "minio_admin", "minio_secret", secure=False)
    fake.buckets.add("aicte-documents")

    mgr = _new_mgr(monkeypatch, tmp_path, fake_factory=lambda *a, **kw: fake)
    mgr.client = fake
    mgr._minio_verified = True

    key = "applications/app-1/lease.pdf"
    payload = b"%PDF-1.4 sample payload bytes"
    assert mgr.upload_bytes(payload, key, "application/pdf") == key

    meta = mgr.head_object(key)
    assert meta is not None and meta["size"] == len(payload)
    assert mgr.get_bytes(key) == payload

    mgr.delete(key)
    assert mgr.head_object(key) is None
    with pytest.raises(FileNotFoundError):
        mgr.get_bytes(key)
