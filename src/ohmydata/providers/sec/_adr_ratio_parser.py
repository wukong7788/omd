"""Offline deterministic parser for SEC Form 20-F/40-F ADS-to-ordinary-share ratios."""

from __future__ import annotations

import html
from dataclasses import dataclass
from decimal import Decimal, localcontext
from enum import StrEnum

from ._adr_ratio_patterns import (
    _ANY_ADR_TERM_RE,
    _ANY_TAG_RE,
    _BLOCK_TAG_RE,
    _COVER_TEXT_WINDOW,
    _CURRENT_TRANSITION_RE,
    _DIRECT_ORDINARY_SHARE_RE,
    _DISQUALIFYING_SUFFIX_RE,
    _HISTORICAL_PREFIX_RE,
    _INVERSE_ADS_PATTERN,
    _MAX_ADR_DOCUMENT_BYTES,
    _MAX_PLAUSIBLE_ADR_RATIO,
    _MAX_SNIPPET_LEN,
    _PLURAL_ADS_PATTERN,
    _SECTION_12B_END_RE,
    _SECTION_12B_RE,
    _SENTENCE_BREAK_RE,
    _SINGLE_ADS_PATTERNS,
    _WHITESPACE_RE,
    ADR_RATIO_PARSER_VERSION,
    _normalize_ratio,
    _parse_count_token,
)
from .adr_metadata import SecShareBasis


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
        .replace("\u2018", "'")
        .replace("\u2019", "'")
        .replace("\u201c", '"')
        .replace("\u201d", '"')
    )
    return _WHITESPACE_RE.sub(" ", normalized).strip()


def _is_historical_match(text: str, start: int) -> bool:
    prefix = text[max(0, start - 180) : start]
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
            if "interest in" in m.group(0).lower() or _is_historical_match(text, m.start()):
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


def _extract_sec12b_window(cover_text: str) -> str | None:
    sec12b = _SECTION_12B_RE.search(cover_text)
    if sec12b is None:
        return None
    end_match = _SECTION_12B_END_RE.search(cover_text, sec12b.end())
    end_pos = min(end_match.start(), sec12b.start() + 2500) if end_match else sec12b.start() + 2000
    return cover_text[sec12b.start() : end_pos]


def parse_sec_adr_ratio_from_document(
    raw_document: bytes | str,
    *,
    form: str | None = None,
    cover_only: bool = False,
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
    sec12b_window = _extract_sec12b_window(cover_text)
    cover_source = "sec_20f_cover_12b" if sec12b_window is not None else "sec_20f_cover"
    cover_res = _evaluate_matches(_scan_ratio_candidates(cover_text), ratio_source=cover_source)
    if cover_res is not None:
        return cover_res

    if not cover_only:
        body_res = _evaluate_matches(
            _scan_ratio_candidates(clean_text), ratio_source="sec_20f_body_text"
        )
        if body_res is not None:
            return body_res

    if (
        sec12b_window is not None
        and _DIRECT_ORDINARY_SHARE_RE.search(sec12b_window) is not None
        and _ANY_ADR_TERM_RE.search(sec12b_window) is None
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
    "ADR_RATIO_PARSER_VERSION",
    "_MAX_ADR_DOCUMENT_BYTES",
    "SecAdrRatioParseResult",
    "SecAdrRatioStatus",
    "extract_clean_filing_text",
    "parse_sec_adr_ratio_from_document",
]
