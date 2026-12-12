"""Regression tests for SYN-INST-001 faculty consistency, affidavit regex/verification, and NOC classifier."""

import uuid

from app.core.database import SessionLocal
from app.ml.data_extractor import data_extractor
from app.ml.document_classifier import classifier
from app.mock_authority import service as mock_authority
from app.models.application import Application, ApplicationCategory, ApplicationStatus
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.user import User
from app.models.verification import VerificationStatus
from app.services.validation_service import ValidationService
from app.services.verification_service import verification_service


def test_faculty_cross_record_consistency_and_unrelated_baselines():
    """63 vs 63 passes; genuine 63 vs 24 triggers RED; unrelated institution baselines stay intact."""
    mock_authority._registry.cache_clear()
    reg = mock_authority._registry()["aicte_institutions"]
    assert reg["SYN-INST-001"]["faculty_on_record"] == 63
    assert reg["1-2345678901"]["faculty_on_record"] == 72   # Apex unchanged
    assert reg["1-9876543210"]["faculty_on_record"] == 11   # Zenith unchanged
    assert reg["1-5550001112"]["faculty_on_record"] == 48   # Crescent unchanged

    app = Application(
        id=uuid.uuid4(),
        application_number="TEST-FAC-1",
        institution_id=uuid.uuid4(),
        institution_name="Synthetic Institute of Technology",
        permanent_id="SYN-INST-001",
        requested_intake=300,
        category=ApplicationCategory.EOA,
        academic_year="2026-2027",
        status=ApplicationStatus.SUBMITTED,
    )
    fac_doc = Document(
        id=uuid.uuid4(),
        application_id=app.id,
        doc_type=DocumentType.FACULTY_LIST,
        original_filename="faculty.pdf",
        storage_path="test/faculty.pdf",
        file_size=100,
        mime_type="application/pdf",
        content_hash="a" * 64,
        status=DocumentStatus.VALIDATED,
        extracted_data={"total_faculty": 63},
        is_current=True,
    )

    # Matching 63 vs 63 -> no RED faculty consistency discrepancy
    matching_findings = ValidationService._consistency_findings(app, [fac_doc], {"name": app.institution_name, "faculty_on_record": 63}, "found")
    assert not any(f.rag == "red" and "Faculty list declares" in f.finding for f in matching_findings)

    # Genuine >25% discrepancy (63 vs 24) -> still raises RED
    discrepancy_findings = ValidationService._consistency_findings(app, [fac_doc], {"name": app.institution_name, "faculty_on_record": 24}, "found")
    red_fac = [f for f in discrepancy_findings if f.rag == "red" and "Faculty list declares" in f.finding]
    assert len(red_fac) == 1


def test_affidavit_extraction_separates_references_and_avoids_false_mismatch(monkeypatch):
    """Affidavit regex separates Affiliation Reference, Undertaking Reference, and e-Stamp Certificate Number cleanly."""
    # A. Affiliation Reference must NOT be misparsed as stamp_certificate_no ('erence')
    a_data = data_extractor.extract_fields(
        "UNIVERSITY AFFIDAVIT\nAffiliation Reference: SSTU/AFF/SYN-2026/001\nNON-JUDICIAL E-STAMP CERTIFICATE ATTACHMENT AREA",
        DocumentType.AFFIDAVIT,
    )
    assert a_data.get("affiliation_reference") == "SSTU/AFF/SYN-2026/001"
    assert a_data.get("stamp_certificate_no") is None

    # B. Explicit E-Stamp Certificate Number must extract accurately
    b_data = data_extractor.extract_fields(
        "AFFIDAVIT\nE-Stamp Certificate Number: TN-ESTAMP-2026-123456\nDeponent solemnly affirms...",
        DocumentType.AFFIDAVIT,
    )
    assert b_data.get("stamp_certificate_no") == "TN-ESTAMP-2026-123456"

    # C. Undertaking Reference must extract without producing a false e-stamp number
    c_data = data_extractor.extract_fields(
        "INSTITUTIONAL UNDERTAKING\nUndertaking Reference: UND/2026/001",
        DocumentType.AFFIDAVIT,
    )
    assert c_data.get("undertaking_reference") == "UND/2026/001"
    assert c_data.get("stamp_certificate_no") is None

    # D. Missing e-Stamp certificate number -> no registry lookup, MANUAL_REVIEW (no false RED mismatch)
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == "principal@apex.edu.in").first()
        app = Application(
            application_number=f"TEST-AFF-{uuid.uuid4().hex[:6]}",
            institution_id=user.id,
            institution_name="Test Engineering College",
            requested_intake=120,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.SUBMITTED,
        )
        db.add(app)
        db.commit()
        db.refresh(app)

        doc_missing = Document(
            application_id=app.id,
            doc_type=DocumentType.AFFIDAVIT,
            original_filename="affidavit_no_estamp.pdf",
            storage_path="test/affidavit_no_estamp.pdf",
            file_size=100,
            mime_type="application/pdf",
            content_hash="b" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data=a_data,
            is_current=True,
        )
        db.add(doc_missing)
        db.commit()
        db.refresh(doc_missing)

        lookup_calls: list[tuple[str, str]] = []
        orig_lookup = mock_authority.lookup

        def tracked_lookup(authority, identifier):
            lookup_calls.append((authority, identifier))
            return orig_lookup(authority, identifier)

        monkeypatch.setattr(mock_authority, "lookup", tracked_lookup)
        res_missing = verification_service.verify_document(db, doc_missing.id)
        assert lookup_calls == []
        assert res_missing[0].status == VerificationStatus.MANUAL_REVIEW

        # Genuine bad supplied e-Stamp identifier MUST still query registry and return MISMATCH
        doc_bad = Document(
            application_id=app.id,
            doc_type=DocumentType.AFFIDAVIT,
            original_filename="affidavit_bad_estamp.pdf",
            storage_path="test/affidavit_bad_estamp.pdf",
            file_size=100,
            mime_type="application/pdf",
            content_hash="c" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data={"stamp_certificate_no": "IN-FAKE999999999"},
            is_current=True,
        )
        db.add(doc_bad)
        db.commit()
        db.refresh(doc_bad)
        res_bad = verification_service.verify_document(db, doc_bad.id)
        assert lookup_calls == [("estamp", "IN-FAKE999999999")]
        assert res_bad[0].status == VerificationStatus.MISMATCH
    finally:
        db.close()


def test_noc_classifier_specificity_tiebreak_and_mismatch_preservation():
    """NOC titles/terms outweigh incidental faculty mentions, while genuine faculty roster in NOC slot still mismatches."""
    noc_with_conditions = """
    SOUTH PENINSULA TECHNICAL UNIVERSITY
    Office of the Registrar & Academic Affiliation Directorate
    UNIVERSITY AFFILIATION AND NO OBJECTION CERTIFICATE
    Affiliation Reference: SPTU/AFF/2026/089 | Affiliation Validity: 31 May 2027
    Grant of affiliation subject to AICTE qualification norms, cadre ratio 1:2:6, and faculty strength requirements.
    """
    det_noc, _ = classifier.classify_text_only(noc_with_conditions, expected_type=DocumentType.NOC)
    assert det_noc == DocumentType.NOC
    # Also passes without slot hint
    det_noc_no_hint, _ = classifier.classify_text_only(noc_with_conditions)
    assert det_noc_no_hint == DocumentType.NOC

    # Genuine faculty register mistakenly uploaded into NOC slot must STILL be flagged as faculty_list mismatch!
    faculty_register_text = """
    FACULTY INFORMATION AND STAFF REGISTER
    Nominal Roll of Approved Teaching Faculty (60 Regular Faculty)
    Professor: 7, Associate Professor: 14, Assistant Professor: 39
    Faculty Details & Qualification with Date of Joining
    """
    det_fac, _ = classifier.classify_text_only(faculty_register_text, expected_type=DocumentType.NOC)
    assert det_fac == DocumentType.FACULTY_LIST
