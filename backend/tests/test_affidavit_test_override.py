"""Regression tests for controlled Admin-only affidavit test override (AICTE-2026-SYN001) and EVC eligibility."""

import uuid
from datetime import datetime, timedelta, timezone

import fitz

from app.core.database import SessionLocal
from app.models.application import Application, ApplicationCategory, ApplicationStatus, WorkflowStage
from app.models.audit_log import AuditLog
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.validation_result import ValidationResult
from app.models.verification import Verification, VerificationMethod, VerificationStatus
from app.services.audit_service import audit_service
from app.services.pipeline import pipeline_service
from app.services.synthetic_seed import SYNTHETIC_APP_NUMBER, seed_synthetic_institution
from app.services.triage_service import approval_blockers
from tests.conftest import login


def test_affidavit_test_override_rbac_reason_scoping_and_evc_eligibility(client, admin, officer, apex, zenith):
    """Covers all 7 override & EVC requirements without modifying APH rules or non-SYN001 records."""
    db = SessionLocal()
    try:
        syn = seed_synthetic_institution(db)
        assert syn is not None and syn.application_number == SYNTHETIC_APP_NUMBER
        syn_id = str(syn.id)
        aff = (
            db.query(Document)
            .filter(Document.application_id == syn.id, Document.doc_type == DocumentType.AFFIDAVIT, Document.is_current.is_(True))
            .first()
        )
        assert aff is not None
        aff_id = str(aff.id)

        # Ensure baseline SYN001 affidavit starts with no stamp number (manual_review) and EVC blocked
        db.query(Verification).filter(Verification.document_id == aff.id, Verification.status == VerificationStatus.TEST_ACCEPTED).delete()
        ed = dict(aff.extracted_data or {})
        ed.pop("test_override", None)
        ed.pop("stamp_certificate_no", None)
        aff.extracted_data = ed
        db.commit()
    finally:
        db.close()

    # Create a non-SYN001 application with an affidavit to confirm scoping rejects other apps
    other_pdf = fitz.open()
    other_pdf.new_page(width=595, height=842).insert_text((50, 72), "Affidavit without e-stamp number", fontsize=11)
    other_pdf_bytes = other_pdf.tobytes()
    other_pdf.close()

    other_app = client.post("/api/applications", headers=apex, json={"category": "eoa", "requested_intake": 120}).json()
    other_aff = client.post(
        "/api/documents/upload",
        headers=apex,
        data={"application_id": other_app["id"], "doc_type": "affidavit"},
        files={"file": ("other_aff.pdf", other_pdf_bytes, "application/pdf")},
    ).json()
    other_non_aff = (
        client.get(f"/api/applications/{syn_id}", headers=admin).json()["documents"][0]
    )
    expert_headers = login(client, "expert@aicte-india.org", "expert123")

    # 1. Non-admin roles (scrutiny, expert, institution) CANNOT apply override -> 403
    for non_admin_hdr in (officer, expert_headers, apex):
        r_deny = client.post(
            f"/api/verification/test-override/affidavit/{aff_id}",
            headers=non_admin_hdr,
            json={"reason": "Attempted non-admin override request"},
        )
        assert r_deny.status_code == 403

    # 2. Override requires an explicit written reason (min 10 chars) -> 422
    r_short = client.post(
        f"/api/verification/test-override/affidavit/{aff_id}",
        headers=admin,
        json={"reason": "short"},
    )
    assert r_short.status_code == 422

    # 3. Other applications CANNOT use this override -> 403
    r_other = client.post(
        f"/api/verification/test-override/affidavit/{other_aff['id']}",
        headers=admin,
        json={"reason": "Attempted override on non-SYN001 application"},
    )
    assert r_other.status_code == 403

    # Non-affidavit docs on SYN001 cannot use it -> 422
    non_aff_doc = next(
        d for d in client.get(f"/api/applications/{syn_id}", headers=admin).json()["documents"]
        if d["doc_type"] != "affidavit" and d["is_current"]
    )
    r_wrong_doc = client.post(
        f"/api/verification/test-override/affidavit/{non_aff_doc['id']}",
        headers=admin,
        json={"reason": "Attempted override on non-affidavit document"},
    )
    assert r_wrong_doc.status_code == 422

    # 4. Admin CAN apply override on AICTE-2026-SYN001 affidavit
    res = client.post(
        f"/api/verification/test-override/affidavit/{aff_id}",
        headers=admin,
        json={"reason": "Controlled EVC end-to-end workflow test for Synthetic Institute"},
    )
    assert res.status_code == 201, res.text
    payload = res.json()
    assert payload["verification"]["status"] == "test_accepted"
    assert payload["verification"]["source_response"]["legally_verified"] is False
    assert payload["verification"]["source_response"]["banner"] == "TEST OVERRIDE – NOT LEGALLY VERIFIED"
    assert payload["verification"]["source_response"]["admin_email"] == "admin@aicte-india.org"
    assert payload["evc_eligibility"]["test_override_applied"] is True
    assert payload["evc_eligibility"]["test_override_banner"] == "TEST OVERRIDE – NOT LEGALLY VERIFIED"
    assert payload["evc_eligibility"]["affidavit_status"] == "test_accepted"
    assert payload["evc_eligibility"]["human_review_required"] is True

    # 5. Original affidavit validation findings remain accessible + TEST_ACCEPTED is never VERIFIED
    doc_detail = client.get(f"/api/documents/{aff_id}", headers=admin).json()
    statuses = [v["status"] for v in doc_detail["verifications"]]
    assert "test_accepted" in statuses
    assert "verified" not in statuses
    assert doc_detail["extracted_data"].get("stamp_certificate_no") is None  # no fabricated stamp number
    assert doc_detail["extracted_data"]["test_override"]["banner"] == "TEST OVERRIDE – NOT LEGALLY VERIFIED"

    triage_bundle = client.get(f"/api/triage/{syn_id}", headers=expert_headers).json()
    override_findings = [
        f for f in triage_bundle["findings"]
        if (f.get("details") or {}).get("test_override")
    ]
    assert override_findings, "Expected preserved TEST OVERRIDE finding card in triage findings"
    assert "TEST OVERRIDE – NOT LEGALLY VERIFIED" in override_findings[0]["finding"]
    # APH COMP-STAT-05 rule stays unmodified and visible (AMBER when no genuine stamp number)
    comp_stat = next(r for r in triage_bundle["rules"] if r["rule_code"] == "COMP-STAT-05")
    assert comp_stat["rag"] == "amber"

    # Legal approval remains blocked while test override is active
    db = SessionLocal()
    try:
        syn_obj = db.query(Application).filter(Application.id == uuid.UUID(syn_id)).first()
        blockers = approval_blockers(db, syn_obj)
        assert any("TEST OVERRIDE" in b for b in blockers)

        # Immutable audit event recorded & audit chain intact
        ev = (
            db.query(AuditLog)
            .filter(AuditLog.application_id == syn_obj.id, AuditLog.action == "AFFIDAVIT_TEST_OVERRIDE_APPLIED")
            .order_by(AuditLog.created_at.desc())
            .first()
        )
        assert ev is not None
        assert ev.details["verification_status"] == "test_accepted"
        assert ev.details["legally_verified"] is False
        assert ev.details["admin_email"] == "admin@aicte-india.org"
        assert audit_service.verify_chain(db)["valid"] is True

        # Other applications CANNOT rely on TEST_ACCEPTED in EVC eligibility evaluation
        other_obj = db.query(Application).filter(Application.id == uuid.UUID(other_app["id"])).first()
        fake_v = Verification(
            document_id=uuid.UUID(other_aff["id"]),
            method=VerificationMethod.API,
            source_authority="Simulated Bypass Attempt",
            status=VerificationStatus.TEST_ACCEPTED,
            source_response={"test_override": True},
            reason="Unauthorized test status",
            verified_at=datetime.now(timezone.utc) + timedelta(seconds=5),
        )
        db.add(fake_v)
        db.commit()
        db.expire_all()
        other_obj = db.query(Application).filter(Application.id == uuid.UUID(other_app["id"])).first()
        other_elig = pipeline_service.evaluate_evc_eligibility(db, other_obj)
        assert other_elig["eligible"] is False
        assert other_elig["test_override_applied"] is False
        assert any("unauthorized test_accepted" in b.lower() for b in other_elig["blocking_reasons"]), f"Got: {other_elig}"
    finally:
        db.close()

    # 6. EVC stage transition + Expert reviewer access + human review decision + audit event work
    stage_res = client.post(
        f"/api/triage/{syn_id}/stage",
        headers=officer,
        json={"stage": "EVC", "reason": "Forwarding AICTE-2026-SYN001 for EVC workflow verification."},
    )
    assert stage_res.status_code == 200
    assert stage_res.json()["stage"] == "EVC"

    evc_bundle = client.get(f"/api/triage/{syn_id}", headers=expert_headers).json()
    assert evc_bundle["stage"] == "EVC"
    assert len(evc_bundle["pipeline_state"]["evc_eligibility"]["evc_checklist"]) >= 4

    # Expert reviewer cannot auto-approve (403), and legal approval via admin stays blocked (409) due to test override
    assert client.post(
        f"/api/applications/{syn_id}/decision",
        headers=expert_headers,
        json={"status": "approved", "verdict_notes": "Expert trying to approve"},
    ).status_code == 403
    assert client.post(
        f"/api/applications/{syn_id}/decision",
        headers=admin,
        json={"status": "approved", "verdict_notes": "Attempting legal approval under test override"},
    ).status_code == 409
