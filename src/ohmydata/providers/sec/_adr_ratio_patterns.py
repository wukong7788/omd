"""Regex patterns and count-token parsers for SEC 20-F/40-F ADS ratio extraction."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, localcontext

ADR_RATIO_PARSER_VERSION = "sec-adr-ratio-parser-v2"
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
    "one half": Decimal("0.5"),
    "one-half": Decimal("0.5"),
    "one quarter": Decimal("0.25"),
    "one-quarter": Decimal("0.25"),
    "one fourth": Decimal("0.25"),
    "one-fourth": Decimal("0.25"),
    "one fifth": Decimal("0.2"),
    "one-fifth": Decimal("0.2"),
    "two fifths": Decimal("0.4"),
    "two-fifths": Decimal("0.4"),
    "one eighth": Decimal("0.125"),
    "one-eighth": Decimal("0.125"),
    "one tenth": Decimal("0.1"),
    "one-tenth": Decimal("0.1"),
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
    r"|shares?\s+of\s+(?:(?:the\s+(?:registrant|Company|issuer)'s|our)\s+)?"
    r"(?:(?:Class|Series)\s+[A-Z0-9]+\s+)?(?:ordinary|common|capital|preferred|preference)\s+(?:stock|shares?)"
    r"|common\s+stock"
    r")"
)
_ADS_SINGULAR = r"(?:American\s+Deposit[ao]ry\s+(?:Share|Receipt)s?|ADSs?|ADRs?)"
_TRAILING_EACH_MOD = (
    r"(?:(?:[A-Za-z0-9&.'-]+\s+){0,3})?"
    r"(?:(?:ordinary|common|capital|preferred|preference|A|B|H)\s+)?shares?\s+each\b"
)

# Patterns returning ordinary_shares_per_adr = count
_SINGLE_ADS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"\beach\s+{_ADS_SINGULAR}\b[^.;:\n]{{0,70}}?\brepresent(?:s|ing)\b\s+"
        rf"(?:the\s+right\s+to\s+receive\s+)?{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ADS_SINGULAR}(?:\s*,?\s*or\s+{_ADS_SINGULAR})?(?:\s*\([^)]{{0,80}}\))?\s*,?\s*"
        rf"(?:\(?\s*each\s+(?:ADS\s+|ADR\s+)?representing\s+|each\s+of\s+which\s+represents\s+)"
        rf"{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\b(?:one|1)\s+{_ADS_SINGULAR}\s*(?:=|equals|to|for(?:\s+every)?|represents?)\s*"
        rf"{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"\bratio\s+of\s+(?:one|1)\s+{_ADS_SINGULAR}\s+(?:to|for(?:\s+every)?)\s+"
        rf"{_COUNT_TOKEN}\s+{_SHARE_KIND}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ADS_SINGULAR}\"?\s*,?\s*(?:each\s+)?represent(?:s|ing)?\b\s+"
        rf"{_COUNT_TOKEN}\s+{_TRAILING_EACH_MOD}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_ADS_SINGULAR}(?:\s*,?\s*which\s+(?:are\s+)?evidenced\s+by\s+[^.;:\n]{{0,70}}?)?"
        rf"\s*,?\s*(?:and\s+)?represent(?:s|ing)?\b\s+{_COUNT_TOKEN}\s+{_TRAILING_EACH_MOD}",
        re.IGNORECASE,
    ),
)

# Patterns with explicit ADS count and ordinary count: ratio = ord_count / ads_count
_PLURAL_ADS_PATTERN = re.compile(
    rf"\b{_ADS_COUNT_TOKEN}\s+{_ADS_SINGULAR}\s+(?:represent|represents|representing|equal|equals)\s+"
    rf"{_COUNT_TOKEN}\s+{_SHARE_KIND}",
    re.IGNORECASE,
)

# Inverse pattern: each ordinary share is represented by <N> ADSs -> ratio = 1 / N
_INVERSE_ADS_PATTERN = re.compile(
    rf"\beach\s+{_SHARE_KIND}\s+(?:is\s+represented\s+by|represents)\s+"
    rf"{_ADS_COUNT_TOKEN}\s+{_ADS_SINGULAR}\b",
    re.IGNORECASE,
)

_HISTORICAL_PREFIX_RE = re.compile(
    r"\b(?:prior\s+to|previously|formerly|before\s+(?:the|our|such)|originally|"
    r"effective\s+until|prior\s+ratio|"
    r"(?:changed|adjusted|increased|reduced|split|modified|revised)\s+(?:[^.;\n]{0,75}\s+)?from|"
    r"(?:change|adjustment|modification|revision)\s+(?:in|to|of)\s+(?:[^.;\n]{0,75}\s+)?from)\b",
    re.IGNORECASE,
)
_CURRENT_TRANSITION_RE = re.compile(
    r"\b(?:following|thereafter|currently|presently|since|as\s+of\s+the\s+date)\b"
    r"|,\s+(?:and\s+)?(?:effective|subsequent\s+to)\b"
    r"|\bto\s+(?:(?:a|the)\s+(?:new\s+|current\s+)?ratio\s+of\s+)?$",
    re.IGNORECASE,
)
_SENTENCE_BREAK_RE = re.compile(
    r"(?<!\bJan)(?<!\bFeb)(?<!\bMar)(?<!\bApr)(?<!\bAug)(?<!\bSept)"
    r"(?<!\bSep)(?<!\bOct)(?<!\bNov)(?<!\bDec)(?<!\bU\.S)(?<!\bNo)"
    r"(?<!\bInc)(?<!\bLtd)(?<!\bCorp)(?<!\bS\.A)(?<!\bCo)\.\s+|;\s+|\n"
)
_DISQUALIFYING_SUFFIX_RE = re.compile(
    r"^\s*(?:%|percent\b|of\s+(?:the|our|its)\s+(?:total|issued|outstanding|voting|equity|share))",
    re.IGNORECASE,
)

_SECTION_12B_RE = re.compile(
    r"Securities\s+registered\s+(?:or\s+to\s+be\s+registered\s*,?\s+)?pursuant\s+to\s+Section\s+12\s*\(\s*b\s*\)",
    re.IGNORECASE,
)
_SECTION_12B_END_RE = re.compile(
    r"Securities\s+registered\s+(?:or\s+to\s+be\s+registered\s*,?\s+)?pursuant\s+to\s+Section\s+12\s*\(\s*g\s*\)"
    r"|Securities\s+for\s+which\s+there\s+is\s+a\s+reporting\s+obligation\s+pursuant\s+to\s+Section\s+15\s*\(\s*d\s*\)"
    r"|Indicate\s+the\s+number\s+of\s+outstanding\s+shares",
    re.IGNORECASE,
)
_DIRECT_ORDINARY_SHARE_RE = re.compile(
    r"\b(?:(?:Class|Series)\s+[A-Z0-9]+\s+)?(?:ordinary|common)\s+shares?"
    r"|\bcommon\s+stock\b"
    r"|\bNew\s+York\s+(?:Registry\s+)?Shares\b",
    re.IGNORECASE,
)
_ANY_ADR_TERM_RE = re.compile(
    r"American\s+Deposit[ao]ry|\bDeposit[ao]ry\s+(?:Share|Receipt)s?\b|\bADSs?\b|\bADRs?\b",
    re.IGNORECASE,
)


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
            return (Decimal(num) / Decimal(den)).normalize()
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
        if left is None or right is None or abs(left - right) > Decimal("1e-6"):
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
