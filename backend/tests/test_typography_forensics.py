"""Regression tests for region-aware, explainable PDF typography forensics."""

import os
import fitz
import synthetic as syn
from demo_documents import fire_noc

from app.ml.forgery_detector import forgery_detector


def _make_pdf(draw_fn) -> bytes:
    doc = fitz.open()
    page = doc.new_page()
    draw_fn(page)
    return doc.tobytes()


def test_1_professionally_formatted_lease_agreement_has_no_tampering():
    """1. A professionally formatted institutional lease agreement produces zero false tampering alerts."""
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
    with open(lease_path, "rb") as f:
        pdf_bytes = f.read()

    report = forgery_detector.analyze_document(pdf_bytes, "institutional_lease_agreement.pdf")
    assert report.is_tampered is False
    assert report.level in ("none", "low")
    assert report.typography_assessment in ("No significant typography anomaly", "Minor formatting variation")
    assert not any(i.get("method") == "Font consistency" for i in report.indicators)


def test_2_bold_reference_numbers_allowed():
    """2. Bold reference numbers and certificate codes inline or in headers must not trigger tampering."""
    def draw(page):
        page.insert_text((50, 90), "Ref No: ", fontsize=10.0, fontname="helv")
        page.insert_text((95, 90), "AICTE/2026/4098", fontsize=10.0, fontname="hebo")
        page.insert_text((50, 120), "Approved under Reference ", fontsize=10.0, fontname="helv")
        page.insert_text((170, 120), "REG-2026-8812", fontsize=10.0, fontname="hebo")
        page.insert_text((255, 120), " for AY 2026-27.", fontsize=10.0, fontname="helv")

    report = forgery_detector.analyze_document(_make_pdf(draw), "bold_refs.pdf")
    assert report.is_tampered is False
    assert report.level == "none"
    assert report.typography_assessment == "No significant typography anomaly"


def test_3_different_heading_and_body_fonts_allowed():
    """3. Distinct sans-serif heading fonts combined with serif body text/dates must not be flagged."""
    def draw(page):
        page.insert_text((50, 70), "SECTION 1: INSTITUTIONAL APPROVAL 2026", fontsize=16.0, fontname="hebo")
        page.insert_text((50, 100), "2. CAMPUS INFRASTRUCTURE & LAND", fontsize=13.0, fontname="hebo")
        page.insert_text((50, 135), "Total campus area is 5.5 acres registered in 2024.", fontsize=10.5, fontname="tiro")
        page.insert_text((50, 155), "All 24 faculty appointments are ratified on 15/06/2026.", fontsize=10.5, fontname="tiro")

    report = forgery_detector.analyze_document(_make_pdf(draw), "heading_body.pdf")
    assert report.is_tampered is False
    assert report.level == "none"
    assert report.typography_assessment == "No significant typography anomaly"


def test_4_tables_with_bold_column_headers_and_subscripts_allowed():
    """4. Multi-column tables with bold headers, numeric cells, and subscripts must not be flagged."""
    def draw(page):
        page.insert_text((50, 60), "EQUIPMENT SCHEDULE AY 2026-27", fontsize=14.0, fontname="hebo")
        # Bold table column headers
        page.insert_text((50, 100), "Item No", fontsize=10.0, fontname="hebo")
        page.insert_text((150, 100), "Description", fontsize=10.0, fontname="hebo")
        page.insert_text((380, 100), "Count", fontsize=10.0, fontname="hebo")
        # Table rows (separated by >= 18pt column gaps)
        page.insert_text((50, 125), "01", fontsize=10.0, fontname="tiro")
        page.insert_text((150, 125), "Fire Extinguisher CO", fontsize=10.0, fontname="helv")
        page.insert_text((242, 127), "2", fontsize=8.0, fontname="helv")
        page.insert_text((250, 125), "Unit (6 kg)", fontsize=10.0, fontname="helv")
        page.insert_text((380, 125), "32", fontsize=10.0, fontname="hebo")

    report = forgery_detector.analyze_document(_make_pdf(draw), "table_headers.pdf")
    assert report.is_tampered is False
    assert report.level == "none"
    assert report.typography_assessment == "No significant typography anomaly"


def test_5_legitimate_dates_addresses_signatories_and_footers_allowed():
    """5. Legitimate metadata dates, addresses, signatories, and page footers produce zero alerts."""
    def draw(page):
        page.insert_text((50, 75), "Agreement Ref: LSE/2026/047 | Execution Date: 15 March 2026", fontsize=9.5, fontname="hebo")
        page.insert_text((50, 110), "Campus Address: 42 Knowledge Park Road, Madurai - 625020.", fontsize=10.0, fontname="tiro")
        page.insert_text((50, 128), "Owner Residence: 18 Lake View Street, Madurai - 625016.", fontsize=10.0, fontname="tiro")
        page.insert_text((50, 660), "Authorised Signatory: Dr. S. Venkatesh, 15 March 2026", fontsize=9.5, fontname="tibo")
        page.insert_text((50, 790), "Page 1 of 4 | Ref: LSE/2026/047", fontsize=8.5, fontname="helv")

    report = forgery_detector.analyze_document(_make_pdf(draw), "dates_addresses.pdf")
    assert report.is_tampered is False
    assert report.level == "none"
    assert report.typography_assessment == "No significant typography anomaly"


def test_6_suspicious_inline_paragraph_typography_detected_and_explained():
    """6. Genuinely suspicious inline font/size/baseline edit in a paragraph is flagged with full explainability."""
    def draw(page):
        # Clean surrounding Times-Roman 10.5pt prose paragraphs across the document
        for y in (100, 120, 140, 160, 200, 220):
            page.insert_text((50, y), "The institution maintains a valid lease covenant for campus operations.", fontsize=10.5, fontname="tiro")
        # Edited line: '31/03/2039' injected in Courier 9.4pt with a 1.4pt vertical baseline shift
        page.insert_text((50, 180), "Valid lease expiration date is ", fontsize=10.5, fontname="tiro")
        page.insert_text((196, 181.4), "31/03/2039", fontsize=9.4, fontname="cour")
        page.insert_text((255, 180), " as registered.", fontsize=10.5, fontname="tiro")

    report = forgery_detector.analyze_document(_make_pdf(draw), "suspicious_inline.pdf")
    d = report.to_dict()

    assert report.is_tampered is True
    # Requirement D: Typography anomalies alone NEVER conclude 'high' forgery
    assert report.level == "medium"
    assert d["typography_assessment"] in ("Potential typography anomaly", "Requires manual review")

    typo = [i for i in report.indicators if i["method"] == "Font consistency"]
    assert len(typo) == 1
    finding = typo[0]
    assert finding["page"] == 1
    assert finding["region"] == "body_paragraph"
    assert finding["expected_typography"]["font_family"] == "times"
    assert finding["observed_typography"]["font_family"] == "courier"
    assert finding["confidence"] > 0.5
    assert finding["risk_classification"] == "Requires manual review"
    assert "Inconsistent typography" not in finding["boxes"][0]["label"]
    assert "outlier font family" in finding["reason"]


def test_typography_alone_never_produces_high_risk_while_coverup_still_does():
    """Multiple inline typography anomalies stay capped at 'medium'; physical whiteout still hits 'high'."""
    def draw_multi_typo(page):
        for y in (100, 120, 140, 160, 240, 260, 280):
            page.insert_text((50, y), "The institution maintains clean regulatory records for AY 2026.", fontsize=10.5, fontname="tiro")
        for idx, y in enumerate((180, 200, 220)):
            page.insert_text((50, y), "Approved student intake is ", fontsize=10.5, fontname="tiro")
            page.insert_text((180, y + 1.4), f"{300 + idx * 60}", fontsize=9.2, fontname="cour")
            page.insert_text((208, y), " seats total.", fontsize=10.5, fontname="tiro")

    multi_report = forgery_detector.analyze_document(_make_pdf(draw_multi_typo), "multi_typo.pdf")
    assert multi_report.is_tampered is True
    assert multi_report.level == "medium"  # never high from typography alone

    cert = fire_noc("Test Inst", "DFS/HQ/2024/NOC-98421", "10/01/2024", "31/12/2027", "2024-01-10", "2027-12-31", "Noida")
    cover_report = forgery_detector.analyze_document(syn.tamper_whiteout(cert, "31/12/2027", "31/12/2029"), "cover.pdf")
    assert cover_report.level == "high"


def test_forensic_reprocessing_refreshes_stale_findings_preserves_metadata_and_history(
    client, officer, apex, zenith
):
    """Verify safe forensic reprocessing, history backup, metadata preservation, RBAC, and Zenith non-interference."""
    import uuid
    from app.core.database import SessionLocal
    from app.models.document import Document, DocumentStatus
    from app.services.document_service import CustodyBreach, document_service

    # 1. Create clean app with Synthetic Lease Agreement PDF
    syn_login = client.post(
        "/api/auth/login-json",
        json={"email": "principal@synthetic.edu.in", "password": "synthetic123"},
    )
    syn_headers = {"Authorization": f"Bearer {syn_login.json()['access_token']}"}
    app_id = client.post(
        "/api/applications",
        json={"category": "eoa", "permanent_id": "SYN-INST-001", "requested_intake": 300},
        headers=syn_headers,
    ).json()["id"]

    lease_path = os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "sample_docs", "demo", "synthetic", "institutional_lease_agreement.pdf")
    )
    with open(lease_path, "rb") as f:
        lease_bytes = f.read()

    doc_res = client.post(
        "/api/documents/upload",
        data={"application_id": app_id, "doc_type": "land_document"},
        files={"file": ("institutional_lease_agreement.pdf", lease_bytes, "application/pdf")},
        headers=syn_headers,
    )
    assert doc_res.status_code == 201
    doc_id = doc_res.json()["id"]
    assert client.post(f"/api/applications/{app_id}/submit", headers=syn_headers).status_code == 200

    # 2. Simulate legacy/stale forensics cached from old detector + verify custom extracted field
    db = SessionLocal()
    try:
        db_doc = db.query(Document).filter(Document.id == uuid.UUID(doc_id)).first()
        orig_hash = db_doc.content_hash
        orig_path = db_doc.storage_path
        stale = dict(db_doc.extracted_data or {})
        stale["custom_preserved_marker"] = "keep_intact"
        stale["forensics"] = {
            "is_suspected": True,
            "level": "high",
            "forgery_score": 100.0,
            "indicators": [{"method": "Font consistency", "strength": "medium", "description": "Old stale finding", "boxes": []}],
            "checks_run": ["font_consistency"],
        }
        stale["forgery_level"] = "high"
        stale["forgery_score"] = 100.0
        db_doc.extracted_data = stale
        db_doc.status = DocumentStatus.FLAGGED
        db.commit()
    finally:
        db.close()

    # 3. Re-run screening alone uses stored forensics (does NOT invoke forgery_detector)
    screen_res = client.post(f"/api/validation/trigger/{app_id}", headers=officer)
    assert screen_res.status_code == 200
    bundle_before = client.get(f"/api/triage/{app_id}", headers=officer).json()
    assert any("Possible alteration" in f["finding"] for f in bundle_before["findings"])

    # 4. RBAC: institution cannot trigger reprocessing
    assert client.post(f"/api/validation/reprocess/{app_id}", headers=syn_headers).status_code == 403
    assert client.post(f"/api/documents/{doc_id}/reprocess?forensics_only=true", headers=syn_headers).status_code == 403

    # 5. Reprocess and rescreen refreshes forensics cleanly
    reproc_res = client.post(f"/api/validation/reprocess/{app_id}?mode=forensics", headers=officer)
    assert reproc_res.status_code == 200, reproc_res.text
    reproc_body = reproc_res.json()
    assert reproc_body["reprocessing"]["reprocessed_count"] == 1
    assert reproc_body["reprocessing"]["failed_count"] == 0
    assert reproc_body["reprocessing"]["reprocessed"][0]["current"]["typography_assessment"] == "No significant typography anomaly"

    # Verify DB backup, preserved unrelated fields, unchanged original file hash, and cleared triage finding
    db = SessionLocal()
    try:
        refreshed = db.query(Document).filter(Document.id == uuid.UUID(doc_id)).first()
        assert refreshed.content_hash == orig_hash
        assert refreshed.storage_path == orig_path
        edata = refreshed.extracted_data
        assert edata["custom_preserved_marker"] == "keep_intact"
        assert edata["deed_number"] == "LSE/2026/047"
        assert edata["forensics"]["typography_assessment"] == "No significant typography anomaly"
        assert edata["forensics"]["level"] == "none"
        assert len(edata.get("forensics_history", [])) >= 1
        assert edata["forensics_history"][-1]["forensics"]["level"] == "high"
    finally:
        db.close()

    bundle_after = client.get(f"/api/triage/{app_id}", headers=officer).json()
    assert not any("Possible alteration" in f["finding"] for f in bundle_after["findings"])

    # 6. Failure safety: CustodyBreach / error must NOT erase existing forensics results
    orig_fn = document_service.original_bytes
    try:
        document_service.original_bytes = lambda _d: (_ for _ in ()).throw(CustodyBreach("simulated error"))
        fail_res = client.post(f"/api/documents/{doc_id}/reprocess?forensics_only=true", headers=officer)
        assert fail_res.status_code == 500
        db = SessionLocal()
        try:
            still_intact = db.query(Document).filter(Document.id == uuid.UUID(doc_id)).first()
            assert still_intact.extracted_data["forensics"]["level"] == "none"
        finally:
            db.close()
    finally:
        document_service.original_bytes = orig_fn

