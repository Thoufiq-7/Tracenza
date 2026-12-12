"""Cloudflare Python Workers ASGI entrypoint for the Tracenza FastAPI backend.

Bridges Cloudflare Worker `vars`, secrets (`.dev.vars` / `wrangler secret put`), and
optional Hyperdrive bindings into `os.environ` before importing `app.main`, and maps
the `app` package namespace directly to this directory (`backend/app`).
"""

import os
import sys
import types

_APP_DIR = os.path.dirname(os.path.abspath(__file__))
if "app" not in sys.modules:
    _app_pkg = types.ModuleType("app")
    _app_pkg.__file__ = os.path.join(_APP_DIR, "__init__.py")
    _app_pkg.__path__ = [_APP_DIR]
    _app_pkg.__package__ = "app"
    sys.modules["app"] = _app_pkg

from workers import WorkerEntrypoint, asgi  # noqa: E402

_ENV_KEYS = (
    "APP_NAME",
    "ENVIRONMENT",
    "DEBUG",
    "CORS_ORIGINS",
    "FRONTEND_ORIGINS",
    "DATABASE_URL",
    "SECRET_KEY",
    "ALGORITHM",
    "ACCESS_TOKEN_EXPIRE_MINUTES",
    "USE_CELERY",
    "INLINE_PROCESSING",
    "MAX_CONCURRENT_PROCESSING",
    "USE_MINIO",
    "REQUIRE_MINIO",
    "R2_ACCOUNT_ID",
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET_NAME",
    "R2_ENDPOINT_URL",
    "USE_R2",
    "MAX_UPLOAD_MB",
    "WATERMARK_TEXT",
    "AUTHORITY_API_URL",
    "AUTHORITY_TIMEOUT_SECONDS",
    "MOCK_AUTHORITY_OUTAGE",
    "GEODATA_PROVIDER",
    "OVERPASS_URL",
    "NEO4J_URI",
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "RETENTION_DAYS",
    "SEED_DEMO",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASSWORD",
    "SMTP_FROM",
)

_FASTAPI_APP = None


def _sync_cf_env(cf_env) -> None:
    """Copy Cloudflare Worker environment variables, secrets, and Hyperdrive into os.environ."""
    os.environ["CLOUDFLARE_WORKERS"] = "1"
    if cf_env is None:
        return
    for key in _ENV_KEYS:
        val = getattr(cf_env, key, None)
        if val is not None and isinstance(val, (str, int, float, bool)):
            os.environ[key] = str(val)

    # Use Cloudflare Hyperdrive pooled PostgreSQL string if DATABASE_URL is not set directly
    if not os.environ.get("DATABASE_URL"):
        hyperdrive = getattr(cf_env, "HYPERDRIVE", None)
        if hyperdrive is not None:
            conn_str = getattr(hyperdrive, "connectionString", None)
            if conn_str:
                os.environ["DATABASE_URL"] = str(conn_str)


def _patch_anyio_for_wasm() -> None:
    """Execute sync FastAPI endpoints/dependencies inline (Pyodide WASM has no OS threads)."""
    import anyio.to_thread

    async def _inline_run_sync(func, *args, abandon_on_cancel=False, cancellable=None, limiter=None):
        return func(*args)

    anyio.to_thread.run_sync = _inline_run_sync


def _get_app():
    global _FASTAPI_APP
    if _FASTAPI_APP is None:
        _patch_anyio_for_wasm()
        from app.main import app

        _FASTAPI_APP = app
    return _FASTAPI_APP


class Default(WorkerEntrypoint):
    async def fetch(self, request):
        _sync_cf_env(self.env)
        fastapi_app = _get_app()
        if (request.headers.get("upgrade") or "").lower() == "websocket":
            return await asgi.websocket(fastapi_app, request, self.env)
        return await asgi.fetch(fastapi_app, request, self.env, self.ctx)

