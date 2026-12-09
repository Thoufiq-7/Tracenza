"""Field normalisation and fuzzy matching with explainable, field-level results."""

import re
from datetime import date
from difflib import SequenceMatcher
from typing import Any

try:
    from rapidfuzz import fuzz
    from rapidfuzz.distance import JaroWinkler, Levenshtein
except ImportError:  # pragma: no cover - pure-Python fallback for Cloudflare Python Workers
    class _PureFuzz:
        @staticmethod
        def ratio(a: str, b: str) -> float:
            return round(SequenceMatcher(None, a, b).ratio() * 100.0, 2)

        @staticmethod
        def token_set_ratio(a: str, b: str) -> float:
            ta, tb = set(a.split()), set(b.split())
            inter = sorted(ta & tb)
            diff_a = sorted(ta - tb)
            diff_b = sorted(tb - ta)
            sect = " ".join(inter)
            s1 = (sect + " " + " ".join(diff_a)).strip()
            s2 = (sect + " " + " ".join(diff_b)).strip()
            if not sect:
                return _PureFuzz.ratio(" ".join(sorted(ta)), " ".join(sorted(tb)))
            return max(
                _PureFuzz.ratio(sect, s1),
                _PureFuzz.ratio(sect, s2),
                _PureFuzz.ratio(s1, s2),
            )

    class _PureJaroWinkler:
        @staticmethod
        def similarity(s1: str, s2: str) -> float:
            if s1 == s2:
                return 1.0
            len1, len2 = len(s1), len(s2)
            if len1 == 0 or len2 == 0:
                return 0.0
            match_dist = max(max(len1, len2) // 2 - 1, 0)
            s1_matches = [False] * len1
            s2_matches = [False] * len2
            matches = 0
            for i in range(len1):
                start = max(0, i - match_dist)
                end = min(i + match_dist + 1, len2)
                for j in range(start, end):
                    if not s2_matches[j] and s1[i] == s2[j]:
                        s1_matches[i] = True
                        s2_matches[j] = True
                        matches += 1
                        break
            if matches == 0:
                return 0.0
            t = 0
            k = 0
            for i in range(len1):
                if s1_matches[i]:
                    while not s2_matches[k]:
                        k += 1
                    if s1[i] != s2[k]:
                        t += 1
                    k += 1
            jaro = ((matches / len1) + (matches / len2) + ((matches - t / 2) / matches)) / 3.0
            prefix = 0
            for c1, c2 in zip(s1[:4], s2[:4]):
                if c1 == c2:
                    prefix += 1
                else:
                    break
            return jaro + 0.1 * prefix * (1.0 - jaro)

    class _PureLevenshtein:
        @staticmethod
        def distance(a: str, b: str) -> int:
            if len(a) < len(b):
                a, b = b, a
            if not b:
                return len(a)
            prev = list(range(len(b) + 1))
            for i, ca in enumerate(a, 1):
                curr = [i]
                for j, cb in enumerate(b, 1):
                    curr.append(min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + (ca != cb)))
                prev = curr
            return prev[-1]

    fuzz = _PureFuzz()
    JaroWinkler = _PureJaroWinkler()
    Levenshtein = _PureLevenshtein()

from app.ml.dates import parse_date

ABBREVIATIONS = {
    r"\binst\.?\b": "institute",
    r"\binstt\.?\b": "institute",
    r"\btech\.?\b": "technology",
    r"\bengg\.?\b": "engineering",
    r"\bengr\.?\b": "engineering",
    r"\bcoll\.?\b": "college",
    r"\bst\.?\b": "saint",
    r"\buniv\.?\b": "university",
    r"\bmgmt\.?\b": "management",
    r"\bsci\.?\b": "science",
    r"&": " and ",
}
STOPWORDS = {"the", "of", "and", "m/s", "ms"}


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    s = value.lower()
    for pattern, repl in ABBREVIATIONS.items():
        s = re.sub(pattern, repl, s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    return " ".join(w for w in s.split() if w not in STOPWORDS)


def name_similarity(a: str | None, b: str | None) -> float:
    """0-100 similarity combining token-set ratio and Jaro-Winkler on normalised names."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    token = fuzz.token_set_ratio(na, nb)
    jw = JaroWinkler.similarity(na, nb) * 100
    return round(max(token, jw * 0.95), 1)


OCR_DIGIT_CONFUSIONS = str.maketrans({"O": "0", "o": "0", "D": "0", "I": "1", "l": "1", "|": "1", "Z": "2", "z": "2",
                                       "S": "5", "s": "5", "B": "8", "G": "6"})


def ocr_fix_identifier(value: str | None) -> str | None:
    """Repair common OCR look-alike errors inside digit-dominated segments of an identifier
    (e.g. '2OZO' -> '2020'), leaving alphabetic segments such as 'NOC' or 'DFS' unchanged."""
    if not value:
        return value
    confusable = set("OoDIl|ZzSsBG")

    def repair(m: re.Match) -> str:
        run, start, end = m.group(0), m.start(), m.end()
        touches_digit = (start > 0 and value[start - 1].isdigit()) or (end < len(value) and value[end].isdigit())
        if touches_digit and len(run) <= 4 and all(c in confusable for c in run):
            return run.translate(OCR_DIGIT_CONFUSIONS)
        return run

    return re.sub(r"[A-Za-z|]+", repair, value)


def identifier_distance(a: str | None, b: str | None) -> int:
    return Levenshtein.distance(normalize_identifier(a), normalize_identifier(b))


def normalize_identifier(value: str | None) -> str:
    return re.sub(r"[\s\-_/.]", "", (value or "").upper())


def compare_field(field: str, submitted: Any, official: Any, kind: str = "text", threshold: float = 88.0) -> dict[str, Any]:
    """Compare one field and explain the outcome."""
    row: dict[str, Any] = {"field": field, "submitted": submitted, "official": official, "kind": kind}
    if submitted in (None, "") :
        row.update(match=None, score=None, reason="Not found in the submitted document (OCR)")
        return row
    if official in (None, ""):
        row.update(match=None, score=None, reason="Not available from the official source")
        return row

    if kind == "name":
        score = name_similarity(str(submitted), str(official))
        row.update(score=score, match=score >= threshold,
                   reason=f"Name similarity {score:.0f}% (threshold {threshold:.0f}%) after normalising abbreviations")
    elif kind == "identifier":
        same = normalize_identifier(str(submitted)) == normalize_identifier(str(official))
        row.update(score=100.0 if same else 0.0, match=same,
                   reason="Identifiers match exactly" if same else "Identifiers differ")
    elif kind == "date":
        d1 = submitted if isinstance(submitted, date) else parse_date(str(submitted))
        d2 = official if isinstance(official, date) else parse_date(str(official))
        if d1 is None or d2 is None:
            row.update(match=None, score=None, reason="Date could not be parsed")
        else:
            row.update(score=100.0 if d1 == d2 else 0.0, match=d1 == d2,
                       submitted=d1.isoformat(), official=d2.isoformat(),
                       reason="Dates match" if d1 == d2 else f"Date differs by {abs((d1 - d2).days)} days")
    elif kind == "number":
        try:
            n1, n2 = float(submitted), float(official)
            tol = max(abs(n2) * 0.02, 0.01)
            ok = abs(n1 - n2) <= tol
            row.update(score=100.0 if ok else 0.0, match=ok,
                       reason="Values match (±2%)" if ok else f"Values differ ({n1:g} vs {n2:g})")
        except (TypeError, ValueError):
            row.update(match=None, score=None, reason="Not a number")
    else:
        score = float(fuzz.ratio(str(submitted).lower().strip(), str(official).lower().strip()))
        row.update(score=score, match=score >= threshold, reason=f"Text similarity {score:.0f}%")
    return row
