"""Unified object storage client supporting Cloudflare R2 (boto3 S3), MinIO, and local dev fallback."""

import io
import logging
import os
import re
import tempfile
import time
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse

from app.core.config import IS_WORKERS, settings

logger = logging.getLogger(__name__)

try:
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import BotoCoreError, ClientError
    HAS_BOTO3 = True
except ImportError:
    boto3 = None
    BotoConfig = None
    BotoCoreError = Exception
    ClientError = Exception
    HAS_BOTO3 = False

try:
    from minio import Minio
    from minio.error import S3Error
    HAS_MINIO = True
except ImportError:
    Minio = None  # type: ignore[assignment]
    S3Error = Exception  # type: ignore[assignment,misc]
    HAS_MINIO = False

_CONTROL_OR_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")


class StorageConfigurationError(RuntimeError):
    """Raised when object storage credentials or endpoint are missing/invalid."""


class StorageBucketError(RuntimeError):
    """Raised when the configured bucket does not exist or rejects access."""


class StorageUnavailableError(RuntimeError):
    """Raised when object storage is unreachable or times out."""


class StoragePayloadError(ValueError):
    """Raised when an object key, file type, or size violates validation rules."""


class StorageManager:
    """Manages document uploads, streaming downloads, deletes, and short-lived presigned URLs.

    Object keys are server-controlled and validated to prevent path traversal.
    """

    def __init__(self):
        self.bucket = settings.MINIO_BUCKET
        self.r2_bucket = settings.R2_BUCKET_NAME.strip()
        self.local_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "storage_vault"))
        try:
            os.makedirs(self.local_dir, exist_ok=True)
        except OSError:
            self.local_dir = "/tmp/tracenza_storage_vault"
            os.makedirs(self.local_dir, exist_ok=True)
        self.client = None
        self.r2_client = None
        self._minio_verified = False
        self._last_minio_error: Exception | None = None

        if HAS_BOTO3 and settings.has_r2_config and settings.ENVIRONMENT.lower() != "test":
            self.init_r2()
        elif HAS_MINIO and settings.USE_MINIO and settings.ENVIRONMENT.lower() != "test":
            try:
                self._init_minio(
                    retries=4 if self._must_require_remote() else 1,
                    retry_delay=1.0,
                )
            except Exception as e:
                self._last_minio_error = e
                self.client = None
                self._minio_verified = False
                if self._must_require_remote():
                    logger.error("Required S3/MinIO object storage initialization failed: %s", e)
                else:
                    logger.info("MinIO offline (%s); using local storage vault at %s", e, self.local_dir)

    @staticmethod
    def _parse_minio_endpoint(raw_endpoint: str, secure: bool) -> tuple[str, bool, str]:
        """Normalize `http://minio:9000`, `https://...`, or `host:port` into `(host_port, secure, full_url)`."""
        ep = (raw_endpoint or "").strip().rstrip("/")
        if not ep:
            raise StorageConfigurationError("MINIO_ENDPOINT is not configured")
        if "://" in ep:
            parsed = urlparse(ep)
            if not parsed.netloc:
                raise StorageConfigurationError(f"Invalid MINIO_ENDPOINT: {raw_endpoint!r}")
            resolved_secure = parsed.scheme.lower() == "https"
            host_port = parsed.netloc
        else:
            resolved_secure = bool(secure)
            host_port = ep
        scheme = "https" if resolved_secure else "http"
        return host_port, resolved_secure, f"{scheme}://{host_port}"

    def _map_minio_error(self, exc: Exception, operation: str, object_name: str = "") -> Exception:
        if isinstance(exc, S3Error):
            code = str(getattr(exc, "code", "") or "")
            if code in ("NoSuchKey", "NoSuchObject", "404"):
                return FileNotFoundError(object_name or "Object not found in MinIO/S3")
            if code in ("NoSuchBucket",):
                return StorageBucketError(f"S3/MinIO bucket '{self.bucket}' does not exist")
            if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "AccountProblem", "403", "401"):
                return StorageConfigurationError(f"S3/MinIO authorization failed during {operation}: {code}")
            return StorageUnavailableError(f"S3/MinIO error during {operation}: {code or exc}")
        if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
            return StorageUnavailableError(f"S3/MinIO unreachable during {operation}: {exc}")
        return StorageUnavailableError(f"S3/MinIO failure during {operation}: {exc}")

    def _init_minio(self, retries: int = 1, retry_delay: float = 1.0) -> None:
        """Initialize the S3-compatible MinIO client and verify authenticated bucket readiness."""
        if not HAS_MINIO:
            raise StorageConfigurationError("minio package is not installed in this runtime")
        host_port, resolved_secure, _endpoint_url = self._parse_minio_endpoint(
            settings.MINIO_ENDPOINT, settings.MINIO_SECURE
        )
        access_key = (settings.MINIO_ACCESS_KEY or "").strip()
        secret_key = (settings.MINIO_SECRET_KEY or "").strip()
        bucket = (settings.MINIO_BUCKET or "").strip()
        if not (access_key and secret_key and bucket):
            raise StorageConfigurationError("MINIO_ACCESS_KEY, MINIO_SECRET_KEY, and MINIO_BUCKET must be configured")
        self.bucket = bucket

        attempts = max(1, int(retries))
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            client = Minio(
                host_port,
                access_key=access_key,
                secret_key=secret_key,
                secure=resolved_secure,
            )
            try:
                self.client = client
                self._ensure_bucket()
                self._minio_verified = True
                self._last_minio_error = None
                return
            except StorageConfigurationError:
                self.client = None
                self._minio_verified = False
                raise
            except Exception as e:
                last_exc = self._map_minio_error(e, "init_bucket")
                self.client = None
                self._minio_verified = False
                if attempt < attempts and retry_delay > 0:
                    time.sleep(retry_delay)
        if last_exc is not None:
            raise last_exc

    def init_r2(
        self,
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        bucket_name: str | None = None,
    ) -> None:
        """Initialize the S3-compatible boto3 client for private Cloudflare R2 buckets."""
        if not HAS_BOTO3:
            raise StorageConfigurationError("boto3 is not installed in this runtime")
        ep = (endpoint_url or settings.resolved_r2_endpoint).strip()
        ak = (access_key_id or settings.R2_ACCESS_KEY_ID).strip()
        sk = (secret_access_key or settings.R2_SECRET_ACCESS_KEY).strip()
        bk = (bucket_name or settings.R2_BUCKET_NAME).strip()
        if not (ep and ak and sk and bk):
            raise StorageConfigurationError("Cloudflare R2 credentials or bucket name are incomplete")
        self.r2_bucket = bk
        self.r2_client = boto3.client(
            "s3",
            endpoint_url=ep,
            aws_access_key_id=ak,
            aws_secret_access_key=sk,
            region_name="auto",
            config=BotoConfig(
                signature_version="s3v4",
                connect_timeout=5,
                read_timeout=settings.R2_TIMEOUT_SECONDS,
                retries={"max_attempts": 2},
            ),
        )
        logger.info("Initialized Cloudflare R2 storage backend for bucket '%s'", self.r2_bucket)

    @property
    def has_r2(self) -> bool:
        return getattr(self, "r2_client", None) is not None and bool(getattr(self, "r2_bucket", ""))

    @property
    def backend_name(self) -> str:
        if self.has_r2:
            return "cloudflare-r2"
        if getattr(self, "client", None) is not None:
            return "minio"
        return "local-disk"

    def _ensure_bucket(self):
        if not self.client:
            return
        try:
            exists = self.client.bucket_exists(self.bucket)
        except Exception as e:
            raise self._map_minio_error(e, "bucket_exists") from e
        if exists:
            return
        try:
            self.client.make_bucket(self.bucket)
        except S3Error as e:
            if getattr(e, "code", "") in ("BucketAlreadyOwnedByYou", "BucketAlreadyExists"):
                return
            raise self._map_minio_error(e, "make_bucket") from e
        except Exception as e:
            raise self._map_minio_error(e, "make_bucket") from e

    def check_minio_connection(self) -> dict[str, Any]:
        """Verify S3/MinIO connectivity, credentials, and bucket ownership."""
        if getattr(self, "client", None) is None:
            self._init_minio(retries=1, retry_delay=0.0)
        self._ensure_bucket()
        self._minio_verified = True
        _, _, endpoint_url = self._parse_minio_endpoint(settings.MINIO_ENDPOINT, settings.MINIO_SECURE)
        return {
            "connected": True,
            "backend": "minio",
            "bucket": self.bucket,
            "endpoint": endpoint_url,
        }

    @staticmethod
    def validate_object_key(object_name: str) -> str:
        if not object_name or not isinstance(object_name, str):
            raise StoragePayloadError("Invalid object key")
        key = object_name.strip()
        if (
            len(key) > 512
            or key.startswith("/")
            or "\\" in key
            or ".." in key.split("/")
            or _CONTROL_OR_UNSAFE.search(key)
        ):
            raise StoragePayloadError("Unsafe object key")
        return key

    @staticmethod
    def validate_upload_payload(
        file_bytes: bytes,
        content_type: str = "application/octet-stream",
        allowed_types: set[str] | None = None,
    ) -> None:
        if not file_bytes:
            raise StoragePayloadError("File payload is empty")
        max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
        if len(file_bytes) > max_bytes:
            raise StoragePayloadError(f"File exceeds {settings.MAX_UPLOAD_MB} MB limit")
        if allowed_types and content_type not in allowed_types:
            raise StoragePayloadError(f"Unsupported file type: {content_type}")

    def _local_path(self, object_name: str) -> str:
        key = self.validate_object_key(object_name)
        path = os.path.abspath(os.path.join(self.local_dir, key.replace("/", os.sep)))
        if not path.startswith(self.local_dir + os.sep):
            raise StoragePayloadError("Invalid object name")
        return path

    @staticmethod
    def _must_require_remote() -> bool:
        return settings.REQUIRE_MINIO or (settings.is_production and not IS_WORKERS)

    def _require(self):
        if not self._must_require_remote():
            return
        if self.has_r2:
            return
        if getattr(self, "client", None) is None:
            if HAS_MINIO and settings.USE_MINIO and settings.ENVIRONMENT.lower() != "test":
                try:
                    self._init_minio(retries=5, retry_delay=1.0)
                    return
                except Exception as exc:
                    self._last_minio_error = exc
                    raise RuntimeError(
                        "Object storage (Cloudflare R2 or MinIO/S3) is required and must be reachable; "
                        f"refusing ephemeral disk fallback ({exc})."
                    ) from exc
            raise RuntimeError("Object storage (Cloudflare R2 or MinIO/S3) is required and must be reachable; refusing ephemeral disk fallback.")
        if not getattr(self, "_minio_verified", False) and HAS_MINIO and Minio is not None and isinstance(self.client, Minio):
            try:
                self.check_minio_connection()
            except Exception as exc:
                self._last_minio_error = exc
                raise RuntimeError(
                    "Object storage (Cloudflare R2 or MinIO/S3) is required and must be reachable; "
                    f"refusing ephemeral disk fallback ({exc})."
                ) from exc

    def _map_r2_error(self, exc: Exception, operation: str, object_name: str = "") -> Exception:
        if isinstance(exc, ClientError):
            err = exc.response.get("Error") or {}
            code = str(err.get("Code", ""))
            status_code = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
            if code in ("NoSuchKey", "404", "NotFound") or (status_code == 404 and operation != "head_bucket"):
                return FileNotFoundError(object_name or "Object not found in R2")
            if code == "NoSuchBucket" or (status_code == 404 and operation == "head_bucket"):
                return StorageBucketError(f"R2 bucket '{self.r2_bucket}' does not exist")
            if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "403") or status_code in (401, 403):
                return StorageConfigurationError(f"Cloudflare R2 authorization failed during {operation}")
            return StorageUnavailableError(f"Cloudflare R2 error during {operation}: {code or exc}")
        if isinstance(exc, (BotoCoreError, TimeoutError, OSError)):
            return StorageUnavailableError(f"Cloudflare R2 unreachable or timed out during {operation}: {exc}")
        return exc

    def check_r2_connection(self) -> dict[str, Any]:
        """Verify R2 connectivity and bucket existence via head_bucket."""
        if not self.has_r2:
            raise StorageConfigurationError("Cloudflare R2 credentials or bucket are not configured")
        try:
            self.r2_client.head_bucket(Bucket=self.r2_bucket)
            return {
                "connected": True,
                "backend": "cloudflare-r2",
                "bucket": self.r2_bucket,
                "endpoint": settings.resolved_r2_endpoint,
            }
        except Exception as e:
            raise self._map_r2_error(e, "head_bucket") from e

    def head_object(self, object_name: str) -> dict[str, Any] | None:
        key = self.validate_object_key(object_name)
        if self.has_r2:
            try:
                resp = self.r2_client.head_object(Bucket=self.r2_bucket, Key=key)
                return {
                    "size": int(resp.get("ContentLength", 0)),
                    "content_type": resp.get("ContentType", "application/octet-stream"),
                    "etag": str(resp.get("ETag", "")).strip('"'),
                }
            except Exception as e:
                raise self._map_r2_error(e, "head_object", key) from e
        if self.client:
            try:
                st = self.client.stat_object(self.bucket, key)
                return {
                    "size": int(getattr(st, "size", 0) or 0),
                    "content_type": getattr(st, "content_type", None) or "application/octet-stream",
                    "etag": str(getattr(st, "etag", "") or "").strip('"') or None,
                }
            except S3Error as e:
                if getattr(e, "code", "") in ("NoSuchKey", "NoSuchObject", "404"):
                    return None
                if self._must_require_remote():
                    raise self._map_minio_error(e, "stat_object", key) from e
                logger.warning("MinIO stat_object error: %s", e)
            except Exception as e:
                if self._must_require_remote():
                    raise self._map_minio_error(e, "stat_object", key) from e
                logger.warning("MinIO stat_object error: %s", e)
        local_path = self._local_path(key)
        if os.path.exists(local_path):
            return {"size": os.path.getsize(local_path), "content_type": "application/octet-stream", "etag": None}
        return None

    def upload_bytes(self, file_bytes: bytes, object_name: str, content_type: str = "application/octet-stream") -> str:
        key = self.validate_object_key(object_name)
        self.validate_upload_payload(file_bytes, content_type)
        self._require()

        if self.has_r2:
            try:
                self.r2_client.put_object(
                    Bucket=self.r2_bucket,
                    Key=key,
                    Body=file_bytes,
                    ContentType=content_type,
                )
                return key
            except Exception as e:
                raise self._map_r2_error(e, "put_object", key) from e

        if self.client:
            try:
                self._ensure_bucket()
                self.client.put_object(
                    bucket_name=self.bucket,
                    object_name=key,
                    data=io.BytesIO(file_bytes),
                    length=len(file_bytes),
                    content_type=content_type,
                )
                return key
            except Exception as e:
                if self._must_require_remote():
                    if isinstance(e, (StorageConfigurationError, StorageBucketError, StorageUnavailableError)):
                        raise
                    raise self._map_minio_error(e, "put_object", key) from e
                logger.warning(f"MinIO upload error: {e}, falling back to disk.")

        local_path = self._local_path(key)
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            f.write(file_bytes)
        return key

    def get_bytes(self, object_name: str) -> bytes:
        """Return the stored bytes; raises FileNotFoundError when the object does not exist."""
        key = self.validate_object_key(object_name)
        self._require()

        if self.has_r2:
            try:
                response = self.r2_client.get_object(Bucket=self.r2_bucket, Key=key)
                body = response["Body"]
                try:
                    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
                    data = body.read(max_bytes + 1)
                    if len(data) > max_bytes:
                        raise StoragePayloadError(f"Object exceeds {settings.MAX_UPLOAD_MB} MB download limit")
                    return data
                finally:
                    if hasattr(body, "close"):
                        body.close()
            except Exception as e:
                if isinstance(e, StoragePayloadError):
                    raise
                raise self._map_r2_error(e, "get_object", key) from e

        if self.client:
            try:
                response = self.client.get_object(self.bucket, key)
                try:
                    return response.read()
                finally:
                    response.close()
                    response.release_conn()
            except Exception as e:
                mapped = self._map_minio_error(e, "get_object", key)
                if isinstance(mapped, FileNotFoundError):
                    if self._must_require_remote():
                        raise mapped from e
                    logger.warning(f"MinIO get error: {e}, checking local disk.")
                elif self._must_require_remote():
                    raise mapped from e
                else:
                    logger.warning(f"MinIO get error: {e}, falling back to disk.")

        local_path = self._local_path(key)
        if not os.path.exists(local_path):
            raise FileNotFoundError(key)
        with open(local_path, "rb") as f:
            return f.read()

    def download_to_temp(self, object_name: str, suffix: str = "", max_bytes: int | None = None) -> str:
        """Stream an object from R2/storage into a temporary file and return its path.

        Caller is responsible for deleting the temporary file in a finally block.
        """
        key = self.validate_object_key(object_name)
        self._require()
        limit = max_bytes if max_bytes is not None else settings.MAX_UPLOAD_MB * 1024 * 1024
        safe_suffix = re.sub(r"[^A-Za-z0-9._\-]+", "", suffix)[:16]
        fd, temp_path = tempfile.mkstemp(prefix="tracenza_tmp_", suffix=safe_suffix)
        os.close(fd)

        try:
            if self.has_r2:
                try:
                    response = self.r2_client.get_object(Bucket=self.r2_bucket, Key=key)
                except Exception as e:
                    raise self._map_r2_error(e, "get_object", key) from e
                body = response["Body"]
                total = 0
                try:
                    with open(temp_path, "wb") as out:
                        if hasattr(body, "iter_chunks"):
                            for chunk in body.iter_chunks(chunk_size=65536):
                                if not chunk:
                                    continue
                                total += len(chunk)
                                if total > limit:
                                    raise StoragePayloadError(f"Object exceeds {settings.MAX_UPLOAD_MB} MB limit")
                                out.write(chunk)
                        else:
                            data = body.read(limit + 1)
                            if len(data) > limit:
                                raise StoragePayloadError(f"Object exceeds {settings.MAX_UPLOAD_MB} MB limit")
                            out.write(data)
                finally:
                    if hasattr(body, "close"):
                        body.close()
                return temp_path

            data = self.get_bytes(key)
            if len(data) > limit:
                raise StoragePayloadError(f"Object exceeds {settings.MAX_UPLOAD_MB} MB limit")
            with open(temp_path, "wb") as out:
                out.write(data)
            return temp_path
        except Exception:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
            raise

    def delete(self, object_name: str) -> None:
        key = self.validate_object_key(object_name)
        if self.has_r2:
            try:
                self.r2_client.delete_object(Bucket=self.r2_bucket, Key=key)
            except Exception as e:
                raise self._map_r2_error(e, "delete_object", key) from e
        if self.client:
            try:
                self.client.remove_object(self.bucket, key)
            except Exception as e:
                logger.warning(f"MinIO delete error: {e}")
        local_path = self._local_path(key)
        if os.path.exists(local_path):
            os.remove(local_path)

    def get_presigned_url(self, object_name: str, expires_seconds: int | None = None) -> str | None:
        key = self.validate_object_key(object_name)
        ttl = max(60, min(int(expires_seconds or settings.R2_PRESIGN_EXPIRY_SECONDS), 900))
        if self.has_r2:
            # Verify the object exists in R2 before issuing a short-lived signed URL
            self.head_object(key)
            try:
                return self.r2_client.generate_presigned_url(
                    "get_object",
                    Params={"Bucket": self.r2_bucket, "Key": key},
                    ExpiresIn=ttl,
                )
            except Exception as e:
                raise self._map_r2_error(e, "generate_presigned_url", key) from e
        if self.client:
            try:
                return self.client.presigned_get_object(
                    self.bucket, key, expires=timedelta(seconds=ttl)
                )
            except Exception:
                pass
        return None


storage = StorageManager()
