"""Demo Document Registry & Cloudflare R2 Verification Sandbox API."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.services.demo_service import demo_service

router = APIRouter(prefix="/demo", tags=["Demo Documents (Cloudflare R2)"])
DB = Annotated[Session, Depends(get_db)]
CurrentUser = Annotated[User, Depends(get_current_user)]


@router.get("/documents")
def list_demo_documents(
    db: DB,
    current_user: CurrentUser,
    category: str | None = Query(None, description="Filter by demo document category"),
    scenario: str | None = Query(None, description="Filter by scenario: valid, expired, incomplete"),
) -> dict[str, Any]:
    """Return demo document metadata from manifest without preloading R2 files."""
    return demo_service.list_documents(db, current_user, category=category, scenario=scenario)


@router.get("/documents/{document_id}")
def get_demo_document(
    document_id: str,
    db: DB,
    current_user: CurrentUser,
) -> dict[str, Any]:
    """Return metadata and current tenant's latest status for a single demo document."""
    return demo_service.get_document_detail(db, current_user, document_id)


@router.get("/documents/{document_id}/download")
def download_demo_document(
    document_id: str,
    current_user: CurrentUser,
    stream: bool = Query(False, description="Stream bytes through backend instead of presigned URL"),
):
    """Return a short-lived presigned R2 URL or stream the validated demo document."""
    res = demo_service.download_document(document_id, stream=stream)
    if res["mode"] == "stream":
        safe_name = res["filename"].replace('"', "").replace("\r", "").replace("\n", "").replace(";", "_")
        return Response(
            content=res["bytes"],
            media_type=res["content_type"],
            headers={
                "Content-Disposition": f'attachment; filename="{safe_name}"',
                "Cache-Control": "private, no-store",
            },
        )
    return res


@router.post("/documents/{document_id}/load")
def load_demo_document(
    document_id: str,
    db: DB,
    current_user: CurrentUser,
) -> dict[str, Any]:
    """Retrieve one demo document from R2 to temp storage, run verification pipeline, and clean up."""
    return demo_service.load_and_verify(db, current_user, document_id)


@router.get("/documents/{document_id}/status")
def get_demo_document_status(
    document_id: str,
    db: DB,
    current_user: CurrentUser,
    run_id: uuid.UUID | None = Query(None, description="Optional specific verification run ID"),
) -> dict[str, Any]:
    """Return processing status and verification outcomes scoped to the current institution/user."""
    return demo_service.get_run_status(db, current_user, document_id, run_id=run_id)
