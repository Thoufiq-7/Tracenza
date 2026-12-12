"""Keyword-based AICTE document classifier with specificity weighting and explainable scores."""

from app.models.document import DocumentType


class DocumentClassifier:
    # Tuple of (keyword, text_weight). Strong/explicit document titles and unique domain terms weigh more
    # than generic incidental terms (e.g. "qualification" or "cadre ratio" inside an NOC's clauses).
    KEYWORDS: dict[DocumentType, list[tuple[str, int]]] = {
        DocumentType.FIRE_SAFETY: [
            ("fire safety inspection", 4), ("fire safety compliance certificate", 5),
            ("no objection certificate fire", 4), ("noc fire", 3), ("chief fire officer", 3),
            ("directorate of fire services", 4), ("fire safety", 2), ("fire fighting", 2),
            ("fire prevention", 2), ("fire service", 2), ("fire station", 2), ("fire compliance", 2), ("fire noc", 3),
        ],
        DocumentType.AUDIT_REPORT: [
            ("independent auditor's report", 5), ("auditor's report", 4), ("balance sheet", 3),
            ("income and expenditure", 3), ("statutory auditor", 3), ("chartered accountant", 2),
            ("profit and loss", 2), ("financial year", 2), ("udin", 3),
        ],
        DocumentType.LAND_DOCUMENT: [
            ("institutional lease agreement", 5), ("registered institutional property", 4),
            ("lease deed", 4), ("sale deed", 4), ("gift deed", 4), ("land registration", 3),
            ("title deed", 3), ("sub-registrar", 3), ("khasra", 2), ("khatauni", 2),
            ("survey no", 2), ("patta", 2), ("acres", 1),
        ],
        DocumentType.FACULTY_LIST: [
            ("faculty information & regular staff register", 6), ("faculty information and staff register", 6),
            ("nominal roll of approved teaching faculty", 5), ("faculty information / staff register", 5),
            ("faculty details", 3), ("faculty list", 3), ("teaching staff", 3),
            ("assistant professor", 2), ("associate professor", 2),
            ("cadre ratio", 1), ("qualification", 1), ("faculty strength", 1), ("date of joining", 1),
        ],
        DocumentType.NOC: [
            ("university affiliation and no objection certificate", 6),
            ("no objection certificate", 4), ("consent of affiliation", 4), ("university noc", 4),
            ("university affiliation", 3), ("affiliation reference", 3), ("university registrar", 3),
            ("office of the registrar", 3), ("affiliation validity", 3), ("affiliating university", 3),
            ("grant of affiliation", 3), ("directorate of technical education", 2),
            ("board of technical education", 2), ("affiliation", 2),
        ],
        DocumentType.AFFIDAVIT: [
            ("university affidavit", 5), ("institutional undertaking", 4), ("notary public", 3),
            ("solemnly affirm", 3), ("non-judicial stamp", 3), ("non-judicial e-stamp", 3),
            ("oath commissioner", 3), ("affidavit", 3), ("stamp paper", 2), ("deponent", 2),
            ("e-stamp", 2), ("before me", 1),
        ],
        DocumentType.ASSET_REGISTER: [
            ("laboratory equipment asset register", 6), ("itemized laboratory equipment", 5),
            ("asset register", 4), ("equipment register", 4), ("stock register", 3),
            ("serial no", 2), ("s/n:", 2),
        ],
        DocumentType.BUILDING_PLAN: [
            ("building plan & classroom carpet area", 6), ("building approval and occupancy inspection", 5),
            ("classroom-wise carpet area", 5), ("building plan", 4), ("approved blueprint", 4),
            ("sanctioned plan", 4), ("municipal corporation", 2), ("development authority", 2),
            ("floor area ratio", 2), ("carpet area", 2), ("architectural drawing", 2), ("classroom", 1),
        ],
    }

    def _detailed_scores(self, text: str, original_filename: str = "") -> dict[DocumentType, dict[str, int]]:
        text_lower = text.lower()
        header_lower = text_lower[:800]
        filename_lower = original_filename.lower()
        out: dict[DocumentType, dict[str, int]] = {}
        for doc_type, entries in self.KEYWORDS.items():
            total = 0
            strong_hits = 0
            title_hits = 0
            for kw, weight in entries:
                if kw in text_lower:
                    total += weight
                    if weight >= 3:
                        strong_hits += 1
                    if weight >= 3 and kw in header_lower:
                        total += 2
                        title_hits += 1
                if kw.replace(" ", "_") in filename_lower or kw in filename_lower:
                    total += 3
            out[doc_type] = {"score": total, "strong": strong_hits, "title": title_hits}
        return out

    def scores(self, text: str, original_filename: str = "") -> dict[DocumentType, int]:
        return {dt: m["score"] for dt, m in self._detailed_scores(text, original_filename).items()}

    def _pick_best(
        self,
        detailed: dict[DocumentType, dict[str, int]],
        expected_type: DocumentType | None = None,
    ) -> tuple[DocumentType, int]:
        def rank(item: tuple[DocumentType, dict[str, int]]) -> tuple[int, int, int, int]:
            dt, m = item
            # Tie-breaker order: total score -> explicit title hits -> strong evidence hits -> uploaded slot (ties only!)
            return (m["score"], m["title"], m["strong"], 1 if expected_type and dt == expected_type else 0)

        best_type, best_meta = max(detailed.items(), key=rank)
        return best_type, best_meta["score"]

    def classify(
        self,
        text: str,
        original_filename: str = "",
        expected_type: DocumentType | None = None,
    ) -> DocumentType:
        best_type, best_score = self._pick_best(self._detailed_scores(text, original_filename), expected_type=expected_type)
        return best_type if best_score >= 2 else DocumentType.OTHER

    def classify_text_only(
        self,
        text: str,
        expected_type: DocumentType | None = None,
    ) -> tuple[DocumentType, int]:
        best_type, best_score = self._pick_best(self._detailed_scores(text, ""), expected_type=expected_type)
        return (best_type if best_score >= 4 else DocumentType.OTHER), best_score


classifier = DocumentClassifier()
