"""FastAPI application entrypoint for the AICTE validation platform (Validex)."""

import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api import api_router
from app.core import request_context
from app.core.config import IS_WORKERS, settings
from app.core.database import SessionLocal, sync_schema
from app.core.security import hash_password, verify_password
from app.mock_authority.service import router as mock_authority_router
from app.models.user import User, UserRole
from app.services.compliance_service import compliance_service

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Demo accounts (synthetic). Seeded only outside production.
DEMO_USERS = [
    ("admin@aicte-india.org", "admin123", "AICTE Approval Bureau (Admin)", UserRole.ADMIN, "AICTE Headquarters, New Delhi"),
    ("scrutiny@aicte-india.org", "scrutiny123", "Regional Scrutiny Officer", UserRole.SCRUTINY, "AICTE Regional Office"),
    ("expert@aicte-india.org", "expert123", "Expert Visit Committee Member", UserRole.EXPERT, "AICTE Expert Panel"),
    ("principal@apex.edu.in", "apex123", "Dr. S. K. Ramanathan (Principal)", UserRole.INSTITUTION, "Apex Institute of Technology & Engineering"),
    ("principal@zenith.edu.in", "zenith123", "Dr. R. Malhotra (Director)", UserRole.INSTITUTION, "Zenith College of Engineering & Research"),
    ("principal@crescent.edu.in", "crescent123", "Dr. A. Fernandes (Principal)", UserRole.INSTITUTION, "Crescent Institute of Technology"),
    ("principal@synthetic.edu.in", "synthetic123", "Dr. S. Venkatesh (Principal)", UserRole.INSTITUTION, "Synthetic Institute of Technology"),
]


def init_db():
    from app.core.storage import storage
    storage._require()
    sync_schema()
    db = SessionLocal()
    try:
        seed_demo = os.getenv("SEED_DEMO", "true").lower() in ("true", "1", "yes")
        if not settings.is_production and seed_demo:
            for email, password, name, role, inst in DEMO_USERS:
                user = db.query(User).filter(User.email == email).first()
                if user is None:
                    db.add(User(email=email, hashed_password=hash_password(password), full_name=name, role=role, institution_name=inst))
                elif not verify_password(password, user.hashed_password):
                    # Upgrade demo accounts created with an older hashing scheme
                    user.hashed_password = hash_password(password)
            db.commit()
        compliance_service.seed_default_rules(db)
        if not settings.is_production and seed_demo and not IS_WORKERS and settings.ENVIRONMENT.lower() != "test":
            from app.services.synthetic_seed import seed_synthetic_institution
            seed_synthetic_institution(db)
        if not settings.USE_CELERY:
            from app.models.demo_document_run import DemoDocumentRun
            from app.models.document import Document, DocumentStatus
            stalled = db.query(Document).filter(Document.status == DocumentStatus.PROCESSING).all()
            for doc in stalled:
                doc.status = DocumentStatus.FAILED
                doc.processing_stage = "interrupted_by_restart"
            stalled_runs = db.query(DemoDocumentRun).filter(DemoDocumentRun.status == "processing").all()
            for run in stalled_runs:
                run.status = "failed"
                run.verification_outcome = "failed"
                run.error_message = "Processing interrupted by service restart; please retry."
            if stalled or stalled_runs:
                db.commit()
    finally:
        db.close()


_lifespan_initialized = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _lifespan_initialized
    if not _lifespan_initialized:
        logger.info("Starting Tracenza backend...")
        init_db()
        _lifespan_initialized = True
    yield


app = FastAPI(
    title=settings.APP_NAME,
    description=(
        "AI decision-support for AICTE application validation: OCR extraction, configurable checklists, "
        "tampering indicators, issuing-authority verification, infrastructure CV and a hash-chained audit ledger. "
        "All AI outputs are advisory; decisions are recorded by authorised officials."
    ),
    version="2.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_origin_regex=None if settings.is_production else r"^https://.*(\.vercel\.app|\.onrender\.com)$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    forwarded = request.headers.get("x-forwarded-for")
    request_context.client_ip.set(forwarded.split(",")[0].strip() if forwarded else (request.client.host if request.client else None))
    request_context.actor_role.set(None)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


app.include_router(api_router)
# Simulated issuing authorities, served in-process for local demos (separate container in docker-compose)
app.include_router(mock_authority_router)


def _engines() -> dict:
    """Which ML engines are installed (checked without loading any model)."""
    import importlib.util
    import os
    import shutil
    from app.ml.detectors import ONNX_WEIGHTS

    has = lambda m: importlib.util.find_spec(m) is not None  # noqa: E731
    ocr = [n for n, ok in (("easyocr", has("easyocr")), ("tesseract", has("pytesseract") and shutil.which("tesseract"))) if ok]
    det = [n for n, ok in (("onnxruntime", has("onnxruntime") and os.path.exists(ONNX_WEIGHTS)), ("ultralytics", has("ultralytics"))) if ok]
    return {"ocr": ocr or ["pdf-text-only"], "detector": det or ["none"]}


@app.get("/health")
def health_check():
    return {"status": "healthy", "app": settings.APP_NAME, "version": "2.1.0",
            "async_mode": "celery" if settings.USE_CELERY else "background-tasks",
            "authority_connector": "http" if settings.AUTHORITY_API_URL else "in-process-mock",
            "engines": _engines(),
            "graph": _graph_backend(), "geodata_provider": settings.GEODATA_PROVIDER,
            "storage": _storage_backend()}


def _graph_backend() -> str:
    from app.services.graph_service import graph_service
    return graph_service.backend


def _storage_backend() -> str:
    from app.core.storage import storage
    return storage.backend_name


@app.get("/")
def root():
    return {"message": f"Welcome to {settings.APP_NAME} API", "docs": "/docs", "health": "/health"}
