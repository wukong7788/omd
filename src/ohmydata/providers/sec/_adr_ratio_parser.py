"""Offline deterministic parser for SEC Form 20-F ADS-to-ordinary-share ratios."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext
from enum import StrEnum

from .adr_metadata import SecShareBasis

_MAX_ADR_DOCUMENT_BYTES = 64 * 1024 * 1024
_COVER_TEXT_WINDOW = 60_000
_MAX_SNIPPET_LEN = 220
_MAX_PLAUSIBLE_ADR_RATIO = Decimal(10_000)

_BLOCK_TAG_RE = re.compile(
    r"</?(?:p|div|tr|td|th|li|h[1-6]|br|table|section)\b[^>]*>", re.IGNORECASE
)
_ANY_TAG_RE = re.compile(r"<[^>]{0,4096}>")
_WHITESPACE_RE = re.compile(r"\s+")

_ONES_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}
_TENS_WORDS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_FRACTION_WORDS: dict[str, Decimal] = {
    "half": Decimal("0.5"),
    "one-half": Decimal("0.5"),
    "one half": Decimal("0.5"),
    "one-quarter": Decimal("0.25"),
    "one quarter": Decimal("0.25"),
    "one-fourth": Decimal("0.25"),
    "one fourth": Decimal("0.25"),
    "one-fifth": Decimal("0.2"),
    "one fifth": Decimal("0.2"),
    "two-fifths": Decimal("0.4"),
    "two fifths": Decimal("0.4"),
    "one-eighth": Decimal("0.125"),
    "one eighth": Decimal("0.125"),
    "one-tenth": Decimal("0.1"),
    "one tenth": Decimal("0.1"),
}

_SUB_HUNDRED_WORDS = (
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)"
    r"(?:[- ](?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|"
    r"fourteen|fifteen|sixteen|seventeen|eighteen|nineteen)"
)
_COUNT_ATOM = (
    r"(?:"
    r"one[- ]half|one[- ]quarter|one[- ]fourth|one[- ]fifth|two[- ]fifths|one[- ]eighth|one[- ]tenth|"
    rf"(?:(?:one|two|three|four|five|six|seven|eight|nine)\s+hundred(?:\s+(?:and\s+)?{_SUB_HUNDRED_WORDS})?)|"
    r"(?:(?:one|two|three|four|five|six|seven|eight|nine|ten)\s+thousand)|"
    rf"{_SUB_HUNDRED_WORDS}|"
    r"[0-9]+(?:,[0-9]{3})*(?:\.[0-9]+)?|"
    r"[0-9]+/[0-9]+"
    r")"
)
_COUNT_TOKEN = rf"(?P<count>{_COUNT_ATOM}(?:\s*\(\s*{_COUNT_ATOM}\s*\))?(?:\s+of\s+(?:a|an|one))?)"
_ADS_COUNT_TOKEN = rf"(?P<ads_count>{_COUNT_ATOM}(?:\s*\(\s*{_COUNT_ATOM}\s*\))?)"

_SHARE_KIND = (
    r"(?:"
    r"(?:(?:Class|Series)\s+[A-Z0-9]+\s+|non-voting\s+|voting\s+|registered\s+|fully\s+paid\s+)*"
    r"(?:ordinary|common|H|A|B|capital|equity|preferred|preference)\s+shares?"
    r"|shares?\s+of\s+(?:(?:Class|Series)\s+[A-Z0-9]+\s+)?(?:ordinary|common|capital|preferred|preference)\s+(?:stock|shares?)"
    r"|common\s+stock"
    r")"
)
_ADS_SINGULAR = r"(?:American\s+Depositary\s+(?:Share|Receipt)s?|ADSs?|ADRs?)"

# Patterns returning (ordinary_shares_per_adr = ord_count)
_SINGLE_ADS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\beach\s+{_ADS_SINGULAR}\b[^.;:\n]{{0,70}}?\brepresent(?:s|ing)\b\s+(?:the\s+right\s+to\s+receive\s+)?{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ADS_SINGULAR}(?:\s*\([^)]{{0,32}}\))?\s*,?\s*(?:\(?\s*each\s+representing\s+|each\s+of\s+which\s+represents\s+){_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:one|1)\s+{_ADS_SINGULAR}\s*(?:=|equals|to|for(?:\s+every)?|represents?)\s*{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bratio\s+of\s+(?:one|1)\s+{_ADS_SINGULAR}\s+(?:to|for(?:\s+every)?)\s+{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
)

# Patterns with explicit ADS count and ordinary count: ratio = ord_count / ads_count
_PLURAL_ADS_PATTERN = re.compile(
    rf"\b{_ADS_COUNT_TOKEN}\s+{_ADS_SINGULAR}\s+(?:represent|represents|representing|equal|equals)\s+{_COUNT_TOKEN}\s+{_SHARE_KIND}",
    re.IGNORECASE,
)

# Inverse pattern: each ordinary share is represented by <N> ADSs -> ratio = 1 / N
_INVERSE_ADS_PATTERN = re.compile(
    rf"\beach\s+{_SHARE_KIND}\s+(?:is\s+represented\s+by|represents)\s+{_ADS_COUNT_TOKEN}\s+{_ADS_SINGULAR}\b",
    re.IGNORECASE,
)

_HISTORICAL_PREFIX_RE = re.compile(
    r"\b(?:prior\s+to|previously|formerly|before\s+(?:the|our|such)|changed\s+from|"
    r"increased\s+from|reduced\s+from|adjusted\s+from|split\s+from|originally|"
    r"effective\s+until|prior\s+ratio)\b",
    re.IGNORECASE,
)
_DISQUALIFYING_SUFFIX_RE = re.compile(
    r"^\s*(?:%|percent\b|of\s+(?:the|our|its)\s+(?:total|issued|outstanding|voting|equity|share))",
    re.IGNORECASE,
)
_SECTION_12B_RE = re.compile(
    r"Securities\s+registered\s+pursuant\s+to\s+Section\s+12\(b\)", re.IGNORECASE
)
_DIRECT_ORDINARY_SHARE_RE = re.compile(
    r"\b(?:(?:Class\s+[A-Z0-9]+\s+)?(?:ordinary|common)\s+shares?|common\s+stock)\b",
    re.IGNORECASE,
)
_ANY_ADR_TERM_RE = re.compile(r"American\s+Depositary|\bADSs?\b|\bADRs?\b", re.IGNORECASE)


class SecAdrRatioStatus(StrEnum):
    """Explicit outcome for a filing-level ADR ratio extraction."""

    RESOLVED = "RESOLVED"
    DIRECT_ORDINARY = "DIRECT_ORDINARY"
    AMBIGUOUS = "AMBIGUOUS"
    UNKNOWN = "UNKNOWN"
    FETCH_FAILED = "FETCH_FAILED"


@dataclass(frozen=True)
class SecAdrRatioParseResult:
    """Pure result of parsing one SEC filing's primary document for its ADS ratio."""

    status: SecAdrRatioStatus
    ordinary_shares_per_adr: Decimal | None
    share_basis: SecShareBasis
    ratio_source: str | None
    matched_snippet: str | None = None
    candidate_ratios: tuple[Decimal, ...] = ()


def _strip_hidden_blocks(text: str) -> str:
    """Remove script, style, ix:header, and ix:hidden blocks in O(n) time."""
    lower = text.lower()
    out: list[str] = []
    pos = 0
    n = len(text)
    tags = ("<script", "<style", "<ix:header", "<ix:hidden")
    end_tags = ("</script>", "</style>", "</ix:header>", "</ix:hidden>")
    while pos < n:
        next_pos = n
        found_idx = -1
        for idx, open_tag in enumerate(tags):
            found = lower.find(open_tag, pos)
            if found != -1 and found < next_pos:
                next_pos = found
                found_idx = idx
        if found_idx == -1:
            out.append(text[pos:])
            break
        out.append(text[pos:next_pos])
        close_pos = lower.find(end_tags[found_idx], next_pos)
        if close_pos == -1:
            break
        pos = close_pos + len(end_tags[found_idx])
    return "".join(out)


def extract_clean_filing_text(raw_document: bytes | str) -> str:
    """Decode and normalize bounded SEC filing HTML/SGML/text into searchable prose."""
    if isinstance(raw_document, bytes):
        if len(raw_document) > _MAX_ADR_DOCUMENT_BYTES:
            raise ValueError("SEC filing document exceeds byte limit")
        text = raw_document.decode("utf-8", errors="replace")
    elif isinstance(raw_document, str):
        if len(raw_document.encode("utf-8", errors="ignore")) > _MAX_ADR_DOCUMENT_BYTES:
            raise ValueError("SEC filing document exceeds byte limit")
        text = raw_document
    else:
        raise TypeError("raw_document must be bytes or str")

    visible = _strip_hidden_blocks(text)
    spaced = _BLOCK_TAG_RE.sub(" ", visible)
    no_tags = _ANY_TAG_RE.sub(" ", spaced)
    unescaped = html.unescape(no_tags)
    normalized = (
        unescaped.replace("\xa0", " ")
        .replace("\u200b", "")
        .replace("\u2011", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def _parse_word_int(phrase: str) -> int | None:
    cleaned = " ".join(phrase.lower().replace("-", " ").split())
    if cleaned in _ONES_WORDS:
        return _ONES_WORDS[cleaned]
    if cleaned in _TENS_WORDS:
        return _TENS_WORDS[cleaned]
    tokens = [t for t in cleaned.split() if t != "and"]
    if not tokens:
        return None
    total = 0
    current = 0
    for tok in tokens:
        if tok in _ONES_WORDS:
            current += _ONES_WORDS[tok]
        elif tok in _TENS_WORDS:
            current += _TENS_WORDS[tok]
        elif tok == "hundred":
            if current == 0:
                return None
            current *= 100
        elif tok == "thousand":
            if current == 0:
                return None
            total += current * 1000
            current = 0
        else:
            return None
    val = total + current
    return val if val > 0 else None


def _parse_single_count(atom: str) -> Decimal | None:
    s = " ".join(atom.strip().lower().split())
    if not s:
        return None
    if s in _FRACTION_WORDS:
        return _FRACTION_WORDS[s]
    if "/" in s:
        parts = s.split("/")
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        num, den = int(parts[0]), int(parts[1])
        if num <= 0 or den <= 0:
            return None
        with localcontext() as ctx:
            ctx.prec = 18
            val = (Decimal(num) / Decimal(den)).normalize()
        return val
    numeric = s.replace(",", "")
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", numeric):
        try:
            val = Decimal(numeric)
        except InvalidOperation:
            return None
        return val if val.is_finite() and val > 0 else None
    word_val = _parse_word_int(s)
    return Decimal(word_val) if word_val is not None else None


def _parse_count_token(token: str) -> Decimal | None:
    cleaned = re.sub(r"\s+of\s+(?:a|an|one)\s*$", "", token.strip(), flags=re.IGNORECASE)
    paren = re.fullmatch(r"(.+?)\s*\(\s*(.+?)\s*\)", cleaned)
    if paren is not None:
        left = _parse_single_count(paren.group(1))
        right = _parse_single_count(paren.group(2))
        if left is None or right is None:
            return None
        if abs(left - right) > Decimal("1e-6"):
            return None
        val = right
    else:
        val = _parse_single_count(cleaned)
    if val is None or not val.is_finite() or val <= 0 or val > _MAX_PLAUSIBLE_ADR_RATIO:
        return None
    return val.normalize()


def _normalize_ratio(val: Decimal) -> Decimal:
    text = format(val, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return Decimal(text)


_CURRENT_TRANSITION_RE = re.compile(
    r"\b(?:following|thereafter|currently|presently|since|as\s+of\s+the\s+date)\b"
    r"|,\s+(?:and\s+)?(?:effective|subsequent\s+to)\b",
    re.IGNORECASE,
)


_SENTENCE_BREAK_RE = re.compile(
    r"(?<!\bJan)(?<!\bFeb)(?<!\bMar)(?<!\bApr)(?<!\bAug)(?<!\bSept)"
    r"(?<!\bSep)(?<!\bOct)(?<!\bNov)(?<!\bDec)(?<!\bU\.S)(?<!\bNo)"
    r"(?<!\bInc)(?<!\bLtd)(?<!\bCorp)(?<!\bS\.A)(?<!\bCo)\.\s+|;\s+|\n"
)


def _is_historical_match(text: str, start: int) -> bool:
    prefix = text[max(0, start - 160) : start]
    last_break = None
    for m in _SENTENCE_BREAK_RE.finditer(prefix):
        last_break = m.end()
    if last_break is not None:
        prefix = prefix[last_break:]
    hist_matches = list(_HISTORICAL_PREFIX_RE.finditer(prefix))
    if not hist_matches:
        return False
    last_hist = hist_matches[-1].end()
    curr_matches = list(_CURRENT_TRANSITION_RE.finditer(prefix))
    return not (curr_matches and curr_matches[-1].start() >= last_hist)


def _clean_snippet(text: str, start: int, end: int) -> str:
    raw = text[max(0, start - 20) : min(len(text), end + 20)].strip()
    if len(raw) <= _MAX_SNIPPET_LEN:
        return raw
    return raw[: _MAX_SNIPPET_LEN - 3] + "..."


def _scan_ratio_candidates(text: str) -> list[tuple[Decimal, str]]:
    found: list[tuple[Decimal, str]] = []
    for pat in _SINGLE_ADS_PATTERNS:
        for m in pat.finditer(text):
            if _DISQUALIFYING_SUFFIX_RE.search(text[m.end() : m.end() + 48]):
                continue
            if "interest in" in m.group(0).lower():
                continue
            if _is_historical_match(text, m.start()):
                continue
            ratio = _parse_count_token(m.group("count"))
            if ratio is not None:
                found.append((_normalize_ratio(ratio), _clean_snippet(text, m.start(), m.end())))

    for m in _PLURAL_ADS_PATTERN.finditer(text):
        if _DISQUALIFYING_SUFFIX_RE.search(text[m.end() : m.end() + 48]):
            continue
        if "interest in" in m.group(0).lower() or _is_historical_match(text, m.start()):
            continue
        ads_cnt = _parse_count_token(m.group("ads_count"))
        ord_cnt = _parse_count_token(m.group("count"))
        if ads_cnt is None or ord_cnt is None or ads_cnt <= 0:
            continue
        with localcontext() as ctx:
            ctx.prec = 18
            ratio = ord_cnt / ads_cnt
        if 0 < ratio <= _MAX_PLAUSIBLE_ADR_RATIO:
            found.append((_normalize_ratio(ratio), _clean_snippet(text, m.start(), m.end())))

    for m in _INVERSE_ADS_PATTERN.finditer(text):
        if _is_historical_match(text, m.start()):
            continue
        ads_cnt = _parse_count_token(m.group("ads_count"))
        if ads_cnt is None or ads_cnt <= 0:
            continue
        with localcontext() as ctx:
            ctx.prec = 18
            ratio = Decimal(1) / ads_cnt
        if 0 < ratio <= _MAX_PLAUSIBLE_ADR_RATIO:
            found.append((_normalize_ratio(ratio), _clean_snippet(text, m.start(), m.end())))

    return found


def _evaluate_matches(
    matches: list[tuple[Decimal, str]],
    *,
    ratio_source: str,
) -> SecAdrRatioParseResult | None:
    if not matches:
        return None
    distinct = tuple(sorted({ratio for ratio, _ in matches}))
    if len(distinct) == 1:
        return SecAdrRatioParseResult(
            status=SecAdrRatioStatus.RESOLVED,
            ordinary_shares_per_adr=distinct[0],
            share_basis=SecShareBasis.ORDINARY_SHARES,
            ratio_source=ratio_source,
            matched_snippet=matches[0][1],
            candidate_ratios=distinct,
        )
    return SecAdrRatioParseResult(
        status=SecAdrRatioStatus.AMBIGUOUS,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=ratio_source,
        matched_snippet=matches[0][1],
        candidate_ratios=distinct,
    )


def parse_sec_adr_ratio_from_document(
    raw_document: bytes | str,
    *,
    form: str | None = None,
) -> SecAdrRatioParseResult:
    """Extract an auditable ADS-to-ordinary-share ratio from a SEC 20-F/40-F filing."""
    clean_text = extract_clean_filing_text(raw_document)
    if not clean_text:
        return SecAdrRatioParseResult(
            status=SecAdrRatioStatus.UNKNOWN,
            ordinary_shares_per_adr=None,
            share_basis=SecShareBasis.UNKNOWN,
            ratio_source=None,
        )

    cover_text = clean_text[:_COVER_TEXT_WINDOW]
    cover_source = (
        "sec_20f_cover_12b" if _SECTION_12B_RE.search(cover_text) is not None else "sec_20f_cover"
    )
    cover_res = _evaluate_matches(_scan_ratio_candidates(cover_text), ratio_source=cover_source)
    if cover_res is not None:
        return cover_res

    body_res = _evaluate_matches(
        _scan_ratio_candidates(clean_text), ratio_source="sec_20f_body_text"
    )
    if body_res is not None:
        return body_res

    sec12b = _SECTION_12B_RE.search(cover_text)
    if sec12b is not None:
        sec12b_window = cover_text[sec12b.start() : sec12b.start() + 3000]
        if (
            _DIRECT_ORDINARY_SHARE_RE.search(sec12b_window) is not None
            and _ANY_ADR_TERM_RE.search(cover_text) is None
        ):
            return SecAdrRatioParseResult(
                status=SecAdrRatioStatus.DIRECT_ORDINARY,
                ordinary_shares_per_adr=Decimal(1),
                share_basis=SecShareBasis.ORDINARY_SHARES,
                ratio_source="sec_20f_direct_ordinary_listing",
                matched_snippet=_clean_snippet(sec12b_window, 0, min(140, len(sec12b_window))),
                candidate_ratios=(Decimal(1),),
            )

    base_form = form.strip().upper().removesuffix("/A") if isinstance(form, str) else ""
    if base_form == "40-F" and _ANY_ADR_TERM_RE.search(cover_text) is None:
        return SecAdrRatioParseResult(
            status=SecAdrRatioStatus.DIRECT_ORDINARY,
            ordinary_shares_per_adr=Decimal(1),
            share_basis=SecShareBasis.ORDINARY_SHARES,
            ratio_source="sec_40f_direct_ordinary_listing",
            matched_snippet=_clean_snippet(cover_text, 0, min(140, len(cover_text))),
            candidate_ratios=(Decimal(1),),
        )

    return SecAdrRatioParseResult(
        status=SecAdrRatioStatus.UNKNOWN,
        ordinary_shares_per_adr=None,
        share_basis=SecShareBasis.UNKNOWN,
        ratio_source=None,
    )


__all__ = [
    "SecAdrRatioParseResult",
    "SecAdrRatioStatus",
    "extract_clean_filing_text",
    "parse_sec_adr_ratio_from_document",
]
