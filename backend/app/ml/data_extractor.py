"""Structured field extraction from OCR text using domain-specific patterns.

Every extracted date also gets an ISO twin (e.g. valid_until -> valid_until_iso) so rules
can compare dates regardless of the printed format.
"""

import re
from typing import Any

from app.ml.dates import DATE_PATTERN, to_iso
from app.models.document import DocumentType

NAME_LINE = r"([A-Z][A-Za-z.&,'\- ]{3,120}?)"


def _search(pattern: str, text: str, flags=re.IGNORECASE) -> str | None:
    m = re.search(pattern, text, flags)
    return m.group(1).strip(" .,:;") if m else None


def _num(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value.replace(",", ""))
    except ValueError:
        return None


class DataExtractor:
    """Extracts domain-specific structured metadata from OCR text."""

    def extract_fields(
        self,
        text: str,
        doc_type: DocumentType,
        words: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        extracted: dict[str, Any] = {}
        handler = {
            DocumentType.FIRE_SAFETY: self._extract_fire_safety,
            DocumentType.AUDIT_REPORT: self._extract_audit_report,
            DocumentType.LAND_DOCUMENT: self._extract_land_document,
            DocumentType.FACULTY_LIST: self._extract_faculty_list,
            DocumentType.AFFIDAVIT: self._extract_affidavit,
            DocumentType.BUILDING_PLAN: self._extract_building_plan,
            DocumentType.NOC: self._extract_noc,
            DocumentType.ASSET_REGISTER: self._extract_asset_register,
        }.get(doc_type)
        if handler:
            raw = handler(text, words=words) if doc_type in (DocumentType.BUILDING_PLAN, DocumentType.ASSET_REGISTER) else handler(text)
            extracted.update({k: v for k, v in raw.items() if v not in (None, "", [])})
        extracted.update(self._extract_common(text))

        for key in [k for k in extracted if k.endswith(("_date", "valid_until")) and isinstance(extracted[k], str)]:
            iso = to_iso(extracted[key])
            if iso:
                extracted[f"{key}_iso"] = iso
        return extracted

    def _extract_common(self, text: str) -> dict[str, Any]:
        common: dict[str, Any] = {}
        dates = re.findall(DATE_PATTERN, text, re.IGNORECASE)
        if dates:
            seen_dates = list(dict.fromkeys(re.sub(r"\s+", " ", d).strip() for d in dates))
            common["detected_dates"] = seen_dates[:25]
        pincodes = re.findall(r"\b([1-9][0-9]{5})\b", text)
        if pincodes:
            common["pincodes"] = sorted(set(pincodes))
        return common

    def extract_pages(
        self,
        pages: list[dict[str, Any]],
        doc_type: DocumentType,
        words: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run field extraction per page and map each field to its source 1-indexed page numbers."""
        per_page: dict[int, dict[str, Any]] = {}
        field_pages: dict[str, list[int]] = {}
        skip_page_map = {"detected_dates", "pincodes"}
        words_by_page: dict[int, list[dict[str, Any]]] = {}
        for wd in words or []:
            words_by_page.setdefault(int(wd.get("page", 0)) + 1, []).append(wd)

        for page in pages:
            pno = int(page.get("page_number") or 1)
            ptext = page.get("extracted_text") or ""
            pwords = words_by_page.get(pno)
            pfields = self.extract_fields(ptext, doc_type, words=pwords) if ptext.strip() else {}
            per_page[pno] = pfields
            for k, v in pfields.items():
                if k.endswith("_iso") or k in skip_page_map:
                    continue
                if v not in (None, "", [], 0):
                    field_pages.setdefault(k, []).append(pno)
        return {"per_page": per_page, "field_pages": field_pages}

    def _holder(self, text: str) -> str | None:
        return _search(
            r"(?:certified that|issued to|in favour of|institution name|name of (?:the )?institution)"
            r"[:\s]+(?:the\s+)?(?:educational building\s+(?:of\s+)?)?" + NAME_LINE + r"(?:\s*,|\s+located|\s+situated|\n|$)",
            text,
        )

    def _extract_fire_safety(self, text: str) -> dict[str, Any]:
        return {
            "certificate_number": _search(
                r"(?:Document\s+Reference|(?:Certificate|NOC|Ref|Licence)\s*(?:No|Number|#))\.?[:\s]*([A-Za-z0-9/\-_]{4,})",
                text,
            ),
            "valid_until": _search(r"(?:Valid\s*(?:Up\s*to|Upto|Until|till|thru|through)|Expiry\s*Date|Date\s*of\s*Expiry)[:\s.]*" + DATE_PATTERN, text),
            "issue_date": _search(r"(?:Date\s*of\s*Issue|Issued\s*on|Issue\s*Date)[:\s.]*" + DATE_PATTERN, text),
            "holder": self._holder(text) or _search(r"Name\s+of\s+Institution\s*\n+\s*" + NAME_LINE + r"(?:\n|$)", text),
            "issuing_authority": _search(r"(?:Issued\s*by|Office\s*of\s*the)[:\s.]*([^\n\r]+)", text),
        }

    def _extract_audit_report(self, text: str) -> dict[str, Any]:
        income = _search(r"(?:Total\s*(?:Income|Receipts|Revenue)|Gross\s*Income)[:\s₹Rs.]*([\d,]+(?:\.\d{2})?)", text)
        expense = _search(r"(?:Total\s*(?:Expenditure|Expenses)|Gross\s*Expenses)[:\s₹Rs.]*([\d,]+(?:\.\d{2})?)", text)
        return {
            "financial_year": _search(r"(?:Financial\s*Year|F\.?Y\.?)[:\s.]*(\d{4}\s*[-–]\s*\d{2,4})", text),
            # ICAI UDIN: 2-digit year + 6-digit membership no + 10 alphanumerics
            "udin": _search(r"UDIN[:\s]*([0-9]{8}[A-Z0-9]{10})\b", text) or _search(r"\b([0-9]{8}[A-Z]{2}[A-Z0-9]{8})\b", text, 0),
            "ca_membership_no": _search(r"(?:Membership\s*(?:No|Number)|M\.?\s?No)\.?[:\s]*(\d{5,8})", text),
            "client_name": _search(r"(?:To the (?:Governing Body|Members|Trustees) of)\s+" + NAME_LINE + r"(?:\n|$|,)", text),
            "total_income": income.replace(",", "") if income else None,
            "total_expenditure": expense.replace(",", "") if expense else None,
        }

    def _extract_land_document(self, text: str) -> dict[str, Any]:
        data: dict[str, Any] = {
            "deed_number": _search(
                r"(?:Agreement\s*(?:Reference|Ref|No|Number)|(?:Document|Deed|Registration)\s*(?:No|Number|Ref))\.?[:\s]+([A-Za-z0-9/\-_]{4,})",
                text,
            ),
            "survey_numbers": (
                _search(r"(?:Survey\s*No|Khasra\s*No)\.?[:\s]*([0-9][0-9A-Za-z,/\- ]*)", text)
                or _search(r"Survey\s+Parcel\s+References?\s+([A-Z0-9\-]+(?:\s+and\s+[A-Z0-9\-]+)*)", text)
            ),
            "owner": (
                _search(r"(?:in favour of|Registered\s+owner|Purchaser)[:\s]+" + NAME_LINE + r"(?:\.|\n|$|,)", text)
                or _search(r"LESSEE\s*\([^)]+\)\s*\n+" + NAME_LINE + r"\s*\(", text)
            ),
            "valid_until": _search(
                r"(?:expir(?:ing|es)\s*(?:on)?|valid\s*(?:up\s*to|upto|until|till)|lease\s*end)[:\s.]*" + DATE_PATTERN,
                text,
            ),
        }
        m = re.search(r"(\d+(?:\.\d+)?)\s*(Acres?|Hectares?|Sq\.?\s*(?:Meters|Metres|m))\b", text, re.IGNORECASE)
        if m:
            value, unit = float(m.group(1)), m.group(2).lower()
            acres = value if unit.startswith("acre") else value * 2.47105 if unit.startswith("hect") else value / 4046.86
            data["land_area"] = m.group(0)
            data["land_area_acres"] = round(acres, 2)
        return data

    def _extract_faculty_list(self, text: str) -> dict[str, Any]:
        def stated(label: str) -> int | None:
            v = _search(rf"(?<!Associate )(?<!Assistant ){label}s?\s*[:\-]\s*(\d+)", text)
            return int(v) if v else None

        prof = stated("Professor")
        assoc = stated("Associate Professor")
        asst = stated("Assistant Professor")
        if prof is None and assoc is None and asst is None:
            # Fall back to counting rows that carry a designation
            assoc = len(re.findall(r"\bAssociate\s+Professor\b", text, re.IGNORECASE))
            asst = len(re.findall(r"\bAssistant\s+Professor\b", text, re.IGNORECASE))
            prof = max(len(re.findall(r"\bProfessor\b", text, re.IGNORECASE)) - assoc - asst, 0)
        prof, assoc, asst = prof or 0, assoc or 0, asst or 0
        return {
            "professors_count": prof,
            "associate_professors_count": assoc,
            "assistant_professors_count": asst,
            "total_faculty": prof + assoc + asst,
            "phd_qualified_count": len(re.findall(r"\bPh\.?\s?D\b", text, re.IGNORECASE)),
            "institution_name": _search(r"^\s*" + NAME_LINE + r"\s+[—-]\s+(?:APPROVED\s+)?FACULTY", text, re.IGNORECASE | re.MULTILINE),
            "faculty_members": self._faculty_rows(text),
        }

    @staticmethod
    def _faculty_rows(text: str) -> list[dict[str, Any]]:
        """One record per faculty row that carries a PAN (identity key for the collusion graph)."""
        rows = []
        for line in text.splitlines():
            pan = re.search(r"\b([A-Z]{5}[0-9]{4}[A-Z])\b", line)
            if not pan:
                continue
            designation = re.search(r"\b(Associate Professor|Assistant Professor|Professor)\b", line)
            name = line[: designation.start()].strip(" |,-") if designation else line[: pan.start()].strip(" |,-")
            fid = re.search(r"\b(FAC-\d{4,}|\d-\d{9,10})\b", line)
            bio = re.search(r"\b(BIO-[A-Z0-9]{6,})\b", line)
            rows.append({"name": name[:80], "designation": designation.group(1) if designation else None,
                         "pan": pan.group(1), "faculty_id": fid.group(1) if fid else None,
                         "biometric_ref": bio.group(1) if bio else None})
        return rows

    @staticmethod
    def _join_cell_tokens(cell_words: list[dict[str, Any]], collapse_code_hyphens: bool = False) -> str:
        """Join multi-line words inside one table cell cleanly without scrambling columns."""
        if not cell_words:
            return ""
        ordered = sorted(cell_words, key=lambda w: (round(w["bbox"][1], 1), w["bbox"][0]))
        lines: list[list[dict[str, Any]]] = []
        for w in ordered:
            y = w["bbox"][1]
            if not lines or abs(lines[-1][0]["bbox"][1] - y) > 4.5:
                lines.append([w])
            else:
                lines[-1].append(w)
        rendered: list[str] = []
        for ln in lines:
            ln.sort(key=lambda w: w["bbox"][0])
            rendered.append(" ".join(w["text"].strip() for w in ln if w["text"].strip()))
        out = ""
        for part in rendered:
            if not out:
                out = part
            elif collapse_code_hyphens and out.endswith("-") and re.fullmatch(r"[A-Za-z0-9\-]+", part):
                out += part
            elif out.endswith("-") and " " not in out.rsplit("-", 1)[-1] and re.fullmatch(r"\d+(?:-\d+)*", part):
                out += part
            else:
                out += " " + part
        return re.sub(r"\s+", " ", out).strip()

    @staticmethod
    def _valid_equipment_name(name: str) -> bool:
        cleaned = (name or "").strip(" |,-:")
        if len(cleaned) < 2:
            return False
        low = cleaned.lower()
        if low in {"equipment", "equipment name", "asset", "name", "item", "description", "total", "subtotal", "n/a", "none"}:
            return False
        return bool(re.search(r"[A-Za-z]{2,}", cleaned))

    @staticmethod
    def _parse_positive_int(raw: str | None) -> int | None:
        if raw is None:
            return None
        s = re.sub(r"[,\s]", "", str(raw))
        if not re.fullmatch(r"-?\d+", s):
            return None
        return int(s)

    @classmethod
    def _extract_asset_table_from_words(cls, words: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Extract column-aligned laboratory equipment rows across multi-page PDF word coordinates."""
        if not words:
            return []
        by_page: dict[int, list[dict[str, Any]]] = {}
        for w in words:
            if w.get("bbox") and w.get("text"):
                by_page.setdefault(int(w.get("page", 0)), []).append(w)

        row_id_re = re.compile(r"^(?:EQP|LAB-?EQ|EQUIP|AST|EQ)-?\d{2,5}$", re.IGNORECASE)
        items: list[dict[str, Any]] = []
        active_bounds: list[tuple[str, float, float]] | None = None

        for page_idx in sorted(by_page.keys()):
            pwords = sorted(by_page[page_idx], key=lambda w: (w["bbox"][1], w["bbox"][0]))
            # Detect header lines containing Equipment + Qty/Status/Laboratory on this page
            header_y_bands: list[tuple[float, float]] = []
            lines: list[list[dict[str, Any]]] = []
            for w in pwords:
                if not lines or abs(lines[-1][0]["bbox"][1] - w["bbox"][1]) > 4.5:
                    lines.append([w])
                else:
                    lines[-1].append(w)

            skip_until_y = -1.0
            for i in range(len(lines)):
                if lines[i][0]["bbox"][1] <= skip_until_y:
                    continue
                band_words = [w for ln in lines[i:i + 5] for w in ln if abs(ln[0]["bbox"][1] - lines[i][0]["bbox"][1]) <= 26.0]
                band_text = " ".join(w["text"] for w in band_words).lower()
                if (
                    not band_text.startswith(("total ", "subtotal", "summary"))
                    and "equipment" in band_text
                    and ("qty" in band_text or "quantity" in band_text)
                    and "status" in band_text
                    and ("laboratory" in band_text or "serial" in band_text or "asset" in band_text)
                ):
                    # Identify column starts from header tokens (sorted left-to-right to distinguish Equipment ID vs Equipment Name)
                    col_anchors: dict[str, float] = {}
                    for hw in sorted(band_words, key=lambda item: float(item["bbox"][0])):
                        t = hw["text"].strip().lower()
                        x0 = float(hw["bbox"][0])
                        if t in ("equipment", "item") and "equipment_id" not in col_anchors:
                            col_anchors["equipment_id"] = x0
                        elif t in ("asset", "serial", "s/n") and "asset_id" not in col_anchors:
                            col_anchors["asset_id"] = x0
                        elif t in ("equipment", "instrument") and x0 > col_anchors.get("equipment_id", -1) + 20 and "equipment_name" not in col_anchors:
                            col_anchors["equipment_name"] = x0
                        elif t in ("description", "specification", "spec") and "specification" not in col_anchors:
                            col_anchors["specification"] = x0
                        elif t in ("laboratory", "lab", "dept") and "laboratory" not in col_anchors:
                            col_anchors["laboratory"] = x0
                        elif t == "location" and "location" not in col_anchors:
                            col_anchors["location"] = x0
                        elif t in ("qty", "quantity", "units") and "quantity" not in col_anchors:
                            col_anchors["quantity"] = x0
                        elif t in ("install", "date") and "install_date" not in col_anchors:
                            col_anchors["install_date"] = x0
                        elif t == "status" and "status" not in col_anchors:
                            col_anchors["status"] = x0
                    if "equipment_id" in col_anchors and "quantity" in col_anchors and "equipment_name" in col_anchors and "status" in col_anchors:
                        ordered_cols = sorted(col_anchors.items(), key=lambda kv: kv[1])
                        bounds: list[tuple[str, float, float]] = []
                        for idx, (cname, cx) in enumerate(ordered_cols):
                            left = 0.0 if idx == 0 else (ordered_cols[idx - 1][1] + cx) / 2.0
                            right = 10_000.0 if idx == len(ordered_cols) - 1 else (cx + ordered_cols[idx + 1][1]) / 2.0
                            # Prefer tight boundary before next column header x0 when columns are close
                            if idx > 0:
                                left = cx - min(10.0, (cx - ordered_cols[idx - 1][1]) * 0.35)
                            if idx < len(ordered_cols) - 1:
                                right = ordered_cols[idx + 1][1] - min(10.0, (ordered_cols[idx + 1][1] - cx) * 0.35)
                            bounds.append((cname, left, right))
                        active_bounds = bounds
                        band_top = min(w["bbox"][1] for w in band_words) - 2.0
                        band_bot = max(w["bbox"][3] for w in band_words) + 2.0
                        header_y_bands.append((band_top, band_bot))
                        skip_until_y = band_bot

            if not active_bounds:
                continue

            id_col_right = active_bounds[0][2]
            anchors = [
                w for w in pwords
                if w["bbox"][0] <= id_col_right and row_id_re.fullmatch(w["text"].strip())
            ]
            if not anchors:
                continue

            # Find summary / section / page footer cutoffs on this page
            stop_ys: list[float] = []
            for ln in lines:
                ln_txt = " ".join(w["text"] for w in ln).strip()
                low_ln = ln_txt.lower()
                if (
                    low_ln.startswith(("total ", "subtotal", "3. ", "4. ", "attestation", "summary"))
                    or ("application id:" in low_ln and "page " in low_ln)
                ):
                    stop_ys.append(min(w["bbox"][1] for w in ln))

            for idx, anchor in enumerate(anchors):
                y_start = float(anchor["bbox"][1]) - 3.0
                y_limit = float(anchors[idx + 1]["bbox"][1]) - 3.0 if idx + 1 < len(anchors) else 10_000.0
                for hy0, hy1 in header_y_bands:
                    if hy0 > y_start + 3.0:
                        y_limit = min(y_limit, hy0)
                for sy in stop_ys:
                    if sy > y_start + 3.0:
                        y_limit = min(y_limit, sy)

                row_words = [
                    w for w in pwords
                    if y_start <= w["bbox"][1] < y_limit
                    and not any(hy0 <= w["bbox"][1] <= hy1 for hy0, hy1 in header_y_bands)
                ]
                cols: dict[str, list[dict[str, Any]]] = {cname: [] for cname, _, _ in active_bounds}
                for w in row_words:
                    wx = float(w["bbox"][0])
                    for cname, left, right in active_bounds:
                        if left <= wx < right:
                            cols[cname].append(w)
                            break

                eqp_id = cls._join_cell_tokens(cols.get("equipment_id", []), collapse_code_hyphens=True).upper()
                asset_id = cls._join_cell_tokens(cols.get("asset_id", []), collapse_code_hyphens=True).upper()
                name = cls._join_cell_tokens(cols.get("equipment_name", []))
                spec = cls._join_cell_tokens(cols.get("specification", []))
                lab = cls._join_cell_tokens(cols.get("laboratory", []))
                loc = cls._join_cell_tokens(cols.get("location", []))
                qty_raw = cls._join_cell_tokens(cols.get("quantity", []))
                status = cls._join_cell_tokens(cols.get("status", []))

                if not cls._valid_equipment_name(name):
                    continue
                qty = cls._parse_positive_int(qty_raw)
                if qty is None or qty <= 0:
                    continue

                items.append({
                    "equipment_id": eqp_id,
                    "asset_id": asset_id or eqp_id,
                    "serial": asset_id or eqp_id,
                    "equipment_name": name[:120],
                    "description": name[:120],
                    "specification": spec[:160] or None,
                    "laboratory": lab[:100] or None,
                    "location": loc[:80] or None,
                    "quantity": qty,
                    "status": status[:40] or "Operational",
                    "page_number": page_idx + 1,
                })
        return items

    @classmethod
    def _extract_asset_register(cls, text: str, words: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        # 1. Column-aware PDF table extraction when word geometry is available
        items = cls._extract_asset_table_from_words(words) if words else []
        seen_ids = {i.get("equipment_id") for i in items if i.get("equipment_id")}

        # 2. Inline serial format ("Equipment | Lab S/N: APX-OSC-1001")
        for line in text.splitlines():
            sn = re.search(r"(?:S/?N|Serial\s*No\.?)\s*[:#]\s*((?=[A-Z0-9\-]*\d)[A-Z0-9][A-Z0-9\-]{4,})", line, re.IGNORECASE)
            if sn:
                serial = sn.group(1).upper()
                desc = line[: sn.start()].strip(" |,-:")[:120]
                if not cls._valid_equipment_name(desc):
                    desc = f"Equipment ({serial})"
                items.append({
                    "description": desc,
                    "equipment_name": desc,
                    "serial": serial,
                    "quantity": 1,
                    "status": "Operational",
                })

        # 3. Tabular plain-text extraction fallback (when words absent or rows formatted in text/pipes)
        if not items:
            row_anchor_re = re.compile(r"^\s*((?:EQP|LAB-?EQ|EQUIP|EQ)-?\d{2,5})\b(.*)$", re.IGNORECASE)
            status_qty_re = re.compile(
                r"\b(\d{1,5})\s+(?:20\d{2}-\d{2}-\d{2}\s+|20\d{2}-\s+|\d{2}[/-]\d{2}[/-]\d{4}\s+)?(Operational|Working|Active|Available|Serviceable|Installed|Functional)\b",
                re.IGNORECASE,
            )
            blocks: list[list[str]] = []
            current: list[str] = []
            for raw_line in text.splitlines():
                ln = raw_line.strip()
                if not ln:
                    continue
                low = ln.lower()
                if low.startswith(("equipment id", "asset id", "total ", "subtotal", "3. ", "page ")):
                    if current:
                        blocks.append(current)
                        current = []
                    continue
                if row_anchor_re.match(ln):
                    if current:
                        blocks.append(current)
                    current = [ln]
                elif current:
                    if "--- page break ---" in low or ("application id:" in low and "page " in low):
                        blocks.append(current)
                        current = []
                    else:
                        current.append(ln)
            if current:
                blocks.append(current)

            for blk in blocks:
                head_m = row_anchor_re.match(blk[0])
                if not head_m:
                    continue
                eqp_id = head_m.group(1).upper()
                if eqp_id in seen_ids:
                    continue
                joined = " ".join(blk)
                # Pipe/tab delimited rows e.g. "LAB-EQ-001 | Digital Storage Oscilloscope | Electronics Lab | 2 | Operational"
                if "|" in blk[0]:
                    parts = [p.strip() for p in blk[0].split("|") if p.strip()]
                    if len(parts) >= 3:
                        name = parts[1]
                        lab = parts[2] if len(parts) >= 4 else None
                        qty_val = next((cls._parse_positive_int(p) for p in parts[2:] if re.fullmatch(r"-?\d+", p)), 1)
                        status_val = parts[-1] if not re.fullmatch(r"-?\d+", parts[-1]) else "Operational"
                        if cls._valid_equipment_name(name) and qty_val is not None and qty_val > 0:
                            seen_ids.add(eqp_id)
                            items.append({
                                "equipment_id": eqp_id,
                                "serial": eqp_id,
                                "equipment_name": name[:120],
                                "description": name[:120],
                                "laboratory": lab[:100] if lab else None,
                                "quantity": qty_val,
                                "status": status_val[:40],
                            })
                        continue

                # Space-delimited / wrapped row fallback
                qm = status_qty_re.search(blk[0]) or status_qty_re.search(joined)
                if not qm:
                    # Also reject explicit zero/negative quantities cleanly
                    continue
                qty_val = cls._parse_positive_int(qm.group(1))
                if qty_val is None or qty_val <= 0:
                    continue
                status_val = qm.group(2).title()
                body_part = re.sub(r"\s+", " ", head_m.group(2)[: qm.start() - len(eqp_id)] if head_m.group(2) else "").strip()
                # Reconstruct hyphenated asset code like SYN-AST-2024-001 if present across lines
                code_tokens = re.findall(r"\b[A-Z]{2,5}-(?:[A-Z]{2,5}-)?\d{2,4}(?:-\d{2,4})?", joined)
                asset_id = code_tokens[0] if code_tokens else eqp_id
                desc = re.sub(r"\b(?:SYN|AST|20\d{2})-\s*", "", body_part).strip(" ,-") or f"Equipment {eqp_id}"
                if not cls._valid_equipment_name(desc):
                    continue
                seen_ids.add(eqp_id)
                items.append({
                    "equipment_id": eqp_id,
                    "asset_id": asset_id,
                    "serial": asset_id,
                    "equipment_name": desc[:120],
                    "description": desc[:120],
                    "quantity": qty_val,
                    "status": status_val,
                })

        total_qty = sum(int(i.get("quantity") or 1) for i in items) if items else 0
        return {
            "equipment": items,
            "equipment_count": len(items),
            "total_equipment_entries": len(items),
            "total_equipment_quantity": total_qty,
        }

    def _extract_affidavit(self, text: str) -> dict[str, Any]:
        estamp = _search(
            r"\b(?:E-?Stamp\s*Certificate\s*(?:No|Number|#)|Stamp\s*Certificate\s*(?:No|Number|#)|E-?Stamp\s*Reference\s*(?:No|Number|#)|Certificate\s*(?:No|Number|#)|Stamp\s*(?:No|Number|#)|GRN)\.?[:\s]*([A-Za-z0-9/\-_]{6,})",
            text,
        )
        # Reject generic English words (e.g. "Reference", "Attachment") or non-identifier tokens without digits
        if estamp and (estamp.lower() in ("reference", "attachment", "number", "area") or not re.search(r"\d", estamp)):
            estamp = None

        aff_candidates = [
            re.sub(r"\s+", "", m.group(1)).strip(" .,:;")
            for m in re.finditer(
                r"\bAffiliation\s*(?:Reference|Ref\.?\s*(?:No|Number|#)?|No\.?|Number)[:\s]+([A-Za-z0-9][A-Za-z0-9/\-_]*(?:-\s*\n\s*[A-Za-z0-9/\-_]+)*)",
                text,
                re.IGNORECASE,
            )
        ]
        aff_complete = [c for c in aff_candidates if len(c) >= 5 and not c.endswith("-")]
        affiliation_ref = max(aff_complete, key=len) if aff_complete else (aff_candidates[0] if aff_candidates and len(aff_candidates[0]) >= 5 else None)

        und_candidates = [
            re.sub(r"\s+", "", m.group(1)).strip(" .,:;")
            for m in re.finditer(
                r"\bUndertaking\s*(?:Reference|Ref\.?\s*(?:No|Number|#)?|No\.?|Number)[:\s]+([A-Za-z0-9][A-Za-z0-9/\-_]*(?:-\s*\n\s*[A-Za-z0-9/\-_]+)*)",
                text,
                re.IGNORECASE,
            )
        ]
        und_complete = [c for c in und_candidates if len(c) >= 5 and not c.endswith("-")]
        undertaking_ref = max(und_complete, key=len) if und_complete else (und_candidates[0] if und_candidates and len(und_candidates[0]) >= 5 else None)

        return {
            "stamp_certificate_no": estamp,
            "affiliation_reference": affiliation_ref,
            "undertaking_reference": undertaking_ref,
            "notary_name": _search(r"\b(?:Notary\s*Public|Advocate\s*&\s*Notary|Oath\s*Commissioner)[:\s.]*([^\n\r,]+)", text),
            "deponent_institution": (
                _search(r"(?:on behalf of|Secretary of|Principal of)\s+" + NAME_LINE + r"(?:,|\n|\(|$)", text)
                or _search(r"\bWe,\s+" + NAME_LINE + r",\s+represented\s+by", text)
            ),
            "verified_date": _search(r"(?:Verified at [A-Za-z ]+ on|Dated|Date)[:\s]*" + DATE_PATTERN, text),
        }

    def _extract_building_plan(self, text: str, words: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        unit_re = r"(?:sq\.?\s*m|m²|m2|sqm|square\s*met(?:re|er)s?)"
        area = _search(
            rf"(?:Total\s*(?:Approved\s*)?Built[- ]?up\s*Area|Built[- ]?up\s*Area|Total\s*Area)[:\s.\n]*([\d,]+(?:\.\d+)?)\s*{unit_re}",
            text,
        )
        rooms: list[dict[str, Any]] = []
        dims: list[dict[str, Any]] = []
        seen_rooms: set[str] = set()

        def _add_room(room_name: str, area_val: float, length_m: float | None = None, width_m: float | None = None, stated_sqm: float | None = None) -> None:
            key = room_name.strip().upper()
            if not key or key in seen_rooms or area_val <= 0:
                return
            seen_rooms.add(key)
            entry: dict[str, Any] = {"room": room_name.strip(), "area_sqm": round(float(area_val), 2)}
            if length_m is not None and width_m is not None:
                entry["length_m"] = round(float(length_m), 2)
                entry["width_m"] = round(float(width_m), 2)
                dims.append({
                    "room": room_name.strip(),
                    "stated_sqm": round(float(stated_sqm if stated_sqm is not None else area_val), 2),
                    "length_m": round(float(length_m), 2),
                    "width_m": round(float(width_m), 2),
                })
            rooms.append(entry)

        # 1. Inline area + explicit dimensions: "Classroom 101: 68 sqm (8.5m x 8m)"
        room_name_inline = r"(Classroom\s*(?:#|No\.?\s*)?[A-Za-z0-9\-]*\d[\w\-]*)"
        for room, area_s, l_s, w_s in re.findall(
                rf"{room_name_inline}[:\s]+(\d+(?:\.\d+)?)\s*{unit_re}\s*\(\s*(\d+(?:\.\d+)?)\s*m?\s*[x×]\s*(\d+(?:\.\d+)?)\s*m?\s*\)",
                text, re.IGNORECASE):
            _add_room(room, float(area_s), float(l_s), float(w_s), float(area_s))

        # 2. Inline area without dimensions: "Classroom 101: 68 m²"
        for m in re.finditer(rf"{room_name_inline}[:\s]+(\d+(?:\.\d+)?)\s*{unit_re}", text, re.IGNORECASE):
            prefix = text[max(0, m.start() - 25): m.start()].lower()
            if any(tok in prefix for tok in ("minimum", "maximum", "exceed", "at least", "required")):
                continue
            _add_room(m.group(1), float(m.group(2)))

        # 3. Inline dimension-only classroom entries: "Classroom C101: 9.0 m x 7.5 m" or "Room R101: 9.0 x 7.5 m"
        for room, l_s, w_s in re.findall(
                r"((?:Classroom|Class\s*Room|Lecture\s*Hall|Room)\s+[A-Za-z]?\d[\w\-]*)\s*[:\-|]\s*(\d+(?:\.\d+)?)\s*m?\s*[x×]\s*(\d+(?:\.\d+)?)\s*m?\b",
                text, re.IGNORECASE):
            l_v, w_v = float(l_s), float(w_s)
            if 2.0 <= l_v <= 60.0 and 2.0 <= w_v <= 60.0:
                _add_room(room, round(l_v * w_v, 2), l_v, w_v)

        # 4. Tabular classroom schedule rows (e.g. "C101 BLDG-A 10.0 8.0 80.0 Compliant" or "| C101 | 9.0 | 7.5 |")
        table_row_re = re.compile(
            r"^\s*((?:C|CR|CL|LH|LR)-?\d{2,4}|Classroom\s*[A-Za-z]?\d[\w\-]*|Room\s+[A-Za-z]?\d[\w\-]*)\b(.*)$",
            re.IGNORECASE,
        )
        has_dim_table_hdr = bool(re.search(r"(?:Length|L\s*\(\s*m\s*\)).*(?:Width|W\s*\(\s*m\s*\))", text, re.IGNORECASE))
        for raw_line in text.splitlines():
            ln = raw_line.strip()
            if not ln:
                continue
            low = ln.lower()
            if low.startswith(("classroom id", "building id", "total ", "all instructional", "minimum", "maximum")):
                continue
            m_row = table_row_re.match(ln)
            if not m_row:
                continue
            room_id = re.sub(r"\s+", " ", m_row.group(1)).strip()
            if room_id.upper().startswith(("BLDG", "TOTAL")):
                continue
            rest = m_row.group(2)

            # Explicit L x W on tabular row
            dm = re.search(r"(\d+(?:\.\d+)?)\s*m?\s*[x×]\s*(\d+(?:\.\d+)?)\s*m?\b", rest, re.IGNORECASE)
            if dm:
                l_v, w_v = float(dm.group(1)), float(dm.group(2))
                area_explicit = _search(rf"(\d+(?:\.\d+)?)\s*{unit_re}", rest)
                area_v = float(area_explicit) if area_explicit else round(l_v * w_v, 2)
                if 2.0 <= l_v <= 60.0 and 2.0 <= w_v <= 60.0:
                    _add_room(room_id, area_v, l_v, w_v, area_v)
                continue

            # Pipe or whitespace numeric columns after room ID (+ optional building/floor text)
            nums = [float(n) for n in re.findall(r"(?<![A-Za-z0-9\-])(\d{1,4}(?:\.\d+)?)(?![A-Za-z0-9\-])", rest)]
            if len(nums) >= 3:
                # Try sliding triple (L, W, Area) matching L <= 60, W <= 60, L*W ~ Area (or adjacent 3 decimals)
                matched_triple = False
                for idx in range(len(nums) - 2):
                    l_v, w_v, a_v = nums[idx], nums[idx + 1], nums[idx + 2]
                    if 2.0 <= l_v <= 60.0 and 2.0 <= w_v <= 60.0 and 10.0 <= a_v <= 2000.0:
                        if abs(l_v * w_v - a_v) <= max(0.15 * a_v, 1.0):
                            _add_room(room_id, a_v, l_v, w_v, a_v)
                            matched_triple = True
                            break
                if matched_triple:
                    continue
            if len(nums) == 2 and has_dim_table_hdr:
                l_v, w_v = nums[0], nums[1]
                if 2.0 <= l_v <= 60.0 and 2.0 <= w_v <= 60.0:
                    _add_room(room_id, round(l_v * w_v, 2), l_v, w_v)
                    continue
            if len(nums) >= 1:
                area_u = _search(rf"(\d+(?:\.\d+)?)\s*{unit_re}", rest)
                if area_u:
                    _add_room(room_id, float(area_u))

        min_area = round(min(r["area_sqm"] for r in rooms), 2) if rooms else None
        if min_area is None:
            # Explicit measured minimum summary only (strictly exclude APH norm/required/standard lines)
            for m in re.finditer(
                rf"(?i)(Minimum\s+(?:Classroom\s+)?(?:Room\s+)?(?:Carpet\s+)?Area)\s*[:\-]\s*(\d+(?:\.\d+)?)\s*{unit_re}",
                text,
            ):
                prefix = text[max(0, m.start() - 30): m.start()].lower()
                if any(tok in prefix for tok in ("required", "aph", "standard", "norm", "threshold")):
                    continue
                min_area = round(float(m.group(2)), 2)
                break

        g_floors = _search(r"Floors?[:\s]+G\s*\+\s*(\d+)", text)
        total_floors = _search(r"\b(\d+)\s+Floors\b", text)
        coverage = _search(rf"(?:Ground\s*Coverage|Footprint)[:\s.]*([\d,]+(?:\.\d+)?)\s*{unit_re}", text)
        return {
            "room_dimensions": dims,
            "floors": int(g_floors) + 1 if g_floors else (int(total_floors) if total_floors else None),
            "ground_coverage_sqm": _num(coverage),
            "approval_number": _search(
                r"(?:Report\s+Reference|(?:Approval|Sanction|Plan)\s*(?:No|Number))\.?[:\s]*([A-Za-z0-9/\-_]{4,})",
                text,
            ),
            "built_up_area_sqm": _num(area),
            "sanctioning_authority": _search(r"(?:Approved\s*by|Sanctioned\s*by)[:\s.]*([^\n\r,]+)", text),
            "classrooms": rooms,
            "classroom_count": len(rooms) or None,
            "min_classroom_area_sqm": min_area,
        }

    def _extract_noc(self, text: str) -> dict[str, Any]:
        return {
            "noc_number": _search(
                r"(?:Affiliation\s+Reference|Reference\s+No|(?:NOC|Letter|Ref)\s*No)\.?[:\s]*([A-Za-z0-9/\-_]{4,})",
                text,
            ),
            "valid_until": _search(r"(?:Valid\s*(?:Up\s*to|Upto|Until|till)|Validity)[:\s.]*" + DATE_PATTERN, text),
            "issue_date": _search(r"(?:Date\s*of\s*Issue|Issue\s*Date|Dated)[:\s.]*" + DATE_PATTERN, text),
            "university": _search(r"(" + r"[A-Z][A-Za-z.&,'\- ]{3,120}?University" + r")", text, 0),
            "holder": self._holder(text) or _search(r"Name\s+of\s+Institution\s*\n+\s*" + NAME_LINE + r"(?:\n|$)", text),
        }


data_extractor = DataExtractor()
