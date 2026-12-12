"""Regression tests for structured Building Plan classroom extraction and Asset Register equipment extraction."""

import uuid

import fitz

from app.core.database import SessionLocal
from app.ml.data_extractor import data_extractor
from app.ml.ocr_engine import ocr_engine
from app.models.application import Application, ApplicationCategory, ApplicationStatus
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.user import User
from app.services.compliance_service import compliance_service
from app.services.rule_engine import build_facts, evaluate_rule


def _build_pdf_bytes(pages: list[list[tuple[float, float, str]]]) -> bytes:
    doc = fitz.open()
    for items in pages:
        pg = doc.new_page(width=595, height=842)
        for x, y, txt in items:
            pg.insert_text((x, y), txt, fontsize=10, fontname="helv")
    out = doc.tobytes()
    doc.close()
    return out


def test_classroom_area_extraction_from_structured_table():
    """Structured table with C101..C104 and unit in header extracts all rows and avoids matching prose/thresholds."""
    sample = """
    Building Plan & Classroom Carpet Area Verification Report
    APH Minimum Standard: 66.0 m² per Classroom
    All listed classrooms meet or exceed 66 m² carpet area.
    2. Classroom-Wise Carpet Area Schedule
    Classroom ID Building ID Floor Length (m) Width (m) Carpet Area (m²) APH Status
    C101 BLDG-A Ground Floor 10.0 8.0 80.0 Compliant
    C102 BLDG-A Ground Floor 9.0 8.0 72.0 Compliant
    C103 BLDG-A Ground Floor 9.0 7.5 67.5 Compliant
    C104 BLDG-A First Floor 9.5 8.0 76.0 Compliant
    Required Minimum Carpet Area: 66.0 m²
    """
    data = data_extractor.extract_fields(sample, DocumentType.BUILDING_PLAN)
    assert data["classroom_count"] == 4
    assert data["min_classroom_area_sqm"] == 67.5
    assert [r["room"] for r in data["classrooms"]] == ["C101", "C102", "C103", "C104"]
    assert len(data["room_dimensions"]) == 4


def test_classroom_area_calculation_from_dimensions_and_smallest_identification():
    """When only L x W dimensions are provided, compute carpet area (L * W) and identify smallest classroom."""
    sample = """
    Classroom Schedule (Length (m) and Width (m))
    Room C201: 10.0 m x 8.5 m
    Room C202: 9.0 m × 7.5 m
    Room C203: 8.5 m x 7.0 m
    C204 | 9.0 | 8.0
    """
    data = data_extractor.extract_fields(sample, DocumentType.BUILDING_PLAN)
    assert data["classroom_count"] == 4
    # Room C203: 8.5 * 7.0 = 59.5 m² is the smallest calculated classroom
    assert data["min_classroom_area_sqm"] == 59.5
    by_room = {r["room"]: r for r in data["classrooms"]}
    assert by_room["Room C201"]["area_sqm"] == 85.0
    assert by_room["Room C202"]["area_sqm"] == 67.5
    assert by_room["C204"]["area_sqm"] == 72.0


def test_missing_classroom_area_produces_amber(client):
    """Building plan lacking room areas or valid dimensions must NOT assume 66+ and must yield AMBER."""
    sample = """
    BUILDING PLAN GENERAL NOTES
    Structural drawings prepared by Licensed Engineer.
    All classrooms shall adhere to AICTE APH Minimum Standard of 66.0 m² per Classroom.
    Required Minimum Carpet Area: 66.0 m²
    """
    data = data_extractor.extract_fields(sample, DocumentType.BUILDING_PLAN)
    assert data.get("min_classroom_area_sqm") is None

    db = SessionLocal()
    try:
        compliance_service.seed_default_rules(db)
        rule = next(r for r in compliance_service.active_rules(db) if r.rule_code == "COMP-BLD-07")
        user = db.query(User).filter(User.email == "principal@apex.edu.in").first()
        app = Application(
            application_number=f"TEST-BLD-{uuid.uuid4().hex[:6]}",
            institution_id=user.id,
            institution_name="Test Engineering College",
            requested_intake=120,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.SUBMITTED,
        )
        doc = Document(
            application_id=app.id,
            doc_type=DocumentType.BUILDING_PLAN,
            original_filename="no_rooms.pdf",
            storage_path="test/no_rooms.pdf",
            file_size=1024,
            mime_type="application/pdf",
            content_hash="0" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data=data,
            is_current=True,
        )
        facts = build_facts(app, [doc], {}, "unavailable")
        outcome = evaluate_rule(rule, facts)
        assert outcome["rag"] == "amber"
        assert outcome["kind"] == "missing_fact"
    finally:
        db.close()


def test_equipment_extraction_from_structured_register_and_quantity_validation():
    """Structured multi-page asset register PDF (including wrapped cells & qty=0 invalid rows) validates cleanly."""
    # Multi-page column-aligned PDF (valid rows + one qty=0 invalid row that must be ignored)
    p1 = [
        (50, 86, "Equipment ID"),
        (128, 86, "Asset ID No."),
        (210, 86, "Equipment Name"),
        (355, 86, "Laboratory & Dept"),
        (470, 86, "Qty"),
        (510, 86, "Status"),
        (50, 120, "EQP-001"),
        (128, 120, "SYN-AST-001"),
        (210, 120, "Digital Storage Oscilloscope"),
        (355, 120, "Electronics Lab"),
        (470, 120, "2"),
        (510, 120, "Operational"),
        (50, 150, "EQP-002"),
        (128, 150, "SYN-AST-002"),
        (210, 150, "Faulty Zero Quantity Item"),
        (355, 150, "Electronics Lab"),
        (470, 150, "0"),
        (510, 150, "Operational"),
    ]
    p2 = [
        (50, 86, "Equipment ID"),
        (128, 86, "Asset ID No."),
        (210, 86, "Equipment Name"),
        (355, 86, "Laboratory & Dept"),
        (470, 86, "Qty"),
        (510, 86, "Status"),
        (50, 120, "EQP-003"),
        (128, 120, "SYN-AST-003"),
        (210, 120, "FPGA Development Board"),
        (355, 120, "VLSI Lab"),
        (470, 120, "6"),
        (510, 120, "Operational"),
    ]
    pdf_bytes = _build_pdf_bytes([p1, p2])
    ocr = ocr_engine.extract_from_pdf_bytes(pdf_bytes)
    data = data_extractor.extract_fields(ocr.text, DocumentType.ASSET_REGISTER, words=ocr.words)

    # Zero-quantity row (EQP-002) must be rejected; only EQP-001 and EQP-003 remain
    assert data["equipment_count"] == 2
    assert data["total_equipment_entries"] == 2
    assert data["total_equipment_quantity"] == 8
    ids = [e["equipment_id"] for e in data["equipment"]]
    assert ids == ["EQP-001", "EQP-003"]
    assert data["equipment"][0]["page_number"] == 1
    assert data["equipment"][1]["page_number"] == 2


def test_missing_equipment_produces_red(client):
    """Asset register containing only headers/empty or zero-qty rows yields equipment_count=0 and RED on COMP-ASSET-15."""
    empty_register_text = """
    Laboratory Equipment Asset Register
    Equipment ID | Asset ID No. | Equipment Name | Laboratory | Qty | Status
    TOTAL All Laboratories 0
    """
    data = data_extractor.extract_fields(empty_register_text, DocumentType.ASSET_REGISTER)
    assert data["equipment_count"] == 0

    db = SessionLocal()
    try:
        compliance_service.seed_default_rules(db)
        rule = next(r for r in compliance_service.active_rules(db) if r.rule_code == "COMP-ASSET-15")
        user = db.query(User).filter(User.email == "principal@apex.edu.in").first()
        app = Application(
            application_number=f"TEST-AST-{uuid.uuid4().hex[:6]}",
            institution_id=user.id,
            institution_name="Test Engineering College",
            requested_intake=120,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.SUBMITTED,
        )
        doc = Document(
            application_id=app.id,
            doc_type=DocumentType.ASSET_REGISTER,
            original_filename="empty_register.pdf",
            storage_path="test/empty_register.pdf",
            file_size=1024,
            mime_type="application/pdf",
            content_hash="1" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data=data,
            is_current=True,
        )
        facts = build_facts(app, [doc], {}, "unavailable")
        outcome = evaluate_rule(rule, facts)
        assert outcome["rag"] == "red"
        assert outcome["actual"] == "0"
    finally:
        db.close()


def test_aph_rule_input_mapping_for_building_plan_and_asset_register(client):
    """Verify build_facts + evaluate_rule independently pass COMP-BLD-07 and COMP-ASSET-15 from extracted data."""
    bld_data = data_extractor.extract_fields(
        "C101 BLDG-A Ground 10.0 8.0 80.0 Compliant\nC102 BLDG-A First 9.0 7.5 67.5 Compliant",
        DocumentType.BUILDING_PLAN,
    )
    asset_data = data_extractor.extract_fields(
        "LAB-EQ-001 | Digital Storage Oscilloscope | Electronics Laboratory | 4 | Operational",
        DocumentType.ASSET_REGISTER,
    )

    db = SessionLocal()
    try:
        compliance_service.seed_default_rules(db)
        rules = {r.rule_code: r for r in compliance_service.active_rules(db)}
        user = db.query(User).filter(User.email == "principal@apex.edu.in").first()
        app = Application(
            application_number=f"TEST-MAP-{uuid.uuid4().hex[:6]}",
            institution_id=user.id,
            institution_name="Test Engineering College",
            requested_intake=120,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.SUBMITTED,
        )
        d_bld = Document(
            application_id=app.id,
            doc_type=DocumentType.BUILDING_PLAN,
            original_filename="bld.pdf",
            storage_path="test/bld.pdf",
            file_size=100,
            mime_type="application/pdf",
            content_hash="2" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data=bld_data,
            is_current=True,
        )
        d_ast = Document(
            application_id=app.id,
            doc_type=DocumentType.ASSET_REGISTER,
            original_filename="ast.pdf",
            storage_path="test/ast.pdf",
            file_size=100,
            mime_type="application/pdf",
            content_hash="3" * 64,
            status=DocumentStatus.VALIDATED,
            extracted_data=asset_data,
            is_current=True,
        )
        facts = build_facts(app, [d_bld, d_ast], {}, "unavailable")
        assert facts["docs.building_plan.min_classroom_area_sqm"] == 67.5
        assert facts["docs.asset_register.equipment_count"] == 1

        out_bld = evaluate_rule(rules["COMP-BLD-07"], facts)
        out_ast = evaluate_rule(rules["COMP-ASSET-15"], facts)
        assert out_bld["rag"] == "green"
        assert out_bld["actual"] == "67.5"
        assert out_ast["rag"] == "green"
        assert out_ast["actual"] == "1"
    finally:
        db.close()
