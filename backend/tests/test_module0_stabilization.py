"""Module 0 regression & stabilization tests for Tracenza."""

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.orm import sessionmaker

from app import main as app_main
from app.core.config import DEFAULT_SECRET, Settings, validate_production_config
from app.core.storage import StorageManager
from app.ml import forgery_detector as fd_mod
from app.ml import infrastructure_cv as cv_mod
from app.models.application import Application, ApplicationCategory, ApplicationStatus, WorkflowStage
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.obligation_alert import ObligationAlert
from app.models.user import User
from app.services import obligation_service as ob_mod
from app.services.validation_service import ValidationService


def test_production_never_seeds_demo_users(monkeypatch, tmp_path):
    """Demo accounts with default passwords must never be seeded when ENVIRONMENT=production."""
    db_file = tmp_path / "prod_seed_check.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    from app.core.database import sync_schema

    sync_schema(bind=engine)
    monkeypatch.setenv("SEED_DEMO", "true")
    monkeypatch.setattr(app_main.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(app_main, "SessionLocal", Session)
    monkeypatch.setattr(app_main, "sync_schema", lambda: None)

    fake_storage = SimpleNamespace(_require=lambda: None)
    import app.core.storage as storage_mod
    monkeypatch.setattr(storage_mod, "storage", fake_storage)

    app_main.init_db()

    db = Session()
    try:
        assert db.query(User).count() == 0
    finally:
        db.close()
        engine.dispose()


def test_production_persistence_guardrails():
    """Production configuration must fail safely when SQLite or ephemeral disk storage is configured."""
    # Default secret in production rejected
    with pytest.raises(RuntimeError, match="SECRET_KEY"):
        validate_production_config(
            Settings(_env_file=(), ENVIRONMENT="production", SECRET_KEY=DEFAULT_SECRET, DATABASE_URL="postgresql://u:p@db/app"),
            is_workers=False,
        )

    # SQLite in non-Workers production rejected
    with pytest.raises(RuntimeError, match="SQLite"):
        validate_production_config(
            Settings(_env_file=(), ENVIRONMENT="production", SECRET_KEY="real-prod-secret-key", DATABASE_URL="sqlite:///./prod.db"),
            is_workers=False,
        )

    # Disabling MinIO in non-Workers production rejected
    with pytest.raises(RuntimeError, match="ephemeral storage"):
        validate_production_config(
            Settings(
                _env_file=(),
                ENVIRONMENT="production",
                SECRET_KEY="real-prod-secret-key",
                DATABASE_URL="postgresql://u:p@db/app",
                USE_MINIO=False,
            ),
            is_workers=False,
        )

    # Valid production PostgreSQL + MinIO configuration passes
    validate_production_config(
        Settings(
            _env_file=(),
            ENVIRONMENT="production",
            SECRET_KEY="real-prod-secret-key",
            DATABASE_URL="postgresql://u:p@db/app",
            USE_MINIO=True,
            REQUIRE_MINIO=True,
        ),
        is_workers=False,
    )

    # Workers runtime with PostgreSQL Hyperdrive allowed without local MinIO
    validate_production_config(
        Settings(
            _env_file=(),
            ENVIRONMENT="production",
            SECRET_KEY="real-prod-secret-key",
            DATABASE_URL="postgresql://u:p@db/app",
            USE_MINIO=False,
        ),
        is_workers=True,
    )


def test_storage_refuses_disk_fallback_in_production(monkeypatch):
    """StorageManager must not silently write to local disk in production when MinIO is offline."""
    import app.core.storage as storage_mod

    monkeypatch.setattr(storage_mod.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(storage_mod.settings, "REQUIRE_MINIO", True)
    monkeypatch.setattr(storage_mod, "IS_WORKERS", False)

    mgr = StorageManager.__new__(StorageManager)
    mgr.bucket = "aicte-documents"
    mgr.local_dir = "/tmp/unused"
    mgr.client = None

    with pytest.raises(RuntimeError, match="Object storage"):
        mgr.upload_bytes(b"%PDF-1.4 test", "test/doc.pdf", "application/pdf")


def test_obligations_endpoints_enforce_official_rbac_and_tenant_isolation(client, apex, officer):
    """Institutions cannot access cross-tenant /api/obligations endpoints or internal obligation trackers."""
    app_res = client.post(
        "/api/applications",
        json={"category": "eoa", "permanent_id": "1-99887766", "requested_intake": 120},
        headers=apex,
    )
    assert app_res.status_code == 201
    app_id = app_res.json()["id"]
    assert client.post(f"/api/applications/{app_id}/submit", headers=apex).status_code == 200

    for method, url in (
        ("GET", "/api/obligations"),
        ("GET", "/api/obligations/summary"),
        ("GET", "/api/obligations/alerts"),
        ("POST", "/api/obligations/sweep"),
        ("GET", f"/api/obligations/{app_id}"),
    ):
        res = client.request(method, url, headers=apex)
        assert res.status_code == 403, f"Expected 403 for institution on {method} {url}, got {res.status_code}"

    assert client.get("/api/obligations", headers=officer).status_code == 200
    assert client.get("/api/obligations/summary", headers=officer).status_code == 200
    assert client.get(f"/api/obligations/{app_id}", headers=officer).status_code == 200


def test_obligation_sweep_is_idempotent_and_persisted(client, apex, officer):
    """Repeated periodic sweeps must persist alerts to DB and never dispatch duplicates."""
    app_res = client.post(
        "/api/applications",
        json={"category": "eoa", "permanent_id": "1-55443322", "requested_intake": 180},
        headers=apex,
    )
    assert app_res.status_code == 201
    app_id = app_res.json()["id"]
    assert client.post(f"/api/applications/{app_id}/submit", headers=apex).status_code == 200

    # First sweep creates persisted alerts
    first = client.post("/api/obligations/sweep", headers=officer)
    assert first.status_code == 200, first.text
    first_data = first.json()
    assert first_data["alerts_dispatched"] >= 1

    # Clear in-memory queue buffer to prove /alerts reads from durable database storage
    ob_mod.ALERT_DISPATCH_QUEUE.clear()
    alerts_res = client.get("/api/obligations/alerts", headers=officer)
    assert alerts_res.status_code == 200
    alerts = alerts_res.json()
    assert any(a["application_id"] == app_id for a in alerts)

    # Second sweep immediately afterward must skip all already-alerted obligations
    second = client.post("/api/obligations/sweep", headers=officer)
    assert second.status_code == 200, second.text
    second_data = second.json()
    assert second_data["alerts_dispatched"] == 0
    assert second_data["alerts_skipped_duplicate"] >= 1


def test_dashboard_stats_and_stage_ageing_fields(client, apex, officer):
    """Dashboard stats expose real pending_scrutiny, evc_pending, overdue_obligations, and stage_ageing_avg_days."""
    app_res = client.post(
        "/api/applications",
        json={"category": "eoa", "permanent_id": "1-11223344", "requested_intake": 240},
        headers=apex,
    )
    assert app_res.status_code == 201
    app_id = app_res.json()["id"]
    assert client.post(f"/api/applications/{app_id}/submit", headers=apex).status_code == 200

    before = client.get("/api/dashboard/stats", headers=officer).json()
    for field in ("pending_scrutiny", "evc_pending", "overdue_obligations", "stage_ageing_avg_days"):
        assert field in before
        assert before[field] is not None

    # Move application to EVC stage and verify evc_pending increments
    move = client.post(
        f"/api/triage/{app_id}/stage",
        json={"stage": "EVC", "reason": "Scheduled expert committee physical verification visit."},
        headers=officer,
    )
    assert move.status_code == 200, move.text

    after = client.get("/api/dashboard/stats", headers=officer).json()
    assert after["evc_pending"] == before["evc_pending"] + 1
    assert isinstance(after["stage_ageing_avg_days"], (int, float))
    assert after["stage_ageing_avg_days"] >= 0.0


def test_admin_outage_and_audit_verify_endpoints(client, admin, officer):
    """Verify admin controls, compliance rules listing, and audit hash-chain endpoint."""
    users = client.get("/api/admin/users", headers=admin)
    assert users.status_code == 200 and len(users.json()) >= 1
    assert client.get("/api/compliance/rules", headers=officer).status_code == 200

    outage_on = client.post("/api/admin/simulated-sources/outage", json={"enabled": True}, headers=admin)
    assert outage_on.status_code == 200 and outage_on.json()["outage"] is True
    outage_off = client.post("/api/admin/simulated-sources/outage", json={"enabled": False}, headers=admin)
    assert outage_off.status_code == 200 and outage_off.json()["outage"] is False

    chain = client.get("/api/audit/verify-chain", headers=officer)
    assert chain.status_code == 200
    assert chain.json()["valid"] is True


def test_workers_unavailable_ml_dependencies_flag_manual_review(monkeypatch):
    """Unavailable forensics/CV capabilities must flag AMBER manual review, never silent clean pass."""
    monkeypatch.setattr(fd_mod, "HAS_FITZ", False)
    report = fd_mod.forgery_detector.analyze_document(b"%PDF-1.4 dummy", "noc.pdf")
    d = report.to_dict()
    assert d["status"] == "detector_unavailable"
    assert d["checks_run"] == ["skipped_no_pymupdf"]

    app = Application(
        id=uuid.uuid4(),
        application_number="AICTE-2026-WRK01",
        institution_id=uuid.uuid4(),
        institution_name="Workers Fallback Test College",
        category=ApplicationCategory.EOA,
        status=ApplicationStatus.SUBMITTED,
        stage=WorkflowStage.SCRUTINY.value,
    )
    doc = Document(
        id=uuid.uuid4(),
        application_id=app.id,
        doc_type=DocumentType.FIRE_SAFETY,
        original_filename="noc.pdf",
        storage_path="test/noc.pdf",
        mime_type="application/pdf",
        status=DocumentStatus.VALIDATED,
        extracted_data={"forensics": d},
    )
    findings = ValidationService._document_findings(app, [doc])
    assert any(
        f.rag == "amber" and "forensics unavailable" in f.finding.lower()
        for f in findings
    )

    # Infrastructure CV without Pillow/NumPy reports detector_unavailable + needs_manual_review
    monkeypatch.setattr(cv_mod, "HAS_IMAGE_DEPS", False)
    cv_report = cv_mod.infrastructure_cv.analyze(b"\xff\xd8\xff dummy", [], "lab.jpg")
    assert cv_report.status == "detector_unavailable"
    assert cv_report.needs_manual_review is True


def test_alembic_migration_creates_obligation_alerts_table(tmp_path):
    """Verify Alembic migration 0001 creates obligation_alerts cleanly."""
    from alembic import command
    from alembic.config import Config
    import os

    db_path = tmp_path / "alembic_check.db"
    backend_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    cfg = Config(os.path.join(backend_dir, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))

    from app.core import config as cfg_mod

    old_url = cfg_mod.settings.DATABASE_URL
    cfg_mod.settings.DATABASE_URL = f"sqlite:///{db_path}"
    try:
        # Pre-create referenced tables for FK targets
        engine = create_engine(cfg_mod.settings.DATABASE_URL)
        from app.models.application import Application as AppModel
        from app.models.document import Document as DocModel
        from app.models.user import User as UserModel

        UserModel.__table__.create(bind=engine, checkfirst=True)
        AppModel.__table__.create(bind=engine, checkfirst=True)
        DocModel.__table__.create(bind=engine, checkfirst=True)
        command.upgrade(cfg, "head")
        tables = set(inspect(engine).get_table_names())
        assert "obligation_alerts" in tables
        assert "demo_document_runs" in tables
        assert {c["name"] for c in inspect(engine).get_columns("obligation_alerts")} >= {
            "id",
            "dedupe_key",
            "obligation_id",
            "application_id",
            "channels",
            "dispatched_at",
        }
        engine.dispose()
    finally:
        cfg_mod.settings.DATABASE_URL = old_url
