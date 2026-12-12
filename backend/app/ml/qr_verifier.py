"""Find and verify signed QR codes on certificates, and detect embedded PDF digital signatures."""

from __future__ import annotations

import io
import logging
from typing import Any

try:
    import fitz
    HAS_FITZ = True
except ImportError:  # pragma: no cover
    fitz = None
    HAS_FITZ = False

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:  # pragma: no cover
    np = None
    HAS_NUMPY = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = None
    HAS_PIL = False

from app.mock_authority.keys import parse_and_verify

logger = logging.getLogger(__name__)

try:
    import cv2
    HAS_OPENCV = True
except ImportError:  # pragma: no cover
    HAS_OPENCV = False


def _pages_as_images(file_bytes: bytes, is_pdf: bool, max_pages: int | None = None) -> list[np.ndarray]:
    if is_pdf:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        try:
            out = []
            limit = len(doc) if max_pages is None else min(len(doc), max_pages)
            for idx in range(limit):
                pix = doc[idx].get_pixmap(dpi=200)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                try:
                    out.append(np.array(img.convert("RGB")))
                finally:
                    img.close()
                    pix = None
            return out
        finally:
            doc.close()
    img = Image.open(io.BytesIO(file_bytes))
    try:
        return [np.array(img.convert("RGB"))]
    finally:
        img.close()


def _embedded_images(file_bytes: bytes, max_pages: int | None = None) -> list[np.ndarray]:
    """Raster images embedded in a PDF (a QR is usually inserted as a lossless image)."""
    out = []
    doc = fitz.open(stream=file_bytes, filetype="pdf")
    try:
        limit = len(doc) if max_pages is None else min(len(doc), max_pages)
        for idx in range(limit):
            for img_ref in doc[idx].get_images(full=True)[:6]:
                try:
                    info = doc.extract_image(img_ref[0])
                    im = Image.open(io.BytesIO(info["image"]))
                    try:
                        arr = np.array(im.convert("RGB"))
                    finally:
                        im.close()
                    if min(arr.shape[:2]) >= 60:
                        out.append(arr)
                except Exception:
                    continue
        return out
    finally:
        doc.close()


MAX_DECODE_SIDE = 2400  # cap upscaling so a full-page search cannot spike memory on small hosts


def _try_decode(gray: np.ndarray, detectors) -> str | None:
    scales = [s for s in (1, 2, 3) if max(gray.shape) * s <= MAX_DECODE_SIDE] or [1]
    for det in detectors:
        for scale in scales:
            img = gray if scale == 1 else cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_NEAREST)
            img = cv2.copyMakeBorder(img, 20, 20, 20, 20, cv2.BORDER_CONSTANT, value=255)
            try:
                text, _, _ = det.detectAndDecode(img)
            except Exception:
                text = None
            if text:
                return text
    return None


def decode_qr_codes(file_bytes: bytes, is_pdf: bool) -> list[str]:
    if not HAS_OPENCV or not (HAS_PIL and HAS_NUMPY) or (is_pdf and not HAS_FITZ):
        return []
    detectors = [cv2.QRCodeDetector()]
    if hasattr(cv2, "QRCodeDetectorAruco"):
        detectors.append(cv2.QRCodeDetectorAruco())
    found: list[str] = []

    if is_pdf:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        try:
            # 1. Check embedded images page-by-page sequentially (bounded memory)
            for idx in range(len(doc)):
                for img_ref in doc[idx].get_images(full=True)[:6]:
                    try:
                        info = doc.extract_image(img_ref[0])
                        im = Image.open(io.BytesIO(info["image"]))
                        try:
                            arr = np.array(im.convert("RGB"))
                        finally:
                            im.close()
                        if min(arr.shape[:2]) >= 60:
                            text = _try_decode(cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY), detectors)
                            if text:
                                found.append(text)
                    except Exception:
                        continue
                if found:
                    break
            # 2. If not found in embedded images, render pages one at a time across ALL pages
            if not found:
                for idx in range(len(doc)):
                    pix = doc[idx].get_pixmap(dpi=200)
                    im = Image.open(io.BytesIO(pix.tobytes("png")))
                    try:
                        img = np.array(im.convert("RGB"))
                    finally:
                        im.close()
                        pix = None
                    gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
                    h, w = gray.shape
                    regions = [gray, gray[h // 2:, : w // 2], gray[h // 2:, w // 2:], gray[: h // 2, : w // 2], gray[: h // 2, w // 2:]]
                    for region in regions:
                        text = _try_decode(region, detectors[:1])
                        if text:
                            found.append(text)
                            break
                    if found:
                        break
        finally:
            doc.close()
    else:
        for img in _pages_as_images(file_bytes, is_pdf=False):
            gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
            h, w = gray.shape
            regions = [gray, gray[h // 2:, : w // 2], gray[h // 2:, w // 2:], gray[: h // 2, : w // 2], gray[: h // 2, w // 2:]]
            for region in regions:
                text = _try_decode(region, detectors[:1])
                if text:
                    found.append(text)
                    break
            if found:
                break
    return list(dict.fromkeys(found))


def verify_qr(file_bytes: bytes, is_pdf: bool) -> dict[str, Any] | None:
    """Return the verification of the first recognised signed QR code, or None if no QR present."""
    codes = decode_qr_codes(file_bytes, is_pdf)
    if not codes:
        return None
    results = [parse_and_verify(c) for c in codes]
    signed = [r for r in results if r["format_ok"]]
    return signed[0] if signed else {**results[0], "raw": codes[0][:200]}


def pdf_signature_info(file_bytes: bytes) -> dict[str, Any]:
    """Detect embedded PDF digital signatures. Full PKI validation needs the CA chain (manual step)."""
    if not HAS_FITZ:
        return {"has_signature_fields": False}
    try:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
        fields = []
        for page in doc:
            for w in page.widgets() or []:
                if w.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE:
                    fields.append({"name": w.field_name, "signed": bool(getattr(w, "is_signed", False))})
        return {"has_signature_fields": bool(fields), "fields": fields, "sigflags": doc.get_sigflags()}
    except Exception as e:
        return {"has_signature_fields": False, "error": str(e)}
