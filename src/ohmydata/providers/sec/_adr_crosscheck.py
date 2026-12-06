"""Non-PIT multi-source diagnostic cross-verification against yfinance sharesOutstanding."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from ._adr_ratio_models import SecAdrRatioTable
from ._bulk_zip_models import SecBulkFundamentalRow
from ._companyfacts_models import normalize_sec_cik
from ._fx_translation_models import SecUsdTranslatedFundamentalRow

_SCALE_SUSPECT_RATIO = Decimal(500)
_DIVERGENCE_THRESHOLD = Decimal(2)


@dataclass(frozen=True)
class SecYFinanceShareCrossCheck:
    """Diagnostic comparison between SEC filing shares and current yfinance sharesOutstanding.

    NOTE: ``yfinance`` ``sharesOutstanding`` is a live point-in-time-unbounded snapshot,
    not historical PIT data. Use this check strictly for diagnostics (for example catching
    1000x ordinary-share scaling errors such as PAGS or flagging unresolved ADR ratios),
    never to silently fabricate PIT ratios or rewrite historical SEC filings.
    """

    cik: str
    symbol: str | None
    status: str
    sec_ordinary_shares: Decimal | None
    sec_adr_shares: Decimal | None
    ordinary_shares_per_adr: Decimal | None
    adr_ratio_status: str
    yf_shares_outstanding: Decimal | None
    sec_to_yf_ratio: Decimal | None
    implied_shares_per_yf: Decimal | None
    is_1000x_scale_suspect: bool
    note: str


def _opt_pos_decimal(raw: Any) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() and raw > 0 else None
    if isinstance(raw, int):
        return Decimal(raw) if raw > 0 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0:
            return None
        return Decimal(str(raw))
    if isinstance(raw, str) and raw.strip():
        try:
            d = Decimal(raw.strip())
            return d if d.is_finite() and d > 0 else None
        except InvalidOperation:
            return None
    return None


def _extract_yf_shares(yf_source: Any) -> Decimal | None:
    if yf_source is None:
        return None
    if isinstance(yf_source, (int, float, Decimal, str)):
        return _opt_pos_decimal(yf_source)
    valuation = getattr(yf_source, "valuation", None)
    if valuation is not None:
        return _opt_pos_decimal(getattr(valuation, "shares_outstanding", None))
    return _opt_pos_decimal(getattr(yf_source, "shares_outstanding", None))


def cross_verify_shares_with_yfinance(
    *,
    cik: str,
    symbol: str | None,
    sec_ordinary_shares: Decimal | float | None,
    ordinary_shares_per_adr: Decimal | None,
    adr_ratio_status: str,
    yf_shares_outstanding: Any,
) -> SecYFinanceShareCrossCheck:
    """Compare one issuer's latest SEC shares against current yfinance ``sharesOutstanding``."""
    norm_cik = normalize_sec_cik(cik)
    norm_sym = symbol.strip().upper() if isinstance(symbol, str) and symbol.strip() else None
    sec_ord = _opt_pos_decimal(sec_ordinary_shares)
    yf_shares = _extract_yf_shares(yf_shares_outstanding)
    ratio = _opt_pos_decimal(ordinary_shares_per_adr)

    sec_adr: Decimal | None = None
    if sec_ord is not None and ratio is not None:
        sec_adr = sec_ord / ratio

    if sec_ord is None:
        return SecYFinanceShareCrossCheck(
            cik=norm_cik,
            symbol=norm_sym,
            status="MISSING_SEC_SHARES",
            sec_ordinary_shares=None,
            sec_adr_shares=None,
            ordinary_shares_per_adr=ratio,
            adr_ratio_status=adr_ratio_status,
            yf_shares_outstanding=yf_shares,
            sec_to_yf_ratio=None,
            implied_shares_per_yf=None,
            is_1000x_scale_suspect=False,
            note="SEC share count is missing",
        )

    if yf_shares is None:
        return SecYFinanceShareCrossCheck(
            cik=norm_cik,
            symbol=norm_sym,
            status="MISSING_YFINANCE_SHARES",
            sec_ordinary_shares=sec_ord,
            sec_adr_shares=sec_adr,
            ordinary_shares_per_adr=ratio,
            adr_ratio_status=adr_ratio_status,
            yf_shares_outstanding=None,
            sec_to_yf_ratio=None,
            implied_shares_per_yf=None,
            is_1000x_scale_suspect=False,
            note="yfinance sharesOutstanding unavailable",
        )

    implied = sec_ord / yf_shares
    compared = sec_adr if sec_adr is not None else sec_ord
    sec_to_yf = compared / yf_shares
    fold = sec_to_yf if sec_to_yf >= 1 else Decimal(1) / sec_to_yf
    is_1000x = fold >= _SCALE_SUSPECT_RATIO

    if is_1000x:
        return SecYFinanceShareCrossCheck(
            cik=norm_cik,
            symbol=norm_sym,
            status="SCALE_MISMATCH_VS_YFINANCE",
            sec_ordinary_shares=sec_ord,
            sec_adr_shares=sec_adr,
            ordinary_shares_per_adr=ratio,
            adr_ratio_status=adr_ratio_status,
            yf_shares_outstanding=yf_shares,
            sec_to_yf_ratio=sec_to_yf,
            implied_shares_per_yf=implied,
            is_1000x_scale_suspect=True,
            note=(
                "Diagnostic alert: SEC shares diverge >=500x from current yfinance sharesOutstanding "
                "(likely 1000x SEC scaling error or unscaled ADR)"
            ),
        )

    if sec_adr is None:
        if fold >= _DIVERGENCE_THRESHOLD:
            return SecYFinanceShareCrossCheck(
                cik=norm_cik,
                symbol=norm_sym,
                status="UNRESOLVED_ADR_RATIO_VS_YFINANCE",
                sec_ordinary_shares=sec_ord,
                sec_adr_shares=None,
                ordinary_shares_per_adr=None,
                adr_ratio_status=adr_ratio_status,
                yf_shares_outstanding=yf_shares,
                sec_to_yf_ratio=sec_to_yf,
                implied_shares_per_yf=implied,
                is_1000x_scale_suspect=False,
                note=(
                    "Diagnostic hint: SEC ADR ratio is unresolved; current yfinance shares suggest "
                    "non-1:1 ADS scaling (do not use yfinance as PIT ratio)"
                ),
            )
        return SecYFinanceShareCrossCheck(
            cik=norm_cik,
            symbol=norm_sym,
            status="CORROBORATED",
            sec_ordinary_shares=sec_ord,
            sec_adr_shares=None,
            ordinary_shares_per_adr=None,
            adr_ratio_status=adr_ratio_status,
            yf_shares_outstanding=yf_shares,
            sec_to_yf_ratio=sec_to_yf,
            implied_shares_per_yf=implied,
            is_1000x_scale_suspect=False,
            note="SEC shares align within 2x of current yfinance sharesOutstanding",
        )

    if fold >= _DIVERGENCE_THRESHOLD:
        return SecYFinanceShareCrossCheck(
            cik=norm_cik,
            symbol=norm_sym,
            status="ADR_SHARES_DIVERGE_FROM_YFINANCE",
            sec_ordinary_shares=sec_ord,
            sec_adr_shares=sec_adr,
            ordinary_shares_per_adr=ratio,
            adr_ratio_status=adr_ratio_status,
            yf_shares_outstanding=yf_shares,
            sec_to_yf_ratio=sec_to_yf,
            implied_shares_per_yf=implied,
            is_1000x_scale_suspect=False,
            note=(
                "Diagnostic warning: SEC ADR-equivalent shares diverge >=2x from current yfinance "
                "sharesOutstanding (verify split or ADR ratio change after filing)"
            ),
        )

    return SecYFinanceShareCrossCheck(
        cik=norm_cik,
        symbol=norm_sym,
        status="CORROBORATED",
        sec_ordinary_shares=sec_ord,
        sec_adr_shares=sec_adr,
        ordinary_shares_per_adr=ratio,
        adr_ratio_status=adr_ratio_status,
        yf_shares_outstanding=yf_shares,
        sec_to_yf_ratio=sec_to_yf,
        implied_shares_per_yf=implied,
        is_1000x_scale_suspect=False,
        note="SEC ADR-equivalent shares corroborated by current yfinance sharesOutstanding",
    )


def cross_verify_dataset_with_yfinance(
    rows: Sequence[SecBulkFundamentalRow | SecUsdTranslatedFundamentalRow],
    adr_table: SecAdrRatioTable,
    yf_fundamentals: Any,
) -> tuple[SecYFinanceShareCrossCheck, ...]:
    """Run non-PIT diagnostic share cross-verification on the latest row of each CIK."""
    records_map: Mapping[str, Any]
    if hasattr(yf_fundamentals, "records") and isinstance(yf_fundamentals.records, Mapping):
        records_map = yf_fundamentals.records
    elif isinstance(yf_fundamentals, Mapping):
        records_map = yf_fundamentals
    else:
        raise TypeError("yf_fundamentals must be a YFinanceFundamentalsResult or symbol mapping")

    latest_by_cik: dict[str, SecBulkFundamentalRow | SecUsdTranslatedFundamentalRow] = {}
    for row in rows:
        share = row.diluted_shares if row.diluted_shares is not None else row.dei_shares_outstanding
        if share is None:
            continue
        prev = latest_by_cik.get(row.cik)
        if prev is None or (row.accepted_at, row.period_end, row.accession_number) > (
            prev.accepted_at,
            prev.period_end,
            prev.accession_number,
        ):
            latest_by_cik[row.cik] = row

    results: list[SecYFinanceShareCrossCheck] = []
    for cik in sorted(latest_by_cik):
        row = latest_by_cik[cik]
        sym = row.symbols[0] if row.symbols else None
        yf_entry = records_map.get(sym) if sym else None
        if yf_entry is None and row.symbols:
            for candidate_sym in row.symbols:
                if candidate_sym in records_map:
                    sym = candidate_sym
                    yf_entry = records_map[candidate_sym]
                    break
        res = adr_table.lookup_for_filing(
            row.cik,
            accession_number=row.accession_number,
            accepted_at=row.accepted_at,
            form=row.form,
            report_date=row.report_date,
        )
        share = row.diluted_shares if row.diluted_shares is not None else row.dei_shares_outstanding
        results.append(
            cross_verify_shares_with_yfinance(
                cik=row.cik,
                symbol=sym,
                sec_ordinary_shares=share,
                ordinary_shares_per_adr=res.ordinary_shares_per_adr,
                adr_ratio_status=res.status,
                yf_shares_outstanding=yf_entry,
            )
        )
    return tuple(results)


__all__ = [
    "SecYFinanceShareCrossCheck",
    "cross_verify_dataset_with_yfinance",
    "cross_verify_shares_with_yfinance",
]
