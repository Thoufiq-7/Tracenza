"""Seed the 9-document Synthetic Institute of Technology dossier for both Institution Portal and Scrutiny Officer."""

import logging
import os

from sqlalchemy.orm import Session

from app.core.config import BACKEND_DIR
from app.core.security import hash_password
from app.models.application import AIRecommendation, Application, ApplicationCategory, ApplicationStatus, WorkflowStage
from app.models.document import Document, DocumentType
from app.models.user import User, UserRole
from app.services.document_service import document_service
from app.services.validation_service import validation_service

logger = logging.getLogger(__name__)

SYNTHETIC_APP_NUMBER = "AICTE-2026-SYN001"
SYNTHETIC_EMAIL = "principal@synthetic.edu.in"
SYNTHETIC_DOCS: list[tuple[DocumentType, str]] = [
    (DocumentType.LAND_DOCUMENT, "institutional_lease_agreement.pdf"),
    (DocumentType.FIRE_SAFETY, "fire_safety_inspection_certificate.pdf"),
    (DocumentType.NOC, "university_affiliation_noc.pdf"),
    (DocumentType.BUILDING_PLAN, "building_approval_occupancy_report.pdf"),
    (DocumentType.FACULTY_LIST, "faculty_information_staff_register.pdf"),
    (DocumentType.AFFIDAVIT, "institutional_undertaking.pdf"),
    (DocumentType.ASSET_REGISTER, "infrastructure_details_report.pdf"),
    (DocumentType.OTHER, "land_ownership_property_report.pdf"),
    (DocumentType.OTHER, "cross_document_consistency_report.pdf"),
]


def _synthetic_dir() -> str | None:
    repo_root = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
    for candidate in (
        os.path.join(repo_root, "sample_docs", "demo", "synthetic"),
        os.path.join(BACKEND_DIR, "demo_data", "synthetic"),
    ):
        if os.path.isdir(candidate):
            return candidate
    return None


def seed_synthetic_institution(db: Session) -> Application | None:
    """Ensure Synthetic Institute of Technology (SYN-INST-001) and its 9 PDFs exist in Submitted/Scrutiny state."""
    existing = db.query(Application).filter(Application.application_number == SYNTHETIC_APP_NUMBER).first()
    if existing is not None and db.query(Document).filter(Document.application_id == existing.id).count() > 0:
        return existing

    src_dir = _synthetic_dir()
    if not src_dir:
        logger.info("Synthetic demo document folder not found; skipping dossier seed.")
        return existing

    user = db.query(User).filter(User.email == SYNTHETIC_EMAIL).first()
    if user is None:
        user = User(
            email=SYNTHETIC_EMAIL,
            hashed_password=hash_password("synthetic123"),
            full_name="Dr. S. Venkatesh (Principal)",
            role=UserRole.INSTITUTION,
            institution_name="Synthetic Institute of Technology",
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    app = existing
    if app is None:
        app = Application(
            application_number=SYNTHETIC_APP_NUMBER,
            institution_id=user.id,
            institution_name="Synthetic Institute of Technology",
            permanent_id="SYN-INST-001",
            requested_intake=300,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.SUBMITTED,
            stage=WorkflowStage.SCRUTINY.value,
            ai_recommendation=AIRecommendation.PENDING,
        )
        db.add(app)
        db.commit()
        db.refresh(app)

    ingested = 0
    for doc_type, filename in SYNTHETIC_DOCS:
        fpath = os.path.join(src_dir, filename)
        if not os.path.exists(fpath):
            logger.warning("Missing synthetic sample file %s", fpath)
            continue
        with open(fpath, "rb") as f:
            file_bytes = f.read()
        doc = document_service.create_document(db, app, file_bytes, filename, user.id, doc_type)
        document_service.process_document(db, doc.id, user.id)
        ingested += 1

    if ingested > 0:
        validation_service.validate_application(db, app.id, user.id)
        logger.info("Seeded Synthetic Institute of Technology dossier (%s) with %d documents.", SYNTHETIC_APP_NUMBER, ingested)
    return app
