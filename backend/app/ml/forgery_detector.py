"""Document tampering indicators (advisory, evidence-linked).

Digital PDFs are checked structurally, which is far more reliable than pixel forensics on a
rendered page:
  * cover-up boxes: an opaque white shape drawn *after* existing text (whiteout edit)
  * overlapping text: two text runs occupying the same position (old value left underneath)
  * font / baseline inconsistency of a date or number against its neighbours on the line
  * incremental updates: the file was re-saved after creation
  * metadata: editing tools in Creator/Producer, modification long after creation

Raster images (photos, scans, JPEG pages inside PDFs) get:
  * Error Level Analysis normalised by local edge energy (JPEG only; weak signal)
  * copy-move detection via ORB matches clustered by a common displacement
  * EXIF editing-software traces

Each indicator carries a strength (weak/medium/strong), a plain-language reason and, where
possible, a bounding box normalised to the page (0..1). Results are preliminary indicators
for human verification, never proof of forgery.
"""

from __future__ import annotations

import base64
import io
import logging
import re
from collections import Counter, defaultdict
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
    from PIL import Image, ImageDraw, ExifTags
    HAS_PIL = True
except ImportError:  # pragma: no cover
    Image = ImageDraw = ExifTags = None
    HAS_PIL = False

logger = logging.getLogger(__name__)

try:
    import cv2
    HAS_OPENCV = True
except ImportError:  # pragma: no cover
    HAS_OPENCV = False

STRENGTH_POINTS = {"weak": 10, "medium": 25, "strong": 45}
EDITING_TOOLS = [
    "photoshop", "gimp", "canva", "sejda", "pdfescape", "ilovepdf", "smallpdf", "nitro",
    "foxit phantom", "inkscape", "illustrator", "coreldraw", "pixlr", "paint.net", "pdf-xchange editor",
]
DIGITS = re.compile(r"\d")


_STYLE_TOKEN_RE = re.compile(
    r"(?:[-,_ ]+(bold|italic|oblique|regular|roman|medium|semibold|demibold|extrabold|ultrabold|black|heavy|light|thin|book|condensed|narrow|wide|mt|ps|std|pro))+$",
    re.IGNORECASE,
)


def _family(font: str) -> str:
    """Normalize font family, collapsing subset prefixes, Type3 object IDs, and weight/italic styles."""
    f = (font or "").split("+")[-1].strip().lower()
    if f.startswith("type3"):
        return "type3"
    f = _STYLE_TOKEN_RE.sub("", f)
    f = re.split(r"[-,]", f)[0].strip()
    for suffix in ("bold", "italic", "oblique", "regular", "roman", "mt", "ps"):
        if f.endswith(suffix) and len(f) > len(suffix) + 2:
            f = f[: -len(suffix)]
    return f.strip() or "unknown"


def _norm_box(rect, width: float, height: float, page: int = 0, label: str = "") -> dict[str, Any]:
    x0, y0, x1, y1 = rect
    return {
        "page": page,
        "x": round(max(x0, 0) / width, 4),
        "y": round(max(y0, 0) / height, 4),
        "w": round((x1 - x0) / width, 4),
        "h": round((y1 - y0) / height, 4),
        "label": label,
    }


def _overlap_ratio(a, b) -> float:
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    area = max((a[2] - a[0]) * (a[3] - a[1]), 1e-6)
    return (ix * iy) / area


class ForgeryReport:
    def __init__(self, indicators: list[dict[str, Any]], evidence_image: str | None, heatmap: str | None,
                 metadata: dict[str, Any], checks_run: list[str], status: str = "analyzed",
                 total_pages: int = 1, pages_analyzed: int = 1, failed_pages: list[int] | None = None):
        self.indicators = indicators
        self.evidence_image = evidence_image
        self.heatmap = heatmap
        self.metadata = metadata
        self.checks_run = checks_run
        self.status = status
        self.total_pages = total_pages
        self.pages_analyzed = pages_analyzed
        self.failed_pages = failed_pages or []

        typo_indicators = [i for i in indicators if i.get("method") == "Font consistency"]
        non_typo_indicators = [i for i in indicators if i.get("method") != "Font consistency"]

        non_typo_points = sum(STRENGTH_POINTS[i["strength"]] for i in non_typo_indicators)
        # Minor formatting variations stay capped below tampering threshold; typography alone never hits 'high'.
        minor_typo_points = min(sum(STRENGTH_POINTS[i["strength"]] for i in typo_indicators if i["strength"] == "weak"), 15)
        flagged_typo_points = min(sum(STRENGTH_POINTS[i["strength"]] for i in typo_indicators if i["strength"] != "weak"), 35)
        typo_points = min(minor_typo_points + flagged_typo_points, 35)
        self.forgery_score = float(min(non_typo_points + typo_points, 100))

        has_non_typo_strong = any(i["strength"] == "strong" for i in non_typo_indicators)
        if has_non_typo_strong or (non_typo_points > 0 and self.forgery_score >= 60):
            self.level = "high"
        elif self.forgery_score >= 25:
            self.level = "medium"
        elif self.forgery_score > 0:
            self.level = "low"
        else:
            self.level = "none"

        typo_classes = [i.get("risk_classification") for i in typo_indicators if i.get("risk_classification")]
        if "Requires manual review" in typo_classes:
            self.typography_assessment = "Requires manual review"
        elif "Potential typography anomaly" in typo_classes:
            self.typography_assessment = "Potential typography anomaly"
        elif typo_indicators or "Minor formatting variation" in typo_classes:
            self.typography_assessment = "Minor formatting variation"
        else:
            self.typography_assessment = "No significant typography anomaly"

    @property
    def is_tampered(self) -> bool:
        """'Suspected' — enough independent evidence to ask a human to look."""
        return self.level in ("medium", "high")

    @property
    def tampered_regions(self) -> list[dict[str, Any]]:
        return [b for i in self.indicators for b in i.get("boxes", [])]

    def to_dict(self) -> dict[str, Any]:
        page_summary: dict[int, int] = {}
        for ind in self.indicators:
            p = ind.get("page")
            if p is None:
                boxes = ind.get("boxes") or []
                if boxes and boxes[0].get("page") is not None:
                    p = int(boxes[0]["page"]) + 1
            if p is not None:
                page_summary[int(p)] = page_summary.get(int(p), 0) + 1
        return {
            "status": self.status,
            "is_suspected": self.is_tampered,
            "level": self.level,
            "typography_assessment": self.typography_assessment,
            "forgery_score": self.forgery_score,
            "total_pages": self.total_pages,
            "pages_analyzed": self.pages_analyzed,
            "failed_pages": self.failed_pages,
            "page_indicator_counts": {str(k): v for k, v in sorted(page_summary.items())},
            "indicators": self.indicators,
            "checks_run": self.checks_run,
            "metadata": self.metadata,
            "disclaimer": "Preliminary indicators for human verification; not proof of forgery.",
        }


class ForgeryDetector:
    def analyze_document(self, file_bytes: bytes, filename: str = "") -> ForgeryReport:
        is_pdf = file_bytes[:5] == b"%PDF-" or filename.lower().endswith(".pdf")
        if is_pdf and not HAS_FITZ:
            return ForgeryReport([], None, None, {}, ["skipped_no_pymupdf"], status="detector_unavailable")
        if not is_pdf and not (HAS_PIL and HAS_NUMPY):
            return ForgeryReport([], None, None, {}, ["skipped_no_pil"], status="detector_unavailable")
        try:
            if is_pdf:
                return self._analyze_pdf(file_bytes)
            return self._analyze_image_file(file_bytes)
        except Exception as e:
            logger.exception(f"Forensics failed: {e}")
            return ForgeryReport(
                [{"method": "Forensics", "strength": "weak", "description": f"Analysis could not complete: {e}", "boxes": []}],
                None, None, {}, ["error"], status="error",
            )

    # ------------------------------------------------------------------ PDF
    def _analyze_pdf(self, pdf_bytes: bytes) -> ForgeryReport:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        try:
            total_pages = len(doc)
            indicators: list[dict[str, Any]] = []
            checks = ["metadata", "incremental_updates", "cover_up_boxes", "overlapping_text", "font_consistency"]
            meta = {k: v for k, v in (doc.metadata or {}).items() if v}

            indicators += self._pdf_metadata(meta)
            indicators += self._pdf_revisions(pdf_bytes, doc)

            heatmap = None
            all_page_spans: list[list[dict[str, Any]]] = []
            failed_pages: list[int] = []

            # Pass 1: Extract lightweight text spans across ALL pages (no bitmaps stored in RAM)
            for pno in range(total_pages):
                try:
                    spans = self._text_spans(doc[pno])
                    all_page_spans.append(spans)
                except Exception as e:
                    logger.warning(f"Forensic span extraction failed on page {pno + 1}: {e}")
                    all_page_spans.append([])
                    failed_pages.append(pno + 1)

            doc_profile = self._build_typography_profile(all_page_spans)

            # Pass 2: Inspect structural and scanned raster signals on EVERY page sequentially
            pages_analyzed = 0
            for pno in range(total_pages):
                try:
                    page = doc[pno]
                    spans = all_page_spans[pno]
                    w, h = page.rect.width, page.rect.height
                    indicators += self._cover_ups(page, spans, pno, w, h)
                    indicators += self._overlapping_text(spans, pno, w, h)
                    indicators += self._font_inconsistency(spans, pno, w, h, doc_profile)

                    # Scanned pages (or sparse-header image pages): run raster checks on embedded JPEG images
                    if len(spans) < 5:
                        for img in page.get_images(full=True)[:2]:
                            info = doc.extract_image(img[0])
                            if info.get("ext") in ("jpeg", "jpg"):
                                if "ela_embedded_jpeg" not in checks:
                                    checks.append("ela_embedded_jpeg")
                                image = Image.open(io.BytesIO(info["image"]))
                                try:
                                    img_ind, img_heatmap = self._raster_checks(image, is_jpeg=True, page=pno)
                                finally:
                                    image.close()
                                indicators += img_ind
                                if heatmap is None and img_heatmap is not None:
                                    heatmap = img_heatmap
                    pages_analyzed += 1
                except Exception as e:
                    logger.warning(f"Forensic analysis failed on page {pno + 1}: {e}")
                    if (pno + 1) not in failed_pages:
                        failed_pages.append(pno + 1)
                    indicators.append({
                        "method": "Page analysis",
                        "strength": "weak",
                        "page": pno + 1,
                        "description": f"[Page {pno + 1}] Forensic analysis failed on this page: {type(e).__name__}.",
                        "boxes": [],
                    })

            evidence = self._render_evidence(doc, indicators)
            return ForgeryReport(
                indicators,
                evidence,
                heatmap,
                meta,
                checks,
                total_pages=total_pages,
                pages_analyzed=pages_analyzed,
                failed_pages=sorted(failed_pages),
            )
        finally:
            doc.close()

    @staticmethod
    def _pdf_metadata(meta: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        tools = " ".join(str(meta.get(k, "")) for k in ("creator", "producer")).lower()
        for tool in EDITING_TOOLS:
            if tool in tools:
                out.append({
                    "method": "Metadata forensics",
                    "strength": "medium",
                    "description": f"File was produced or edited with '{tool.title()}' (Creator/Producer: "
                                   f"{meta.get('creator', '-')} / {meta.get('producer', '-')}). Official certificates "
                                   "are normally generated by the issuing system, not edited in such tools.",
                    "boxes": [],
                })
                break
        c, m = meta.get("creationDate", ""), meta.get("modDate", "")
        cd, md = re.sub(r"\D", "", c)[:8], re.sub(r"\D", "", m)[:8]
        if len(cd) == 8 and len(md) == 8 and md > cd:
            from datetime import datetime
            try:
                gap = (datetime.strptime(md, "%Y%m%d") - datetime.strptime(cd, "%Y%m%d")).days
                if gap > 30:
                    out.append({
                        "method": "Metadata forensics",
                        "strength": "weak",
                        "description": f"Modified {gap} days after creation (created {cd[:4]}-{cd[4:6]}-{cd[6:]}, "
                                       f"modified {md[:4]}-{md[4:6]}-{md[6:]}).",
                        "boxes": [],
                    })
            except ValueError:
                pass
        return out

    @staticmethod
    def _pdf_revisions(pdf_bytes: bytes, doc) -> list[dict[str, Any]]:
        revisions = len(re.findall(rb"%%EOF", pdf_bytes))
        if revisions <= 1:
            return []
        signed = bool(doc.get_sigflags() > 0) if hasattr(doc, "get_sigflags") else False
        return [{
            "method": "PDF revision history",
            "strength": "weak" if signed else "medium",
            "description": f"The file contains {revisions} saved revisions: content was changed after the document "
                           "was first produced." + (" (Digitally signed PDFs also append revisions.)" if signed else ""),
            "boxes": [],
        }]

    @staticmethod
    def _text_spans(page) -> list[dict[str, Any]]:
        spans = []
        try:
            trace = page.get_texttrace()
        except Exception:
            trace = []
        for s in trace:
            chars = [(chr(c[0]), tuple(c[3])) for c in s.get("chars", []) if c[0] >= 32]
            text = "".join(ch for ch, _ in chars)
            if not text.strip():
                continue
            spans.append({
                "text": text, "chars": chars, "bbox": tuple(s["bbox"]), "font": s.get("font", ""),
                "size": round(s.get("size", 0), 1), "seqno": s.get("seqno", 0), "color": s.get("color"),
            })
        return spans

    @staticmethod
    def _chars_inside(span, rect) -> str:
        """Characters of a span whose centre lies inside rect."""
        out = []
        for ch, (x0, y0, x1, y1) in span["chars"]:
            cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
            if rect[0] <= cx <= rect[2] and rect[1] <= cy <= rect[3]:
                out.append(ch)
        return "".join(out).strip()

    def _cover_ups(self, page, spans, pno, w, h) -> list[dict[str, Any]]:
        out = []
        for d in page.get_drawings():
            fill = d.get("fill")
            if not fill or min(fill) < 0.95 or (d.get("fill_opacity") or 1) < 0.9:
                continue
            r = d["rect"]
            rect = (r.x0, r.y0, r.x1, r.y1)
            if (r.x1 - r.x0) * (r.y1 - r.y0) > 0.25 * w * h:
                continue  # page background
            seq = d.get("seqno", 0)
            hidden_text = " ".join(t for t in (self._chars_inside(s, rect) for s in spans if s["seqno"] < seq) if t)
            if len(hidden_text.replace(" ", "")) < 2:
                continue
            new_text = " ".join(t for t in (self._chars_inside(s, rect) for s in spans if s["seqno"] > seq) if t)
            desc = f"An opaque white box was drawn over existing text '{hidden_text[:120]}'"
            desc += f" and new text '{new_text[:120]}' was written on top of it." if new_text else "."
            out.append({
                "method": "Cover-up detection",
                "strength": "strong",
                "page": pno + 1,
                "description": f"[Page {pno + 1}] {desc}",
                "hidden_text": hidden_text[:120],
                "visible_text": new_text[:120] or None,
                "boxes": [_norm_box(rect, w, h, pno, "Covered text")],
            })
        return out

    def _overlapping_text(self, spans, pno, w, h) -> list[dict[str, Any]]:
        out = []
        for i, a in enumerate(spans):
            for b in spans[i + 1:]:
                under, over = (a, b) if a["seqno"] < b["seqno"] else (b, a)
                if _overlap_ratio(over["bbox"], under["bbox"]) < 0.5:
                    continue
                hidden = self._chars_inside(under, over["bbox"])
                if len(hidden.replace(" ", "")) < 3 or hidden == over["text"].strip():
                    continue  # identical text = fake-bold / shadow rendering, not an edit
                out.append({
                    "method": "Overlapping text layers",
                    "strength": "strong",
                    "page": pno + 1,
                    "description": f"[Page {pno + 1}] Two different texts occupy the same position: '{hidden}' (earlier layer) "
                                   f"is underneath '{over['text'].strip()}' (later layer).",
                    "hidden_text": hidden,
                    "visible_text": over["text"].strip(),
                    "boxes": [_norm_box(over["bbox"], w, h, pno, "Overlapping text")],
                })
        return out

    @staticmethod
    def _build_typography_profile(pages_spans: list[list[dict[str, Any]]]) -> dict[str, Any]:
        """Compute document-wide font distribution and dominant body size across inspected pages."""
        family_chars: Counter[str] = Counter()
        family_lines: dict[str, set[tuple[int, int]]] = defaultdict(set)
        size_chars: Counter[float] = Counter()
        for p_idx, spans in enumerate(pages_spans):
            for s in spans:
                txt = s["text"].strip()
                if not txt:
                    continue
                fam = _family(s["font"])
                n_ch = len(txt)
                family_chars[fam] += n_ch
                size_chars[s["size"]] += n_ch
                family_lines[fam].add((p_idx, int(round(s["bbox"][3] / 4.0))))
        total_chars = max(sum(family_chars.values()), 1)
        body_size = size_chars.most_common(1)[0][0] if size_chars else 10.0
        # Font families recurring meaningfully across the document form its legitimate typography palette
        doc_palette = {
            fam
            for fam, cnt in family_chars.items()
            if (cnt / total_chars) >= 0.08 or len(family_lines[fam]) >= 4
        }
        return {
            "body_size": body_size,
            "family_chars": family_chars,
            "total_chars": total_chars,
            "doc_palette": doc_palette,
        }

    @staticmethod
    def _group_visual_lines(spans: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Group spans sharing a horizontal baseline (within 3.0pt) sorted left-to-right."""
        ordered = sorted(spans, key=lambda s: (s["bbox"][3], s["bbox"][0]))
        lines: list[list[dict[str, Any]]] = []
        for s in ordered:
            if not lines or abs(lines[-1][0]["bbox"][3] - s["bbox"][3]) > 3.0:
                lines.append([s])
            else:
                lines[-1].append(s)
        for line in lines:
            line.sort(key=lambda s: s["bbox"][0])
        return lines

    @staticmethod
    def _classify_region(line: list[dict[str, Any]], h: float, body_size: float) -> str:
        """Classify a visual line into an equivalent document region."""
        full_text = " ".join(s["text"].strip() for s in line).strip()
        lower = full_text.lower()
        y0 = min(s["bbox"][1] for s in line)
        y1 = max(s["bbox"][3] for s in line)
        max_size = max(s["size"] for s in line)

        # Running footers / headers / page numbers
        if y0 > 0.89 * h or y1 < 0.07 * h or re.match(r"^(page\s+\d+|ref\s*:)", lower):
            return "footer"

        # Multi-column table rows: >= 2 wide column gaps (>= 24pt), or 1 very wide column gap (>= 32pt) in non-prose lines
        wide_gaps = sum(1 for a, b in zip(line, line[1:]) if (b["bbox"][0] - a["bbox"][2]) >= 24.0)
        very_wide_gaps = sum(1 for a, b in zip(line, line[1:]) if (b["bbox"][0] - a["bbox"][2]) >= 32.0)
        if wide_gaps >= 2 or (very_wide_gaps >= 1 and not (full_text.endswith(".") and len(full_text.split()) >= 6)):
            return "table_cell"

        # Headings: clearly larger than body size or short uppercase section headers
        if max_size >= body_size * 1.15 or (full_text.isupper() and len(full_text.split()) <= 12):
            return "heading"

        # Signatory / witness / seal blocks near bottom or signature keywords
        if y0 > 0.72 * h and any(
            kw in lower for kw in ("signature", "signatory", "witness", "principal", "lessor", "lessee", "registrar", "seal", "date:")
        ):
            return "signatory"

        # Reference / metadata key-value header lines
        if len(full_text.split()) <= 14 and (":" in full_text or "|" in full_text) and any(
            kw in lower
            for kw in (
                "ref", "reference", "certificate", "agreement", "institution id", "academic year",
                "valid", "issue", "expiry", "noc", "deed", "udin", "registration", "date of",
            )
        ):
            return "reference_header"

        return "body_paragraph"

    def _font_inconsistency(
        self, spans, pno, w, h, doc_profile: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not spans:
            return out
        profile = doc_profile or self._build_typography_profile([spans])
        body_size = profile["body_size"]
        total_chars = profile["total_chars"]
        family_chars = profile["family_chars"]
        doc_palette = profile["doc_palette"]

        for line in self._group_visual_lines(spans):
            region = self._classify_region(line, h, body_size)
            # Headings, footers, and signatory blocks routinely vary typography by design
            if region in ("heading", "footer", "signatory"):
                continue

            for s in line:
                txt = s["text"].strip()
                if not txt or not DIGITS.search(txt):
                    continue
                covered_later = any(
                    n["seqno"] > s["seqno"] and _overlap_ratio(n["bbox"], s["bbox"]) > 0.5 for n in spans
                )
                if covered_later:
                    continue

                # Restrict comparison to local inline peers on the same line (gap < 18pt for tables/columns)
                max_gap = 16.0 if region == "table_cell" else 36.0
                def _is_subscript_or_super(span_obj, line_spans) -> bool:
                    stxt = span_obj["text"].strip()
                    if not stxt or span_obj["size"] > body_size * 0.88:
                        return False
                    attached = any(
                        m is not span_obj
                        and 0.0 <= max(m["bbox"][0], span_obj["bbox"][0]) - min(m["bbox"][2], span_obj["bbox"][2]) <= 8.0
                        and abs(m["bbox"][3] - span_obj["bbox"][3]) > 0.8
                        for m in line_spans
                    )
                    return span_obj["size"] < body_size * 0.72 or (attached and (len(stxt) <= 2 or stxt.lower() in ("st", "nd", "rd", "th")))

                if _is_subscript_or_super(s, line):
                    continue

                peers = [
                    n for n in line
                    if n is not s
                    and n["text"].strip() != txt
                    and not _is_subscript_or_super(n, line)
                    and max(0.0, max(n["bbox"][0], s["bbox"][0]) - min(n["bbox"][2], s["bbox"][2])) < max_gap
                ]
                # For reference headers without inline prose peers on the right of ':', compare against reference value style
                if not peers and region == "table_cell":
                    continue  # isolated numeric table cell matches its column format legitimately
                if not peers:
                    continue

                weights: Counter[tuple[str, float]] = Counter()
                for n in peers:
                    weights[(_family(n["font"]), n["size"])] += max(len(n["text"].strip()), 1)
                (exp_fam, exp_size), _ = weights.most_common(1)[0]

                obs_fam = _family(s["font"])
                obs_size = s["size"]
                obs_share = family_chars[obs_fam] / total_chars
                is_outlier_family = obs_fam != exp_fam and (obs_fam not in doc_palette and obs_share < 0.05)

                # Ignore legitimate multi-font / bold style switches inside reference_header unless an outlier font appears
                if region == "reference_header" and obs_fam != exp_fam and not is_outlier_family:
                    continue

                base_diff = min(abs(n["bbox"][3] - s["bbox"][3]) for n in peers)
                rel_size_diff = abs(obs_size - exp_size) / max(exp_size, 1.0)

                reasons: list[str] = []
                if obs_fam != exp_fam:
                    if is_outlier_family:
                        reasons.append(
                            f"outlier font family '{s['font']}' ({obs_fam}, {obs_share:.1%} of document) differs from '{exp_fam}'"
                        )
                    elif region == "body_paragraph" and (rel_size_diff > 0.03 or base_diff > 0.65):
                        reasons.append(f"font '{s['font']}' differs from surrounding '{exp_fam}'")
                if rel_size_diff > 0.08 or (obs_fam != exp_fam and rel_size_diff > 0.03):
                    reasons.append(f"relative size {obs_size}pt vs expected {exp_size}pt ({rel_size_diff:.1%} difference)")
                if 0.85 < base_diff < 3.5 and (obs_fam != exp_fam or rel_size_diff > 0.03):
                    reasons.append(f"baseline shifted by {base_diff:.1f}pt from inline text")

                if not reasons:
                    continue

                # Risk classification & strength calibration: typography alone never auto-concludes forgery
                if is_outlier_family and len(reasons) >= 2:
                    strength = "medium"
                    risk_cls = "Requires manual review"
                    confidence = round(min(0.65 + 0.1 * len(reasons), 0.88), 2)
                elif is_outlier_family or (obs_fam != exp_fam and len(reasons) >= 2):
                    strength = "medium"
                    risk_cls = "Potential typography anomaly"
                    confidence = 0.62
                else:
                    strength = "weak"
                    risk_cls = "Minor formatting variation"
                    confidence = 0.35

                out.append({
                    "method": "Font consistency",
                    "strength": strength,
                    "page": pno + 1,
                    "region": region,
                    "text": txt[:80],
                    "expected_typography": {
                        "font_family": exp_fam,
                        "size_pt": exp_size,
                        "region": region,
                    },
                    "observed_typography": {
                        "font": s["font"],
                        "font_family": obs_fam,
                        "size_pt": obs_size,
                        "baseline_shift_pt": round(base_diff, 2),
                        "style_frequency_in_doc": round(obs_share, 4),
                    },
                    "reason": "; ".join(reasons),
                    "confidence": confidence,
                    "risk_classification": risk_cls,
                    "description": (
                        f"[Page {pno + 1}, {region.replace('_', ' ')}] Value '{txt[:60]}' shows {risk_cls.lower()}: "
                        + "; ".join(reasons)
                        + "."
                    ),
                    "boxes": [_norm_box(s["bbox"], w, h, pno, f"{risk_cls} ({region})")],
                })
        return out

    def _render_evidence(self, doc, indicators) -> str | None:
        all_boxes: list[tuple[int, dict[str, Any]]] = []
        strength_rank = {"strong": 0, "medium": 1, "weak": 2}
        for ind in indicators:
            rank = strength_rank.get(ind.get("strength", "weak"), 3)
            for b in ind.get("boxes", []):
                all_boxes.append((rank, b))
        if not all_boxes:
            return None
        all_boxes.sort(key=lambda pair: (pair[0], pair[1].get("page", 0)))
        target_page = int(all_boxes[0][1].get("page", 0))
        if not 0 <= target_page < len(doc):
            target_page = 0
        boxes = [b for _, b in all_boxes if int(b.get("page", 0)) == target_page]
        if not boxes:
            return None
        page = doc[target_page]
        pix = page.get_pixmap(dpi=110)
        img = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
        try:
            draw = ImageDraw.Draw(img)
            for b in boxes:
                x0, y0 = b["x"] * img.width, b["y"] * img.height
                x1, y1 = x0 + b["w"] * img.width, y0 + b["h"] * img.height
                draw.rectangle([x0 - 3, y0 - 3, x1 + 3, y1 + 3], outline=(225, 29, 72), width=3)
            return _to_data_uri(img)
        finally:
            img.close()
            pix = None

    # ---------------------------------------------------------------- Images
    def _analyze_image_file(self, file_bytes: bytes) -> ForgeryReport:
        image = Image.open(io.BytesIO(file_bytes))
        is_jpeg = (image.format or "").upper() in ("JPEG", "JPG")
        indicators = self._exif_checks(image)
        raster, heatmap = self._raster_checks(image, is_jpeg=is_jpeg, page=0)
        indicators += raster
        evidence = None
        boxes = [b for i in indicators for b in i.get("boxes", [])]
        if boxes:
            img = image.convert("RGB")
            img.thumbnail((WORK_MAX_SIDE, WORK_MAX_SIDE))
            draw = ImageDraw.Draw(img)
            for b in boxes:
                x0, y0 = b["x"] * img.width, b["y"] * img.height
                draw.rectangle([x0, y0, x0 + b["w"] * img.width, y0 + b["h"] * img.height], outline=(225, 29, 72), width=4)
            evidence = _to_data_uri(img)
        big = image.size[0] * image.size[1] > ELA_MAX_PIXELS
        checks = ["exif", "noise", "copy_move"] + (["ela_skipped_large_image" if big else "ela"] if is_jpeg else [])
        return ForgeryReport(indicators, evidence, heatmap, {"format": image.format, "size": image.size}, checks)

    @staticmethod
    def _exif_checks(image: Image.Image) -> list[dict[str, Any]]:
        try:
            exif = {ExifTags.TAGS.get(k, k): v for k, v in (image.getexif() or {}).items()}
        except Exception:
            return []
        software = str(exif.get("Software", "")).lower()
        for tool in EDITING_TOOLS:
            if tool in software:
                return [{
                    "method": "EXIF metadata",
                    "strength": "medium",
                    "description": f"Image EXIF 'Software' tag shows it was saved by '{exif.get('Software')}'.",
                    "boxes": [],
                }]
        return []

    def _raster_checks(self, image: Image.Image, is_jpeg: bool, page: int) -> tuple[list[dict[str, Any]], str | None]:
        if not HAS_OPENCV:
            return [], None
        rgb = np.array(image.convert("RGB"))
        # Geometry-based checks run on a bounded copy so 12-MP phone photos stay within small-host memory;
        # boxes are normalised, so they map back onto the original
        work = _downscale(rgb, WORK_MAX_SIDE)
        out, heatmap = [], None
        # ELA is a weak signal aimed at scans (~4 MP); skip it on large camera photos to bound memory
        if is_jpeg and rgb.shape[0] * rgb.shape[1] <= ELA_MAX_PIXELS:
            ela, heatmap = self._ela(image, rgb, work, page)
            out += ela
        # Noise statistics need native pixels: decimate (no averaging) only when very large
        noise_img = _downscale(rgb, NOISE_MAX_SIDE, interpolation=cv2.INTER_NEAREST)
        del rgb
        out += self._noise_consistency(noise_img, page)
        del noise_img
        out += self._copy_move(work, page)
        return out, heatmap

    @staticmethod
    def _noise_consistency(rgb: np.ndarray, page: int, block: int = 16) -> list[dict[str, Any]]:
        """Find regions whose sensor/scan noise is far lower than the rest of the page.

        Content pasted from a digital source into a camera photo or scan is unnaturally clean.
        Abstains on heavily compressed or born-digital images where noise is not measurable.
        """
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY).astype(np.float32)
        residual = gray - cv2.GaussianBlur(gray, (0, 0), 1.2)
        hb, wb = gray.shape[0] // block, gray.shape[1] // block
        if hb < 4 or wb < 4:
            return []
        res = residual[: hb * block, : wb * block].reshape(hb, block, wb, block).transpose(0, 2, 1, 3).reshape(hb, wb, -1)
        img = gray[: hb * block, : wb * block].reshape(hb, block, wb, block)
        # Only judge background-like blocks (bright, flat) where noise is measurable
        background = (img.mean(axis=(1, 3)) > 150) & ((img.max(axis=(1, 3)) - img.min(axis=(1, 3))) < 60)
        sigma = (np.percentile(res, 95, axis=2) - np.percentile(res, 5, axis=2)) / 3.29
        if background.sum() < 50:
            return []
        page_sigma = float(np.median(sigma[background]))
        if page_sigma < 0.9:
            return []
        clean = (background & (sigma < page_sigma * 0.3)).astype(np.uint8)
        n, labels, stats, _ = cv2.connectedComponentsWithStats(clean, connectivity=4)
        H, W = gray.shape
        out = []
        for i in range(1, n):
            x, y, bw, bh, area = stats[i]
            # A flat region the size of a whole margin is natural; a small isolated patch is not
            if area < 3 or area > 0.05 * background.sum():
                continue
            out.append({
                "method": "Noise consistency",
                "strength": "medium",
                "page": page + 1,
                "description": f"[Page {page + 1}] A {bw * block}x{bh * block}px region has almost no scan/camera noise "
                               f"(σ≈{float(sigma[labels == i].mean()):.1f} vs {page_sigma:.1f} on the rest of the page), "
                               "typical of digitally pasted content.",
                "boxes": [_norm_box((x * block, y * block, (x + bw) * block, (y + bh) * block), W, H, page, "Noise anomaly")],
            })
        return out[:3]

    @staticmethod
    def _ela(image: Image.Image, rgb: np.ndarray, work: np.ndarray, page: int, block: int = 16):
        """ELA needs the original pixels (the JPEG grid), so it is computed in horizontal strips to
        bound memory; only per-block means are kept."""
        buf = io.BytesIO()
        image.convert("RGB").save(buf, "JPEG", quality=90)
        resaved = np.array(Image.open(io.BytesIO(buf.getvalue())).convert("RGB"))
        H, W = rgb.shape[:2]
        hb, wb = H // block, W // block
        if hb < 4 or wb < 4:
            return [], None
        d = np.zeros((hb, wb), np.float32)
        g = np.zeros((hb, wb), np.float32)
        rows = block * 32
        for y0 in range(0, hb * block, rows):
            y1 = min(y0 + rows, hb * block)
            a = rgb[y0:y1, : wb * block].astype(np.int16)
            b = resaved[y0:y1, : wb * block].astype(np.int16)
            diff = np.abs(a - b).mean(axis=2, dtype=np.float32)
            gray = cv2.cvtColor(rgb[y0:y1, : wb * block], cv2.COLOR_RGB2GRAY).astype(np.float32)
            grad = cv2.magnitude(cv2.Sobel(gray, cv2.CV_32F, 1, 0), cv2.Sobel(gray, cv2.CV_32F, 0, 1))
            nb = (y1 - y0) // block
            d[y0 // block: y0 // block + nb] = diff.reshape(nb, block, wb, block).mean(axis=(1, 3))
            g[y0 // block: y0 // block + nb] = grad.reshape(nb, block, wb, block).mean(axis=(1, 3))
        del resaved
        diff = d  # per-block values from here on
        content = g > 8.0
        if content.sum() < 20:
            return [], None
        ratio = d / (g + 1.0)
        vals = ratio[content]
        med = float(np.median(vals))
        mad = float(np.median(np.abs(vals - med))) * 1.4826 + 1e-6
        z = np.where(content, (ratio - med) / mad, 0)
        suspicious = (z > 8.0).astype(np.uint8)

        # Heatmap for the reviewer regardless of verdict
        zmap = np.clip(z / 10.0, 0, 1)
        zmap = cv2.resize((zmap * 255).astype(np.uint8), (work.shape[1], work.shape[0]), interpolation=cv2.INTER_NEAREST)
        heat = cv2.applyColorMap(zmap, cv2.COLORMAP_JET)[:, :, ::-1]
        blend = (work * 0.6 + heat * 0.4).astype(np.uint8)
        heatmap = _to_data_uri(Image.fromarray(blend))

        n, labels, stats, _ = cv2.connectedComponentsWithStats(suspicious, connectivity=8)
        out: list[dict[str, Any]] = []
        for i in range(1, n):
            x, y, bw, bh, area = stats[i]
            if area < 6:
                continue
            region_z = float(z[labels == i].mean())
            out.append({
                "method": "Error Level Analysis",
                "strength": "weak",
                "page": page + 1,
                "description": f"[Page {page + 1}] A {bw * block}x{bh * block}px region recompresses differently from the rest of the "
                               f"image (≈{region_z:.0f}σ above the page norm), as happens when content is pasted in. "
                               "ELA alone is unreliable on rescanned files.",
                "boxes": [_norm_box((x * block, y * block, (x + bw) * block, (y + bh) * block), W, H, page, "ELA anomaly")],
            })
        # ELA is a weak, supporting signal: report at most the single most anomalous region
        return out[:1], heatmap

    @staticmethod
    def _copy_move(rgb: np.ndarray, page: int) -> list[dict[str, Any]]:
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        H, W = gray.shape
        orb = cv2.ORB_create(nfeatures=15000, fastThreshold=10)
        kps, des = orb.detectAndCompute(gray, None)
        if des is None or len(des) < 50:
            return []
        matches = cv2.BFMatcher(cv2.NORM_HAMMING).knnMatch(des, des, k=8)
        votes: dict[tuple[int, int], list] = defaultdict(list)
        for m in matches:
            for cand in m[1:]:
                if cand.distance > 32:
                    continue
                p1, p2 = np.array(kps[cand.queryIdx].pt), np.array(kps[cand.trainIdx].pt)
                dx, dy = p2 - p1
                if np.hypot(dx, dy) < 50:
                    continue
                if dx < 0 or (dx == 0 and dy < 0):  # count each pair once
                    continue
                votes[(int(round(dx / 6)), int(round(dy / 6)))].append((p1, p2))
        out: list[dict[str, Any]] = []
        tried: set[tuple[int, int]] = set()
        # ORB votes only propose candidate offsets; each is verified by dense correlation of a
        # window of at least 96x96 px around the matched features. A real clone correlates over the
        # whole window; repeated words or ruled lines stop correlating once their surroundings are included.
        for (qx, qy), pairs in sorted(votes.items(), key=lambda kv: -len(kv[1]))[:120]:
            if len(pairs) < 4:
                break
            src = np.array([p[0] for p in pairs])
            dst = np.array([p[1] for p in pairs])
            offset = np.median(dst - src, axis=0)
            key = (int(offset[0] // 4), int(offset[1] // 4))
            if key in tried:
                continue
            tried.add(key)
            sx0, sy0 = src.min(axis=0)
            sx1, sy1 = src.max(axis=0)
            if (sx1 - sx0) > 0.35 * W or (sy1 - sy0) > 0.35 * H:
                continue
            cx, cy = (sx0 + sx1) / 2, (sy0 + sy1) / 2
            half_w = int(min(max((sx1 - sx0) / 2 + 24, 48), 150))
            half_h = int(min(max((sy1 - sy0) / 2 + 24, 48), 150))
            x0, y0, x1, y1 = int(cx - half_w), int(cy - half_h), int(cx + half_w), int(cy + half_h)
            tx, ty = int(round(x0 + offset[0])), int(round(y0 + offset[1]))
            if x0 < 0 or y0 < 0 or x1 > W or y1 > H or tx < 0 or ty < 0 or tx + (x1 - x0) > W or ty + (y1 - y0) > H:
                continue
            if abs(tx - x0) < (x1 - x0) and abs(ty - y0) < (y1 - y0):
                continue  # overlapping windows (texture self-similarity), not a moved region
            a = gray[y0:y1, x0:x1].astype(np.float32)
            b = gray[ty:ty + (y1 - y0), tx:tx + (x1 - x0)].astype(np.float32)
            if a.std() < 20 or b.std() < 20:
                continue
            ncc = float(((a - a.mean()) * (b - b.mean())).mean() / (a.std() * b.std() + 1e-6))
            if ncc < 0.9:
                continue  # features coincide but the surrounding pixels differ: not a clone
            # Natural look-alikes (two similar edges) carry independent noise; a copied region carries
            # the same noise. Correlate the high-pass residual to tell them apart.
            ra, rb = a - cv2.GaussianBlur(a, (0, 0), 1.5), b - cv2.GaussianBlur(b, (0, 0), 1.5)
            residual_ncc = float(((ra - ra.mean()) * (rb - rb.mean())).mean() / (ra.std() * rb.std() + 1e-6))
            if residual_ncc < 0.6:
                continue
            sw, sh = x1 - x0, y1 - y0
            sx0, sy0, sx1, sy1 = x0, y0, x1, y1
            dx0, dy0, dx1, dy1 = tx, ty, tx + sw, ty + sh
            out.append({
                "method": "Copy-move detection",
                "strength": "strong" if ncc > 0.96 else "medium",
                "page": page + 1,
                "description": f"[Page {page + 1}] A {int(sw)}x{int(sh)}px region is repeated elsewhere with the same offset "
                               f"({int(offset[0])}px, {int(offset[1])}px), pixel correlation {ncc:.2f} over "
                               f"{len(pairs)} matching features: a stamp or signature appears to have been duplicated.",
                "boxes": [
                    _norm_box((sx0, sy0, sx1, sy1), W, H, page, "Source region"),
                    _norm_box((dx0, dy0, dx1, dy1), W, H, page, "Duplicated region"),
                ],
            })
        return out


WORK_MAX_SIDE = 1600
NOISE_MAX_SIDE = 2400
ELA_MAX_PIXELS = 8_000_000


def _downscale(rgb: np.ndarray, max_side: int, interpolation: int | None = None) -> np.ndarray:
    h, w = rgb.shape[:2]
    if max(h, w) <= max_side:
        return rgb
    r = max_side / max(h, w)
    return cv2.resize(rgb, (int(w * r), int(h * r)), interpolation=cv2.INTER_AREA if interpolation is None else interpolation)


def _to_data_uri(img: Image.Image, max_width: int = 1000) -> str:
    if img.width > max_width:
        img = img.resize((max_width, int(img.height * max_width / img.width)))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


forgery_detector = ForgeryDetector()
