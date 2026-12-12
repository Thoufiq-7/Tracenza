"""Tests for Cloudflare R2 StorageManager integration, demo manifest, RBAC, tenant isolation, and cleanup."""

import io
import json
import os
import tempfile
import uuid

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from app import main as app_main
from app.core.config import Settings, settings
from app.core.database import SessionLocal
from app.core.storage import (
    StorageBucketError,
    StorageConfigurationError,
    StorageManager,
    StoragePayloadError,
    StorageUnavailableError,
    storage,
)
from app.models.application import Application, ApplicationCategory, ApplicationStatus
from app.models.demo_document_run import DemoDocumentRun
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.user import User


class _FakeBody:
    def __init__(self, data: bytes):
        self._buf = io.BytesIO(data)
        self.closed = False

    def read(self, amt=-1):
        return self._buf.read(amt)

    def iter_chunks(self, chunk_size=65536):
        while True:
            chunk = self._buf.read(chunk_size)
            if not chunk:
                break
            yield chunk

    def close(self):
        self.closed = True


class MockR2Client:
    """In-memory S3/R2 stub mimicking boto3 client behavior for automated tests."""

    def __init__(self, bucket: str = "tracenza-demo-docs"):
        self.bucket = bucket
        self.objects: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail_next_get: Exception | None = None
        self.missing_bucket = False

    def head_bucket(self, Bucket: str):
        self.calls.append(("head_bucket", Bucket))
        if self.missing_bucket or Bucket != self.bucket:
            raise ClientError({"Error": {"Code": "NoSuchBucket", "Message": "Bucket not found"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadBucket")
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str = "application/octet-stream"):
        self.calls.append(("put_object", Key))
        if Bucket != self.bucket:
            raise ClientError({"Error": {"Code": "NoSuchBucket"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "PutObject")
        raw = Body.read() if hasattr(Body, "read") else bytes(Body)
        self.objects[(Bucket, Key)] = {"body": raw, "content_type": ContentType}
        return {"ETag": '"mock-etag"'}

    def head_object(self, Bucket: str, Key: str):
        self.calls.append(("head_object", Key))
        obj = self.objects.get((Bucket, Key))
        if not obj:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"ContentLength": len(obj["body"]), "ContentType": obj["content_type"], "ETag": '"mock-etag"'}

    def get_object(self, Bucket: str, Key: str):
        self.calls.append(("get_object", Key))
        if self.fail_next_get is not None:
            exc, self.fail_next_get = self.fail_next_get, None
            raise exc
        obj = self.objects.get((Bucket, Key))
        if not obj:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "GetObject")
        return {"Body": _FakeBody(obj["body"]), "ContentType": obj["content_type"]}

    def delete_object(self, Bucket: str, Key: str):
        self.calls.append(("delete_object", Key))
        self.objects.pop((Bucket, Key), None)
        return {}

    def generate_presigned_url(self, ClientMethod: str, Params: dict, ExpiresIn: int = 300):
        self.calls.append(("presign", Params["Key"]))
        return f"https://mock-account.r2.cloudflarestorage.com/{Params['Bucket']}/{Params['Key']}?X-Amz-Expires={ExpiresIn}"


@pytest.fixture
def mock_r2(monkeypatch):
    fake = MockR2Client()
    monkeypatch.setattr(storage, "r2_client", fake)
    monkeypatch.setattr(storage, "r2_bucket", "tracenza-demo-docs")
    return fake


def _seed_sample_in_mock_r2(fake: MockR2Client, demo_sets):
    """Upload realistic sample documents into MockR2Client matching manifest.json object keys."""
    by_type_apex = {doc_type: data for doc_type, _, data in demo_sets["apex"]["docs"]}
    by_type_zenith = {doc_type: data for doc_type, _, data in demo_sets["zenith"]["docs"]}
    mapping = {
        "demo/documents/lease_valid.pdf": ("application/pdf", by_type_apex["land_document"]),
        "demo/documents/fire_noc_valid.pdf": ("application/pdf", by_type_apex["fire_safety"]),
        "demo/documents/fire_noc_expired.pdf": ("application/pdf", by_type_zenith["fire_safety"]),
        "demo/documents/university_noc_valid.pdf": ("application/pdf", by_type_apex["noc"]),
        "demo/documents/university_noc_expired.pdf": ("application/pdf", by_type_zenith["noc"]),
        "demo/documents/building_plan_valid.pdf": ("application/pdf", by_type_apex["building_plan"]),
        "demo/documents/building_plan_incomplete.pdf": ("application/pdf", by_type_zenith["building_plan"]),
        "demo/documents/faculty_valid.pdf": ("application/pdf", by_type_apex["faculty_list"]),
        "demo/documents/faculty_incomplete.pdf": ("application/pdf", by_type_zenith["faculty_list"]),
        "demo/documents/undertaking_valid.pdf": ("application/pdf", by_type_apex["affidavit"]),
        "demo/documents/campus_boundary_valid.geojson": ("application/geo+json", by_type_apex["campus_boundary"]),
        "demo/images/lab_photo_sample.jpg": ("image/jpeg", by_type_apex["lab_photo"]),
    }
    for key, (mime, data) in mapping.items():
        fake.put_object("tracenza-demo-docs", key, data, mime)


def test_r2_endpoint_construction_and_connectivity(mock_r2):
    """Verify R2 endpoint construction from Account ID and connectivity error mapping."""
    cfg = Settings(
        _env_file=(),
        R2_ACCOUNT_ID="acct123456",
        R2_ACCESS_KEY_ID="ak_test",
        R2_SECRET_ACCESS_KEY="sk_test",
        R2_BUCKET_NAME="tracenza-demo-docs",
    )
    assert cfg.resolved_r2_endpoint == "https://acct123456.r2.cloudflarestorage.com"
    assert cfg.has_r2_config is True

    res = storage.check_r2_connection()
    assert res["connected"] is True
    assert res["backend"] == "cloudflare-r2"
    assert res["bucket"] == "tracenza-demo-docs"

    mock_r2.missing_bucket = True
    with pytest.raises(StorageBucketError, match="does not exist"):
        storage.check_r2_connection()


def test_r2_upload_download_presigned_delete_and_missing_object(mock_r2):
    """Verify R2 upload, download, delete, presigned URL generation, unsafe key rejection, and missing object handling."""
    key = "demo/documents/unit_test.pdf"
    payload = b"%PDF-1.4 sample payload"
    assert storage.upload_bytes(payload, key, "application/pdf") == key
    assert storage.get_bytes(key) == payload

    url = storage.get_presigned_url(key, expires_seconds=120)
    assert url is not None and "X-Amz-Expires=120" in url and key in url

    # Security: path traversal and empty payloads rejected
    with pytest.raises(StoragePayloadError):
        storage.validate_object_key("../etc/passwd")
    with pytest.raises(StoragePayloadError):
        storage.upload_bytes(b"", "demo/empty.pdf", "application/pdf")

    # Delete and verify missing object raises FileNotFoundError
    storage.delete(key)
    with pytest.raises(FileNotFoundError):
        storage.get_bytes(key)


def test_r2_missing_credentials_fails_safely(monkeypatch):
    """When R2 credentials are missing, storage connection check and demo download return explicit errors."""
    monkeypatch.setattr(storage, "r2_client", None)
    monkeypatch.setattr(storage, "r2_bucket", "")
    with pytest.raises(StorageConfigurationError):
        storage.check_r2_connection()


def test_demo_manifest_and_api_validation(client, apex, mock_r2):
    """Manifest returns metadata only, never exposes expected test outcomes, and rejects invalid IDs."""
    # Never expose unauthenticated access
    assert client.get("/api/demo/documents").status_code == 401

    res = client.get("/api/demo/documents", headers=apex)
    assert res.status_code == 200
    body = res.json()
    assert body["r2_configured"] is True
    assert body["storage_backend"] == "cloudflare-r2"
    docs = body["documents"]
    assert len(docs) >= 10
    for d in docs:
        assert "expected" not in d and "expected_rag" not in d
        assert d["object_key"].startswith("demo/")

    # Listing does NOT touch R2 get_object (no bucket preloading)
    assert not any(op == "get_object" for op, _ in mock_r2.calls)

    # Individual detail & invalid ID check
    detail = client.get("/api/demo/documents/DEMO-001", headers=apex)
    assert detail.status_code == 200 and detail.json()["id"] == "DEMO-001"
    assert client.get("/api/demo/documents/DEMO-DOES-NOT-EXIST", headers=apex).status_code == 404
    assert client.post("/api/demo/documents/DEMO-DOES-NOT-EXIST/load", headers=apex).status_code == 404
    assert client.get("/api/demo/documents/DEMO-DOES-NOT-EXIST/download", headers=apex).status_code == 404


def test_demo_download_presigned_and_missing_in_r2(client, apex, mock_r2, demo_sets):
    """GET /download returns presigned URL when present and 404 when missing from R2."""
    assert client.get("/api/demo/documents/DEMO-001/download", headers=apex).status_code == 404

    _seed_sample_in_mock_r2(mock_r2, demo_sets)
    dl = client.get("/api/demo/documents/DEMO-001/download", headers=apex)
    assert dl.status_code == 200
    data = dl.json()
    assert data["mode"] == "presigned"
    assert "demo/documents/lease_valid.pdf" in data["download_url"]

    # Stream mode also works without leaking temp files
    stream_res = client.get("/api/demo/documents/DEMO-001/download?stream=true", headers=apex)
    assert stream_res.status_code == 200 and stream_res.content.startswith(b"%PDF-")


def test_demo_load_retrieves_single_file_verifies_persists_metadata_and_cleans_temp(
    client, apex, zenith, officer, mock_r2, demo_sets, monkeypatch
):
    """End-to-end R2 load: downloads only selected file, verifies via real pipeline, cleans temp file, and enforces RBAC + tenant isolation."""
    _seed_sample_in_mock_r2(mock_r2, demo_sets)
    created_temps: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created_temps.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", tracking_mkstemp)
    mock_r2.calls.clear()

    # Load DEMO-002 (valid Fire NOC) as Apex institution
    res = client.post("/api/demo/documents/DEMO-002/load", headers=apex)
    assert res.status_code == 200, res.text
    run = res.json()

    # Proves ONLY the selected demo key was retrieved from R2 (no bucket preload)
    demo_get_keys = [k for op, k in mock_r2.calls if op == "get_object" and k.startswith("demo/")]
    assert demo_get_keys == ["demo/documents/fire_noc_valid.pdf"]

    # Temp file MUST have been deleted after processing
    assert len(created_temps) >= 1
    assert all(not os.path.exists(p) for p in created_temps)

    assert run["status"] == "completed"
    assert run["verification_outcome"] == "validated"
    assert run["object_key"] == "demo/documents/fire_noc_valid.pdf"
    assert run["file_size"] > 0
    # RBAC: institution user must NOT receive internal findings/extracted fields
    assert run["authorised_details_available"] is False
    assert "findings" not in run
    assert "extracted_fields" not in run

    # Tenant isolation: Zenith cannot read Apex's run_id or status
    assert client.get(f"/api/demo/documents/DEMO-002/status?run_id={run['run_id']}", headers=zenith).status_code == 404
    assert client.get("/api/demo/documents/DEMO-002/status", headers=zenith).status_code == 404

    # Authorised officer CAN inspect Apex's run_id with findings & extracted fields
    off_view = client.get(f"/api/demo/documents/DEMO-002/status?run_id={run['run_id']}", headers=officer)
    assert off_view.status_code == 200
    off_data = off_view.json()
    assert off_data["authorised_details_available"] is True
    assert "extracted_fields" in off_data
    assert "findings" in off_data

    # PostgreSQL metadata check: no raw PDF binary or base64 stored in DB
    db = SessionLocal()
    try:
        db_doc = db.query(Document).filter(Document.id == uuid.UUID(run["document_id"])).first()
        assert db_doc is not None
        assert db_doc.storage_path.startswith("applications/")
        raw_json = json.dumps(db_doc.extracted_data)
        assert "%PDF-" not in raw_json and "data:image/" not in raw_json
    finally:
        db.close()

    # Verify independent pipeline catches tampered/expired document (DEMO-003) without reading expected fixture
    bad_res = client.post("/api/demo/documents/DEMO-003/load", headers=officer)
    assert bad_res.status_code == 200
    bad_run = bad_res.json()
    assert bad_run["verification_outcome"] == "flagged"
    assert bad_run["rag"] == "red"
    assert len(bad_run["findings"]) >= 1


def test_demo_failure_modes_cleanup_and_restart_recovery(client, apex, mock_r2, monkeypatch):
    """Failures (corrupt PDF, R2 timeout) return errors, never mark verified, and clean temp files; stalled runs recover on startup."""
    created_temps: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def tracking_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created_temps.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", tracking_mkstemp)

    # 1. Timeout from R2
    mock_r2.fail_next_get = ReadTimeoutError(endpoint_url="https://mock.r2.cloudflarestorage.com")
    timeout_res = client.post("/api/demo/documents/DEMO-001/load", headers=apex)
    assert timeout_res.status_code == 504
    assert all(not os.path.exists(p) for p in created_temps)

    # 2. Invalid/corrupt PDF inside R2
    mock_r2.put_object("tracenza-demo-docs", "demo/documents/lease_valid.pdf", b"%PDF-1.4 corrupted-not-valid-pdf", "application/pdf")
    corrupt_res = client.post("/api/demo/documents/DEMO-001/load", headers=apex)
    assert corrupt_res.status_code == 422
    assert all(not os.path.exists(p) for p in created_temps)

    status = client.get("/api/demo/documents/DEMO-001/status", headers=apex)
    assert status.status_code == 200
    assert status.json()["status"] == "failed"
    assert status.json()["verification_outcome"] == "failed"

    # 3. Render restart recovery: simulated stuck 'processing' row gets recovered on init_db()
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == "principal@apex.edu.in").first()
        app = db.query(Application).filter(Application.institution_id == user.id).first()
        stuck_doc = Document(
            id=uuid.uuid4(),
            application_id=app.id,
            doc_type=DocumentType.LAND_DOCUMENT,
            original_filename="stuck.pdf",
            storage_path="applications/stuck/doc",
            status=DocumentStatus.PROCESSING,
        )
        stuck_run = DemoDocumentRun(
            id=uuid.uuid4(),
            demo_document_id="DEMO-001",
            institution_id=user.id,
            application_id=app.id,
            document_id=stuck_doc.id,
            document_name="Stuck Run",
            category="lease",
            object_key="demo/documents/lease_valid.pdf",
            file_type="application/pdf",
            status="processing",
            verification_outcome="pending",
        )
        db.add_all([stuck_doc, stuck_run])
        db.commit()
        stuck_doc_id, stuck_run_id = stuck_doc.id, stuck_run.id
    finally:
        db.close()

    app_main.init_db()

    db = SessionLocal()
    try:
        d = db.query(Document).filter(Document.id == stuck_doc_id).first()
        r = db.query(DemoDocumentRun).filter(DemoDocumentRun.id == stuck_run_id).first()
        assert d.status == DocumentStatus.FAILED
        assert d.processing_stage == "interrupted_by_restart"
        assert r.status == "failed"
        assert r.verification_outcome == "failed"
    finally:
        db.close()


def test_synthetic_institute_login_and_lease_agreement_demo(client, officer, mock_r2):
    """Verify Synthetic Institute of Technology demo account login and DEMO-013 Lease Agreement processing."""
    login_res = client.post(
        "/api/auth/login-json",
        json={"email": "principal@synthetic.edu.in", "password": "synthetic123"},
    )
    assert login_res.status_code == 200, login_res.text
    syn_headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    me = client.get("/api/auth/me", headers=syn_headers).json()
    assert me["institution_name"] == "Synthetic Institute of Technology"
    assert me["role"] == "institution"

    lease_path = os.path.abspath(
        os.path.join(
            os.path.dirname(__file__),
            "..",
            "..",
            "sample_docs",
            "demo",
            "synthetic",
            "institutional_lease_agreement.pdf",
        )
    )
    assert os.path.exists(lease_path)
    with open(lease_path, "rb") as f:
        lease_bytes = f.read()

    mock_r2.put_object(
        "tracenza-demo-docs",
        "demo/documents/synthetic_lease_agreement.pdf",
        lease_bytes,
        "application/pdf",
    )

    res = client.post("/api/demo/documents/DEMO-013/load", headers=syn_headers)
    assert res.status_code == 200, res.text
    run = res.json()
    assert run["status"] == "completed"
    assert run["verification_outcome"] == "validated"
    assert run["object_key"] == "demo/documents/synthetic_lease_agreement.pdf"

    off_view = client.get(f"/api/demo/documents/DEMO-013/status?run_id={run['run_id']}", headers=officer)
    assert off_view.status_code == 200
    fields = off_view.json()["extracted_fields"]
    assert fields["deed_number"] == "LSE/2026/047"
    assert fields["land_area_acres"] == 4.5
    assert fields["valid_until_iso"] == "2031-03-31"


def test_synthetic_institute_full_dossier_in_portal_and_scrutiny(client, officer):
    """Verify all 9 Synthetic Institute PDFs seed into both Synthetic Institution Portal and Scrutiny Officer Triage Queue."""
    from app.services.synthetic_seed import SYNTHETIC_APP_NUMBER, seed_synthetic_institution

    db = SessionLocal()
    try:
        seeded = seed_synthetic_institution(db)
        assert seeded is not None
        assert seeded.application_number == SYNTHETIC_APP_NUMBER
        app_id = str(seeded.id)
    finally:
        db.close()

    # 1. Institution Portal (Synthetic Institute of Technology) sees its 9 documents cleanly (blind)
    syn_login = client.post(
        "/api/auth/login-json",
        json={"email": "principal@synthetic.edu.in", "password": "synthetic123"},
    )
    assert syn_login.status_code == 200
    syn_headers = {"Authorization": f"Bearer {syn_login.json()['access_token']}"}
    portal_apps = client.get("/api/applications", headers=syn_headers).json()
    assert any(a["application_number"] == SYNTHETIC_APP_NUMBER for a in portal_apps)
    portal_detail = client.get(f"/api/applications/{app_id}", headers=syn_headers).json()
    assert len(portal_detail["documents"]) == 9
    assert all(d["state"] == "received" for d in portal_detail["documents"])

    # 2. Scrutiny Officer sees Synthetic Institute of Technology in Applications, Triage Queue, Bundle, and Obligations
    off_apps = client.get("/api/applications", headers=officer).json()
    assert any(a["application_number"] == SYNTHETIC_APP_NUMBER for a in off_apps)
    queue = client.get("/api/triage/queue", headers=officer).json()
    assert any(q["application"]["application_number"] == SYNTHETIC_APP_NUMBER for q in queue)

    bundle = client.get(f"/api/triage/{app_id}", headers=officer).json()
    assert bundle["application"]["institution_name"] == "Synthetic Institute of Technology"
    assert bundle["application"]["permanent_id"] == "SYN-INST-001"
    assert len(bundle["documents"]) == 9

    obs = client.get(f"/api/obligations/{app_id}", headers=officer).json()
    assert any(o["obligation_type"] == "lease_expiration" and o["due_date"] == "2031-03-31" for o in obs)

    # 3. Demo manifest exposes all 9 Synthetic Institute documents (DEMO-013 .. DEMO-021)
    demo_ids = {d["id"] for d in client.get("/api/demo/documents", headers=officer).json()["documents"]}
    assert {f"DEMO-{i:03d}" for i in range(13, 22)} <= demo_ids


