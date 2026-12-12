"""Regression tests for complete multi-page PDF OCR, extraction, forensics, and validation."""

import glob
import io
import os
import uuid

import fitz
from PIL import Image, ImageDraw

from app.core.database import SessionLocal
from app.ml.forgery_detector import forgery_detector
from app.ml.ocr_engine import OCRResult, ocr_engine
from app.models.document import Document, DocumentType
from app.services.document_service import document_service


def _make_blank_raster_pdf(num_pages: int) -> bytes:
    """Create a multi-page scanned PDF where every page is an embedded image without native text."""
    doc = fitz.open()
    for pno in range(num_pages):
        page = doc.new_page(width=595, height=842)
        im = Image.new("RGB", (600, 800), color=(255, 255, 255))
        draw = ImageDraw.Draw(im)
        draw.rectangle([40, 40, 560, 120], outline=(30, 30, 30), width=2)
        draw.text((60, 70), f"SCANNED PAGE {pno + 1}", fill=(0, 0, 0))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        page.insert_image(fitz.Rect(20, 20, 575, 822), stream=buf.getvalue())
    out = doc.tobytes()
    doc.close()
    return out


def test_multipage_four_page_digital_pdf_extraction_and_preservation():
    """Four-page digitally generated PDF: every page is processed with page numbers and boundaries preserved."""
    doc = fitz.open()
    page_texts = [
        "INSTITUTIONAL FIRE SAFETY COMPLIANCE DOSSIER\nPage 1 Overview\nSynthetic Institute of Technology",
        "SECTION 2: EQUIPMENT INVENTORY\nHydrant Network Verified across Block A and Block B.",
        "SECTION 3: AUTHORITY DETAILS\nIssued by: State Fire and Rescue Directorate",
        "SECTION 4: VALIDITY\nCertificate No: FSA/2026/444\nDate of Issue: 15 August 2026\nValid Up to: 14 August 2028",
    ]
    for txt in page_texts:
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 72), txt, fontsize=11, fontname="helv")
    pdf_bytes = doc.tobytes()
    doc.close()

    res = ocr_engine.extract_from_pdf_bytes(pdf_bytes)
    assert res.page_count == 4
    assert res.engine == "pdf-native"
    assert len(res.pages) == 4
    for idx, entry in enumerate(res.pages, start=1):
        assert entry["page_number"] == idx
        assert entry["ocr_used"] is False
        assert entry["status"] == "processed"
    assert "Block A and Block B" in res.pages[1]["extracted_text"]
    assert "FSA/2026/444" in res.pages[3]["extracted_text"]
    assert "--- Page Break ---" in res.text


def test_multipage_four_page_scanned_pdf_triggers_ocr_per_page(monkeypatch):
    """Four-page image-only scanned PDF: OCR runs on every page and preserves page numbers."""
    pdf_bytes = _make_blank_raster_pdf(4)
    seen_calls: list[int] = []

    def fake_image_ocr(image):
        idx = len(seen_calls) + 1
        seen_calls.append(idx)
        return OCRResult(
            f"SCANNED CONTENT PAGE {idx}\nCertificate No: SCAN-{idx:03d}\nValid Up to: 31 December 2027",
            0.88,
            "easyocr",
            words=[{"text": f"SCAN-{idx:03d}", "bbox": [100, 100, 220, 130], "confidence": 0.9, "page": 0, "unit": "px"}],
        )

    monkeypatch.setattr(ocr_engine, "extract_from_image", fake_image_ocr)
    res = ocr_engine.extract_from_pdf_bytes(pdf_bytes)

    assert len(seen_calls) == 4
    assert res.page_count == 4
    assert len(res.pages) == 4
    assert all(p["ocr_used"] is True for p in res.pages)
    assert [p["page_number"] for p in res.pages] == [1, 2, 3, 4]
    assert "SCAN-004" in res.pages[3]["extracted_text"]
    assert "SCAN-004" in res.text


def test_multipage_page4_only_critical_fields_processed_end_to_end(client, apex, officer):
    """PDF with introductory text on page 1 and critical statutory fields ONLY on page 4 (end-to-end DB + API)."""
    doc = fitz.open()
    for pno in range(4):
        page = doc.new_page(width=595, height=842)
        if pno == 0:
            page.insert_text(
                (50, 72),
                "FIRE SAFETY INSPECTION REPORT\n"
                "Institution Name: Apex Institute of Technology & Engineering\n"
                "Cover page introductory notes and premises overview without expiry or certificate fields. " * 2,
                fontsize=11,
                fontname="helv",
            )
        elif pno < 3:
            page.insert_text(
                (50, 72),
                f"Page {pno + 1} Technical Checklist and Staircase Clearance Observations\n"
                "Sprinkler pressure and exit signage verified in academic blocks.",
                fontsize=11,
                fontname="helv",
            )
        else:
            page.insert_text(
                (50, 72),
                "ANNEXURE IV - STATUTORY FIRE NOC PARTICULARS\n"
                "Certificate No: FIRE/2026/PAGE4ONLY\n"
                "Date of Issue: 01 January 2026\n"
                "Valid Up to: 31 December 2028\n"
                "Issued by: Directorate of Fire Services",
                fontsize=11,
                fontname="helv",
            )
    pdf_bytes = doc.tobytes()
    doc.close()

    # Create draft application and upload the 4-page PDF via API
    app_res = client.post(
        "/api/applications",
        headers=apex,
        json={"category": "eoa", "academic_year": "2026-2027", "requested_intake": 120},
    )
    assert app_res.status_code == 201, app_res.text
    app_id = app_res.json()["id"]

    up = client.post(
        "/api/documents/upload",
        headers=apex,
        data={"application_id": app_id, "doc_type": "fire_safety"},
        files={"file": ("page4_fire_noc.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 201, up.text
    doc_id = up.json()["id"]

    res = client.get(f"/api/documents/{doc_id}", headers=officer)
    assert res.status_code == 200, res.text
    api_doc = res.json()
    assert api_doc["page_count"] == 4
    ed_api = api_doc["extracted_data"]
    assert ed_api["total_pages"] == 4
    assert len(ed_api["pages"]) == 4

    db = SessionLocal()
    try:
        stored = db.query(Document).filter(Document.id == uuid.UUID(doc_id)).first()
        assert stored is not None
        assert stored.page_count == 4
        ed = stored.extracted_data or {}
        assert ed.get("total_pages") == 4
        assert len(ed.get("pages") or []) == 4
        assert "FIRE/2026/PAGE4ONLY" in (ed.get("full_text") or "")
        assert ed.get("certificate_number") == "FIRE/2026/PAGE4ONLY"
        assert ed.get("valid_until_iso") == "2028-12-31"
        assert 4 in (ed.get("field_pages") or {}).get("certificate_number", [])
        assert 4 in (ed.get("field_pages") or {}).get("valid_until", [])
        assert (ed.get("field_locations") or {}).get("certificate_number", {}).get("page") == 3
    finally:
        db.close()


def test_multipage_forensics_detects_typography_tampering_on_page3_and_beyond_page5():
    """Clean pages 1, 2, 4, 5 must NOT hide suspicious typography modifications on page 3 or page 6."""
    doc = fitz.open()
    for pno in range(6):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 60), f"SECTION {pno + 1}: COMPLIANCE SCHEDULE", fontsize=14, fontname="hebo")
        if pno == 2:
            # Tampered amount mid-sentence on page 3 (outlier font + size mismatch + 1.4pt baseline shift)
            page.insert_text((50, 130), "Sanctioned student intake is ", fontsize=10.5, fontname="tiro")
            page.insert_text((185, 131.4), "960", fontsize=9.0, fontname="cour")
            page.insert_text((210, 130), " seats approved for Madurai campus.", fontsize=10.5, fontname="tiro")
        elif pno == 5:
            # Cover-up white box over old value on page 6 (tests beyond previous 5-page cap!)
            page.insert_text((50, 150), "Old Expiry: 01 Jan 2020", fontsize=10.5, fontname="tiro")
            page.draw_rect(fitz.Rect(48, 138, 220, 160), color=(1, 1, 1), fill=(1, 1, 1))
            page.insert_text((50, 150), "Altered Expiry: 31 Dec 2030", fontsize=10.5, fontname="tiro")
        else:
            page.insert_text(
                (50, 130),
                f"Standard verified paragraph text on page {pno + 1} referencing section code 10{pno + 1} for compliance review.",
                fontsize=10.5,
                fontname="tiro",
            )
    pdf_bytes = doc.tobytes()
    doc.close()

    report = forgery_detector.analyze_document(pdf_bytes, "six_page_tampered.pdf")
    report_dict = report.to_dict()

    assert report_dict["total_pages"] == 6
    assert report_dict["pages_analyzed"] == 6
    assert report_dict["is_suspected"] is True
    assert report.evidence_image is not None

    font_p3 = [i for i in report.indicators if i.get("method") == "Font consistency" and i.get("page") == 3]
    assert font_p3, f"Expected typography anomaly on page 3, got: {report.indicators}"
    assert font_p3[0]["risk_classification"] == "Requires manual review"

    cover_p6 = [i for i in report.indicators if i.get("method") == "Cover-up detection" and i.get("page") == 6]
    assert cover_p6, f"Expected cover-up detection on page 6 (beyond old 5-page cap), got: {report.indicators}"
    assert cover_p6[0]["boxes"][0]["page"] == 5


def test_multipage_legitimate_headings_and_tables_across_pages_stay_clean():
    """Legitimate multi-page PDF with varied bold headings, footers, and tables across 4 pages triggers zero false positives."""
    doc = fitz.open()
    for pno in range(4):
        page = doc.new_page(width=595, height=842)
        page.insert_text((50, 55), f"ANNEXURE {pno + 1} - STATUTORY COMPLIANCE TABLE", fontsize=15, fontname="hebo")
        page.insert_text((50, 95), f"Document Ref: SIT/2026/{100 + pno}", fontsize=10, fontname="hebo")
        # Multi-column table header + rows across pages
        page.insert_text((50, 140), "Item No", fontsize=10, fontname="hebo")
        page.insert_text((170, 140), "Particulars", fontsize=10, fontname="hebo")
        page.insert_text((420, 140), "Verified Value", fontsize=10, fontname="hebo")
        for r in range(3):
            y = 165 + r * 24
            page.insert_text((50, y), f"{pno + 1}.{r + 1}", fontsize=10, fontname="helv")
            page.insert_text((170, y), f"Compliance Clause 4.{r + 1}", fontsize=10, fontname="helv")
            page.insert_text((420, y), f"{120 + r * 15} Sqm", fontsize=10, fontname="helv")
        page.insert_text((50, 790), f"Page {pno + 1} of 4", fontsize=9, fontname="helv")
    pdf_bytes = doc.tobytes()
    doc.close()

    report = forgery_detector.analyze_document(pdf_bytes, "clean_multipage_tables.pdf")
    assert report.level == "none"
    assert report.typography_assessment == "No significant typography anomaly"
    assert report.indicators == []
    assert report.total_pages == 4
    assert report.pages_analyzed == 4


def test_multipage_mixed_text_and_scanned_pages(monkeypatch):
    """Mixed PDF: pages 1 & 3 are native digital text; page 2 is purely scanned image; page 4 has short header + scan image."""
    doc = fitz.open()
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((50, 72), "MIXED PDF PAGE 1 NATIVE TEXT\nLand Area: 4.5 Acres\nSurvey No: MDU-101 and MDU-102", fontsize=11, fontname="helv")

    p2 = doc.new_page(width=595, height=842)
    im2 = Image.new("RGB", (500, 700), (255, 255, 255))
    buf2 = io.BytesIO()
    im2.save(buf2, "PNG")
    p2.insert_image(fitz.Rect(20, 20, 550, 800), stream=buf2.getvalue())

    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((50, 72), "MIXED PDF PAGE 3 NATIVE TEXT\nAgreement Reference: LSE/2026/MIXED", fontsize=11, fontname="helv")

    p4 = doc.new_page(width=595, height=842)
    p4.insert_text((50, 40), "SYNTHETIC INSTITUTE ANNEXURE", fontsize=10, fontname="hebo")
    p4.insert_image(fitz.Rect(20, 80, 550, 780), stream=buf2.getvalue())

    pdf_bytes = doc.tobytes()
    doc.close()

    ocr_pages_called: list[int] = []

    def fake_img_ocr(img):
        call_num = len(ocr_pages_called) + 1
        ocr_pages_called.append(call_num)
        if call_num == 1:
            return OCRResult("SCANNED ANNEXURE PAGE 2\nRegistrar Stamp Verified 2026", 0.91, "easyocr", [])
        return OCRResult("SCANNED SCHEDULE PAGE 4\nLease Valid Up to: 31 March 2032", 0.89, "easyocr", [])

    monkeypatch.setattr(ocr_engine, "extract_from_image", fake_img_ocr)
    res = ocr_engine.extract_from_pdf_bytes(pdf_bytes)

    assert res.page_count == 4
    assert [p["ocr_used"] for p in res.pages] == [False, True, False, True]
    assert "Survey No: MDU-101" in res.pages[0]["extracted_text"]
    assert "SCANNED ANNEXURE PAGE 2" in res.pages[1]["extracted_text"]
    assert "LSE/2026/MIXED" in res.pages[2]["extracted_text"]
    assert "31 March 2032" in res.pages[3]["extracted_text"]
    assert "pdf-native" in res.engine and "easyocr" in res.engine


def test_single_page_pdf_backward_compatibility_and_synthetic_multipage_pdfs():
    """Single-page PDF compatibility remains intact alongside all 9 multi-page Synthetic Institute PDFs."""
    single = fitz.open()
    pg = single.new_page(width=595, height=842)
    pg.insert_text((50, 72), "SINGLE PAGE CERTIFICATE\nCertificate No: SGL/2026/001\nValid Up to: 31 December 2027", fontsize=11, fontname="helv")
    single_bytes = single.tobytes()
    single.close()

    s_ocr = ocr_engine.extract_from_pdf_bytes(single_bytes)
    assert s_ocr.page_count == 1
    assert len(s_ocr.pages) == 1
    assert s_ocr.pages[0]["page_number"] == 1
    assert forgery_detector.analyze_document(single_bytes, "single.pdf").total_pages == 1

    syn_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "sample_docs", "demo", "synthetic"))
    syn_pdfs = sorted(glob.glob(os.path.join(syn_dir, "*.pdf")))
    assert len(syn_pdfs) == 9
    for path in syn_pdfs:
        b = open(path, "rb").read()
        ocr = ocr_engine.extract_from_pdf_bytes(b)
        rep = forgery_detector.analyze_document(b, os.path.basename(path))
        assert ocr.page_count == rep.total_pages == rep.pages_analyzed
        assert len(ocr.pages) == ocr.page_count
        assert all(p["status"] == "processed" and p["char_count"] > 0 for p in ocr.pages)
        assert rep.typography_assessment == "No significant typography anomaly", f"{path}: {rep.indicators}"
