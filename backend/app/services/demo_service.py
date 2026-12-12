"""External demo document registry, Cloudflare R2 retrieval, and verification pipeline orchestration."""

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.config import BACKEND_DIR, settings
from app.core.dependencies import is_official
from app.core.storage import (
    StorageBucketError,
    StorageConfigurationError,
    StoragePayloadError,
    StorageUnavailableError,
    storage,
)
from app.models.application import Application, ApplicationCategory, ApplicationStatus
from app.models.compliance_rule import ComplianceRule
from app.models.demo_document_run import DemoDocumentRun
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.user import User
from app.models.validation_result import ValidationResult
from app.models.verification import VerificationStatus
from app.services.audit_service import audit_service
from app.services.document_service import document_service, sniff
from app.services.validation_service import validation_service

logger = logging.getLogger(__name__)

_REPO_ROOT = os.path.abspath(os.path.join(BACKEND_DIR, ".."))
_EXT_BY_TYPE = {
    "application/pdf": ".pdf",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "application/geo+json": ".geojson",
    "video/mp4": ".mp4",
}


class DemoService:
    @staticmethod
    def _manifest_candidates() -> list[str]:
        env_path = os.environ.get("DEMO_MANIFEST_PATH", "").strip()
        candidates = [
            os.path.join(_REPO_ROOT, "demo_data", "manifest.json"),
            os.path.join(BACKEND_DIR, "demo_data", "manifest.json"),
        ]
        return ([env_path] if env_path else []) + candidates

    def load_manifest(self) -> list[dict[str, Any]]:
        for path in self._manifest_candidates():
            if path and os.path.exists(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        payload = json.load(f)
                    docs = payload.get("documents", [])
                    if isinstance(docs, list):
                        return docs
                except Exception as e:
                    logger.error("Failed parsing demo manifest %s: %s", path, e)
                    raise HTTPException(status_code=503, detail="Demo document manifest is unreadable")
        raise HTTPException(status_code=503, detail="Demo document manifest is not available")

    def get_manifest_item(self, document_id: str) -> dict[str, Any]:
        for item in self.load_manifest():
            if item.get("id") == document_id:
                storage.validate_object_key(item.get("object_key", ""))
                return item
        raise HTTPException(status_code=404, detail=f"Unknown demo document ID: {document_id}")

    @staticmethod
    def _latest_run(db: Session, user_id: uuid.UUID, demo_document_id: str) -> DemoDocumentRun | None:
        return (
            db.query(DemoDocumentRun)
            .filter(
                DemoDocumentRun.institution_id == user_id,
                DemoDocumentRun.demo_document_id == demo_document_id,
            )
            .order_by(DemoDocumentRun.created_at.desc())
            .first()
        )

    def list_documents(
        self,
        db: Session,
        user: User,
        category: str | None = None,
        scenario: str | None = None,
    ) -> dict[str, Any]:
        docs = self.load_manifest()
        if category and category.lower() != "all":
            docs = [d for d in docs if str(d.get("category", "")).lower() == category.lower()]
        if scenario and scenario.lower() != "all":
            docs = [d for d in docs if str(d.get("scenario", "")).lower() == scenario.lower()]

        latest_by_doc: dict[str, DemoDocumentRun] = {}
        runs = (
            db.query(DemoDocumentRun)
            .filter(DemoDocumentRun.institution_id == user.id)
            .order_by(DemoDocumentRun.created_at.desc())
            .all()
        )
        for r in runs:
            latest_by_doc.setdefault(r.demo_document_id, r)

        items = []
        for item in docs:
            run = latest_by_doc.get(item["id"])
            items.append({
                "id": item["id"],
                "name": item["name"],
                "category": item["category"],
                "doc_type": item["doc_type"],
                "scenario": item["scenario"],
                "scenario_description": item.get("scenario_description", ""),
                "object_key": item["object_key"],
                "file_type": item["file_type"],
                "file_size": item.get("file_size"),
                "latest_run": (
                    {
                        "run_id": str(run.id),
                        "status": run.status,
                        "verification_outcome": run.verification_outcome,
                        "error_message": run.error_message,
                        "updated_at": run.updated_at.isoformat() if run.updated_at else None,
                    }
                    if run
                    else None
                ),
            })
        return {
            "storage_backend": storage.backend_name,
            "r2_configured": storage.has_r2,
            "documents": items,
        }

    def get_document_detail(self, db: Session, user: User, document_id: str) -> dict[str, Any]:
        item = self.get_manifest_item(document_id)
        run = self._latest_run(db, user.id, document_id)
        payload: dict[str, Any] = {
            "id": item["id"],
            "name": item["name"],
            "category": item["category"],
            "doc_type": item["doc_type"],
            "scenario": item["scenario"],
            "scenario_description": item.get("scenario_description", ""),
            "object_key": item["object_key"],
            "file_type": item["file_type"],
            "file_size": item.get("file_size"),
            "storage_backend": storage.backend_name,
            "latest_run": None,
        }
        if run is not None:
            payload["latest_run"] = self.serialize_run_status(db, user, run)
        return payload

    @staticmethod
    def _map_storage_http_error(exc: Exception) -> HTTPException:
        if isinstance(exc, StorageConfigurationError):
            return HTTPException(status_code=503, detail=str(exc))
        if isinstance(exc, StorageBucketError):
            return HTTPException(status_code=502, detail=str(exc))
        if isinstance(exc, FileNotFoundError):
            return HTTPException(status_code=404, detail=f"Requested demo document missing in object storage: {exc}")
        if isinstance(exc, StorageUnavailableError):
            return HTTPException(status_code=504, detail=str(exc))
        if isinstance(exc, StoragePayloadError):
            msg = str(exc)
            code = 413 if "exceeds" in msg.lower() else 400
            return HTTPException(status_code=code, detail=msg)
        return HTTPException(status_code=500, detail=f"Storage error: {exc}")

    def download_document(self, document_id: str, stream: bool = False) -> dict[str, Any]:
        item = self.get_manifest_item(document_id)
        key = item["object_key"]
        ext = _EXT_BY_TYPE.get(item.get("file_type", ""), "")
        filename = f"{item['id'].lower()}_{os.path.basename(key)}"

        if not storage.has_r2 and settings.is_production and not storage.client:
            raise HTTPException(status_code=503, detail="Cloudflare R2 credentials are not configured")

        if not stream:
            try:
                url = storage.get_presigned_url(key, expires_seconds=settings.R2_PRESIGN_EXPIRY_SECONDS)
            except Exception as e:
                raise self._map_storage_http_error(e) from e
            if url:
                return {
                    "mode": "presigned",
                    "document_id": item["id"],
                    "filename": filename,
                    "content_type": item["file_type"],
                    "download_url": url,
                    "expires_in": max(60, min(settings.R2_PRESIGN_EXPIRY_SECONDS, 900)),
                }
            if not storage.has_r2 and not storage.client:
                # Non-R2 local mode: check if stored in local vault; otherwise surface R2 missing clearly
                local_meta = storage.head_object(key)
                if local_meta is None:
                    raise HTTPException(
                        status_code=503,
                        detail="Cloudflare R2 credentials are not configured and document is not in local storage vault.",
                    )

        temp_path: str | None = None
        try:
            if not storage.has_r2 and not storage.client and storage.head_object(key) is None:
                raise HTTPException(
                    status_code=503,
                    detail="Cloudflare R2 credentials are not configured and document is not in local storage vault.",
                )
            temp_path = storage.download_to_temp(key, suffix=ext)
            with open(temp_path, "rb") as f:
                data = f.read()
            return {
                "mode": "stream",
                "document_id": item["id"],
                "filename": filename,
                "content_type": item["file_type"],
                "bytes": data,
            }
        except HTTPException:
            raise
        except Exception as e:
            raise self._map_storage_http_error(e) from e
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    @staticmethod
    def _get_or_create_sandbox_app(db: Session, user: User) -> Application:
        sandbox_num = f"DEMO-{user.id.hex[:8].upper()}"
        app = (
            db.query(Application)
            .filter(Application.institution_id == user.id, Application.application_number == sandbox_num)
            .first()
        )
        if app is not None:
            return app
        app = Application(
            application_number=sandbox_num,
            institution_id=user.id,
            institution_name=user.institution_name or f"{user.full_name} (Demo Sandbox)",
            permanent_id=(
                "1-2345678901"
                if user.email == "principal@apex.edu.in"
                else "SYN-INST-001"
                if user.email == "principal@synthetic.edu.in"
                else None
            ),
            requested_intake=300,
            category=ApplicationCategory.EOA,
            academic_year="2026-2027",
            status=ApplicationStatus.DRAFT,
        )
        db.add(app)
        db.commit()
        db.refresh(app)
        return app

    @staticmethod
    def _validate_downloaded_bytes(file_bytes: bytes, expected_mime: str) -> tuple[str, str]:
        if not file_bytes:
            raise HTTPException(status_code=400, detail="Retrieved demo file is empty")
        if len(file_bytes) > settings.MAX_UPLOAD_MB * 1024 * 1024:
            raise HTTPException(status_code=413, detail=f"File exceeds {settings.MAX_UPLOAD_MB} MB limit")
        kind, mime = sniff(file_bytes)
        if kind == "pdf":
            try:
                import fitz
                pdf = fitz.open(stream=file_bytes, filetype="pdf")
                if len(pdf) < 1:
                    raise ValueError("PDF has no pages")
            except ImportError:
                pass
            except Exception as e:
                raise HTTPException(status_code=422, detail=f"Invalid or corrupted PDF file: {e}")
        return kind, mime

    def load_and_verify(self, db: Session, user: User, document_id: str) -> dict[str, Any]:
        """Download ONE selected demo document from R2 to a temp file, run verification, and delete temp file."""
        item = self.get_manifest_item(document_id)
        key = item["object_key"]
        doc_type = DocumentType(item["doc_type"])
        app = self._get_or_create_sandbox_app(db, user)

        run = DemoDocumentRun(
            demo_document_id=item["id"],
            institution_id=user.id,
            application_id=app.id,
            document_name=item["name"],
            category=item["category"],
            object_key=key,
            file_type=item["file_type"],
            file_size=int(item.get("file_size") or 0),
            status="processing",
            verification_outcome="pending",
        )
        db.add(run)
        db.commit()
        db.refresh(run)

        temp_path: str | None = None
        try:
            if not storage.has_r2 and not storage.client:
                if settings.is_production or storage.head_object(key) is None:
                    raise StorageConfigurationError("Cloudflare R2 credentials are not configured")

            ext = _EXT_BY_TYPE.get(item.get("file_type", ""), "")
            temp_path = storage.download_to_temp(key, suffix=ext)
            with open(temp_path, "rb") as tf:
                file_bytes = tf.read()

            self._validate_downloaded_bytes(file_bytes, item["file_type"])
            filename = f"{item['id'].lower()}_{os.path.basename(key)}"

            # Reuse existing upload + custody + processing pipeline (without storing raw binary in Postgres)
            prev_doc = (
                db.query(Document)
                .filter(
                    Document.application_id == app.id,
                    Document.doc_type == doc_type,
                    Document.is_current.is_(True),
                )
                .first()
            )
            doc = document_service.create_document(
                db=db,
                app=app,
                file_bytes=file_bytes,
                filename=filename,
                user_id=user.id,
                doc_type=doc_type,
                replaces=prev_doc,
            )
            run.document_id = doc.id
            run.file_size = doc.file_size
            db.commit()

            doc = document_service.process_document(db, doc.id, user.id)
            validation_service.validate_application(db, app.id, user.id)
            db.refresh(doc)

            outcome = self._compute_outcome(db, app, doc)
            run.status = "failed" if doc.status == DocumentStatus.FAILED else "completed"
            run.verification_outcome = outcome
            if doc.status == DocumentStatus.FAILED:
                run.error_message = f"Verification pipeline failed ({doc.processing_stage})"
            db.commit()
            db.refresh(run)

            audit_service.log_event(
                db=db,
                action="DEMO_DOCUMENT_VERIFIED",
                user_id=user.id,
                application_id=app.id,
                details={
                    "demo_document_id": item["id"],
                    "document_id": str(doc.id),
                    "object_key": key,
                    "status": run.status,
                    "verification_outcome": outcome,
                },
            )
            return self.serialize_run_status(db, user, run)
        except Exception as exc:
            db.rollback()
            run_row = db.query(DemoDocumentRun).filter(DemoDocumentRun.id == run.id).first()
            if run_row is not None:
                run_row.status = "failed"
                run_row.verification_outcome = "failed"
                err_detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
                run_row.error_message = str(err_detail)[:500]
                db.commit()
            if isinstance(exc, HTTPException):
                raise
            if isinstance(exc, (StorageConfigurationError, StorageBucketError, FileNotFoundError, StorageUnavailableError, StoragePayloadError)):
                raise self._map_storage_http_error(exc) from exc
            logger.exception("Demo document processing failed for %s: %s", document_id, exc)
            raise HTTPException(status_code=500, detail=f"Verification pipeline failure: {exc}") from exc
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    logger.warning("Failed removing temp demo file %s", temp_path)

    @staticmethod
    def _relevant_findings(db: Session, app: Application, doc: Document) -> list[ValidationResult]:
        matching_rule_codes = {
            r.rule_code
            for r in db.query(ComplianceRule).filter(ComplianceRule.is_active.is_(True)).all()
            if (r.conditions or {}).get("requires_doc") == doc.doc_type.value
        }
        all_findings = db.query(ValidationResult).filter(ValidationResult.application_id == app.id).all()
        relevant = [
            f
            for f in all_findings
            if f.document_id == doc.id or (f.rule_code and f.rule_code in matching_rule_codes)
        ]
        return relevant

    def _compute_outcome(self, db: Session, app: Application, doc: Document) -> str:
        if doc.status == DocumentStatus.FAILED:
            return "failed"
        relevant = self._relevant_findings(db, app, doc)
        verifs = list(doc.verifications or [])

        if doc.status == DocumentStatus.FLAGGED or any(f.rag == "red" for f in relevant):
            return "flagged"
        if any(v.status in (VerificationStatus.MISMATCH, VerificationStatus.EXPIRED) for v in verifs):
            return "flagged"
        if any(f.rag == "amber" for f in relevant):
            return "manual_review"
        if any(v.status in (VerificationStatus.MANUAL_REVIEW, VerificationStatus.UNAVAILABLE, VerificationStatus.PENDING) for v in verifs):
            return "manual_review"
        return "validated"

    def get_run_status(
        self,
        db: Session,
        user: User,
        document_id: str,
        run_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        self.get_manifest_item(document_id)
        if run_id is not None:
            run = (
                db.query(DemoDocumentRun)
                .filter(DemoDocumentRun.id == run_id, DemoDocumentRun.demo_document_id == document_id)
                .first()
            )
            if run is None or (run.institution_id != user.id and not is_official(user)):
                raise HTTPException(status_code=404, detail="Demo verification run not found")
        else:
            run = self._latest_run(db, user.id, document_id)
            if run is None:
                raise HTTPException(status_code=404, detail=f"No verification run found for demo document {document_id}")
        return self.serialize_run_status(db, user, run)

    def serialize_run_status(self, db: Session, user: User, run: DemoDocumentRun) -> dict[str, Any]:
        doc = db.query(Document).filter(Document.id == run.document_id).first() if run.document_id else None
        app = db.query(Application).filter(Application.id == run.application_id).first()
        relevant = self._relevant_findings(db, app, doc) if (app and doc) else []
        authorised = is_official(user)

        red_count = sum(1 for f in relevant if f.rag == "red")
        amber_count = sum(1 for f in relevant if f.rag == "amber")
        rag = (
            "red"
            if run.verification_outcome in ("flagged", "failed") or red_count > 0
            else "amber"
            if run.verification_outcome == "manual_review" or amber_count > 0
            else "green"
        )

        payload: dict[str, Any] = {
            "run_id": str(run.id),
            "demo_document_id": run.demo_document_id,
            "institution_id": str(run.institution_id),
            "application_id": str(run.application_id),
            "document_id": str(run.document_id) if run.document_id else None,
            "document_name": run.document_name,
            "category": run.category,
            "object_key": run.object_key,
            "file_type": run.file_type,
            "file_size": doc.file_size if doc else run.file_size,
            "uploaded_at": (doc.uploaded_at if doc else run.created_at).isoformat(),
            "status": run.status,
            "verification_outcome": run.verification_outcome,
            "rag": rag,
            "processing_stage": doc.processing_stage if doc else run.status,
            "processing_progress": doc.processing_progress if doc else (100 if run.status == "completed" else 0),
            "error_message": run.error_message,
            "findings_count": len(relevant),
            "red_count": red_count,
            "amber_count": amber_count,
            "authorised_details_available": authorised,
        }

        if authorised and doc is not None:
            data = dict(doc.extracted_data or {})
            payload["extracted_fields"] = {
                k: v
                for k, v in data.items()
                if k not in ("raw_text_snippet", "field_locations", "full_text")
            }
            payload["total_pages"] = data.get("total_pages") or doc.page_count
            payload["pages"] = data.get("pages") or []
            payload["findings"] = [
                {
                    "id": str(f.id),
                    "check_type": f.check_type.value,
                    "rag": f.rag,
                    "severity": f.severity.value,
                    "finding": f.finding,
                    "evidence": f.evidence,
                    "fix_hint": f.fix_hint,
                    "rule_code": f.rule_code,
                }
                for f in relevant
            ]
            payload["verifications"] = [
                {
                    "method": v.method.value,
                    "source_authority": v.source_authority,
                    "status": v.status.value,
                    "reason": v.reason,
                }
                for v in doc.verifications
            ]
        return payload


demo_service = DemoService()
