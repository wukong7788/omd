"""Explicit PIT-safe ADR-equivalent share and EPS conversion for SEC bulk fundamentals."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, localcontext
from pathlib import Path
from typing import Any

from ._adr_conversion_dataset import (
    ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA,
    ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE,
    ADR_ADJUSTED_USD_DATASET_SCHEMA,
    ADR_ADJUSTED_USD_WRITER_PROFILE,
    validate_adr_adjusted_fundamentals_dataset,
    write_adr_adjusted_dataset,
)
from ._adr_conversion_io import (
    base_bulk_dict,
    base_usd_dict,
    clean_decimal_str,
    load_usd_translated_rows,
)
from ._adr_crosscheck import (
    SecYFinanceShareCrossCheck,
    cross_verify_dataset_with_yfinance,
    cross_verify_shares_with_yfinance,
)
from ._adr_ratio_dataset import load_adr_ratio_table
from ._adr_ratio_models import SecAdrRatioResolution, SecAdrRatioTable
from ._adr_ratio_parser import SecAdrRatioStatus
from ._bulk_zip_dataset import validate_bulk_companyfacts_dataset
from ._bulk_zip_models import SecBulkFundamentalRow
from ._fx_translation_dataset import validate_usd_translated_fundamentals_dataset
from ._fx_translation_io import load_bulk_fundamental_rows
from ._fx_translation_models import SecUsdTranslatedFundamentalRow
from .adr_metadata import SecShareBasis, convert_ordinary_shares_to_adr_equivalent

_EPS_BASIS_TOLERANCE = Decimal("0.20")
_MIN_ABS_EPS_FOR_BASIS = Decimal("0.05")
_MIN_ABS_NI_FOR_BASIS = Decimal(100_000)


def _clean_decimal(val: Decimal) -> Decimal:
    cleaned = clean_decimal_str(val)
    assert cleaned is not None
    return Decimal(cleaned)


@dataclass(frozen=True)
class SecAdrConversionOutput:
    """In-memory ADR-adjusted bulk or USD rows with explicit counts and policy provenance."""

    records: tuple[dict[str, Any], ...]
    is_usd: bool
    counts: dict[str, int]
    policy: dict[str, Any] = field(default_factory=dict)


def _detect_diluted_already_adr(
    orig_diluted: Decimal | None,
    orig_dei: Decimal | None,
    ratio: Decimal,
) -> bool:
    if orig_diluted is None or orig_dei is None or orig_diluted <= 0 or orig_dei <= 0:
        return False
    if abs(ratio - Decimal(1)) < Decimal("0.25"):
        return False
    implied_ratio = orig_dei / orig_diluted
    return abs(implied_ratio - ratio) / ratio <= _EPS_BASIS_TOLERANCE


def _detect_eps_already_adr(
    *,
    orig_eps: Decimal | None,
    orig_ni: Decimal | None,
    ref_ordinary_shares: Decimal | None,
    ratio: Decimal,
) -> bool:
    if (
        orig_eps is None
        or orig_ni is None
        or ref_ordinary_shares is None
        or ref_ordinary_shares <= 0
        or abs(orig_eps) < _MIN_ABS_EPS_FOR_BASIS
        or abs(orig_ni) < _MIN_ABS_NI_FOR_BASIS
        or abs(ratio - Decimal(1)) < Decimal("0.25")
    ):
        return False
    with localcontext() as ctx:
        ctx.prec = 34
        implied = orig_ni / orig_eps
        if implied <= 0:
            return False
        ref_adr = ref_ordinary_shares / ratio
        rel_ord = abs(implied - ref_ordinary_shares) / ref_ordinary_shares
        rel_adr = abs(implied - ref_adr) / ref_adr
        return rel_adr <= _EPS_BASIS_TOLERANCE and rel_adr < rel_ord


def _convert_share_and_eps_fields(
    *,
    orig_diluted: Decimal | None,
    orig_dei: Decimal | None,
    orig_eps: Decimal | None,
    orig_ni: Decimal | None,
    res: SecAdrRatioResolution,
) -> tuple[Decimal | None, Decimal | None, Decimal | None, SecShareBasis, dict[str, Any]]:
    prov: dict[str, Any] = {
        "adr_ratio_status": res.status,
        "lookup_mode": res.lookup_mode,
        "ratio_source": res.ratio_source,
        "source_accession": res.source_accession,
        "source_accepted_at": (
            res.source_accepted_at.isoformat() if res.source_accepted_at is not None else None
        ),
        "source_document_url": res.source_document_url,
    }

    if res.status == "NOT_APPLICABLE":
        prov["share_basis"] = SecShareBasis.ORDINARY_SHARES.value
        return orig_diluted, orig_dei, orig_eps, SecShareBasis.ORDINARY_SHARES, prov

    if res.status == SecAdrRatioStatus.DIRECT_ORDINARY.value:
        prov["ordinary_shares_per_adr"] = "1"
        prov["share_basis"] = SecShareBasis.ORDINARY_SHARES.value
        return orig_diluted, orig_dei, orig_eps, SecShareBasis.ORDINARY_SHARES, prov

    if res.status != SecAdrRatioStatus.RESOLVED.value or res.ordinary_shares_per_adr is None:
        prov["share_basis"] = SecShareBasis.UNKNOWN.value
        return None, None, None, SecShareBasis.UNKNOWN, prov

    ratio = res.ordinary_shares_per_adr
    prov["ordinary_shares_per_adr"] = clean_decimal_str(ratio)

    diluted_already_adr = _detect_diluted_already_adr(orig_diluted, orig_dei, ratio)
    if orig_diluted is None:
        diluted_adr: Decimal | None = None
    elif diluted_already_adr:
        diluted_adr = orig_diluted
        prov["diluted_shares_basis"] = "already_adr_equivalent"
    else:
        with localcontext() as ctx:
            ctx.prec = 34
            diluted_adr = _clean_decimal(
                convert_ordinary_shares_to_adr_equivalent(orig_diluted, ratio)
            )
        prov["diluted_shares_basis"] = "converted_from_ordinary"

    if orig_dei is None:
        dei_adr: Decimal | None = None
    else:
        with localcontext() as ctx:
            ctx.prec = 34
            dei_adr = _clean_decimal(convert_ordinary_shares_to_adr_equivalent(orig_dei, ratio))
        prov["dei_shares_basis"] = "converted_from_ordinary"

    ref_ordinary = orig_dei if diluted_already_adr else (orig_diluted or orig_dei)
    eps_already_adr = _detect_eps_already_adr(
        orig_eps=orig_eps,
        orig_ni=orig_ni,
        ref_ordinary_shares=ref_ordinary,
        ratio=ratio,
    )
    if orig_eps is None:
        eps_adr: Decimal | None = None
    elif eps_already_adr:
        eps_adr = orig_eps
        prov["eps_basis"] = "already_adr_equivalent"
    else:
        with localcontext() as ctx:
            ctx.prec = 34
            eps_adr = _clean_decimal(orig_eps * ratio)
        prov["eps_basis"] = "converted_from_ordinary"

    out_basis = (
        SecShareBasis.ORDINARY_SHARES
        if ratio == Decimal(1)
        else SecShareBasis.ADR_EQUIVALENT_SHARES
    )
    prov["share_basis"] = out_basis.value
    return diluted_adr, dei_adr, eps_adr, out_basis, prov


def apply_adr_ratios_to_bulk_rows(
    rows: Sequence[SecBulkFundamentalRow],
    adr_table: SecAdrRatioTable,
    *,
    replace_primary_share_columns: bool = False,
) -> SecAdrConversionOutput:
    """Convert ordinary share counts & EPS on native bulk rows without altering dollar totals."""
    if not isinstance(adr_table, SecAdrRatioTable):
        raise TypeError("adr_table must be a SecAdrRatioTable")
    if type(replace_primary_share_columns) is not bool:
        raise TypeError("replace_primary_share_columns must be a bool")

    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        res = adr_table.lookup_for_filing(
            row.cik,
            accession_number=row.accession_number,
            accepted_at=row.accepted_at,
            form=row.form,
            report_date=row.report_date,
        )
        d_adr, dei_adr, eps_adr, basis, prov = _convert_share_and_eps_fields(
            orig_diluted=row.diluted_shares,
            orig_dei=row.dei_shares_outstanding,
            orig_eps=row.eps_diluted,
            orig_ni=row.net_income,
            res=res,
        )
        rec = base_bulk_dict(row)
        rec.update(
            {
                "diluted_shares_ordinary": clean_decimal_str(row.diluted_shares),
                "dei_shares_outstanding_ordinary": clean_decimal_str(row.dei_shares_outstanding),
                "eps_diluted_ordinary": clean_decimal_str(row.eps_diluted),
                "diluted_shares_adr": clean_decimal_str(d_adr),
                "dei_shares_outstanding_adr": clean_decimal_str(dei_adr),
                "eps_diluted_adr": clean_decimal_str(eps_adr),
                "share_basis": basis.value,
                "ordinary_shares_per_adr": clean_decimal_str(res.ordinary_shares_per_adr),
                "adr_ratio_status": res.status,
                "adr_ratio_source": res.ratio_source,
                "adr_source_accession": res.source_accession,
                "adr_provenance_json": json.dumps(prov, sort_keys=True, separators=(",", ":")),
            }
        )
        if replace_primary_share_columns:
            rec["diluted_shares"] = rec["diluted_shares_adr"]
            rec["dei_shares_outstanding"] = rec["dei_shares_outstanding_adr"]
            rec["eps_diluted"] = rec["eps_diluted_adr"]
        records.append(rec)
        counts[res.status] = counts.get(res.status, 0) + 1

    return SecAdrConversionOutput(
        records=tuple(records),
        is_usd=False,
        counts=counts,
        policy={
            "replace_primary_share_columns": replace_primary_share_columns,
            "adr_table_record_count": adr_table.record_count,
            "adr_table_cik_count": len(adr_table.ciks),
        },
    )


def apply_adr_ratios_to_usd_rows(
    rows: Sequence[SecUsdTranslatedFundamentalRow],
    adr_table: SecAdrRatioTable,
    *,
    replace_primary_share_columns: bool = False,
) -> SecAdrConversionOutput:
    """Convert ordinary share counts & USD EPS on USD-translated rows without scaling totals."""
    if not isinstance(adr_table, SecAdrRatioTable):
        raise TypeError("adr_table must be a SecAdrRatioTable")
    if type(replace_primary_share_columns) is not bool:
        raise TypeError("replace_primary_share_columns must be a bool")

    records: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for row in rows:
        res = adr_table.lookup_for_filing(
            row.cik,
            accession_number=row.accession_number,
            accepted_at=row.accepted_at,
            form=row.form,
            report_date=row.report_date,
        )
        d_adr, dei_adr, eps_adr, basis, prov = _convert_share_and_eps_fields(
            orig_diluted=row.diluted_shares,
            orig_dei=row.dei_shares_outstanding,
            orig_eps=row.eps_diluted_usd,
            orig_ni=row.net_income_usd,
            res=res,
        )
        rec = base_usd_dict(row)
        rec.update(
            {
                "diluted_shares_ordinary": clean_decimal_str(row.diluted_shares),
                "dei_shares_outstanding_ordinary": clean_decimal_str(row.dei_shares_outstanding),
                "eps_diluted_usd_ordinary": clean_decimal_str(row.eps_diluted_usd),
                "diluted_shares_adr": clean_decimal_str(d_adr),
                "dei_shares_outstanding_adr": clean_decimal_str(dei_adr),
                "eps_diluted_usd_adr": clean_decimal_str(eps_adr),
                "share_basis": basis.value,
                "ordinary_shares_per_adr": clean_decimal_str(res.ordinary_shares_per_adr),
                "adr_ratio_status": res.status,
                "adr_ratio_source": res.ratio_source,
                "adr_source_accession": res.source_accession,
                "adr_provenance_json": json.dumps(prov, sort_keys=True, separators=(",", ":")),
            }
        )
        if replace_primary_share_columns:
            rec["diluted_shares"] = rec["diluted_shares_adr"]
            rec["dei_shares_outstanding"] = rec["dei_shares_outstanding_adr"]
            rec["eps_diluted_usd"] = rec["eps_diluted_usd_adr"]
        records.append(rec)
        counts[res.status] = counts.get(res.status, 0) + 1

    return SecAdrConversionOutput(
        records=tuple(records),
        is_usd=True,
        counts=counts,
        policy={
            "replace_primary_share_columns": replace_primary_share_columns,
            "adr_table_record_count": adr_table.record_count,
            "adr_table_cik_count": len(adr_table.ciks),
        },
    )


def _resolve_adr_table(adr_ratios: SecAdrRatioTable | str | Path) -> SecAdrRatioTable:
    if isinstance(adr_ratios, SecAdrRatioTable):
        return adr_ratios
    if isinstance(adr_ratios, (str, Path)):
        return load_adr_ratio_table(adr_ratios)
    raise TypeError("adr_ratios must be a SecAdrRatioTable, directory path, or parquet file path")


def build_adr_adjusted_fundamentals_dataset(
    dataset_dir: str | Path,
    output_dir: str | Path,
    *,
    adr_ratios: SecAdrRatioTable | str | Path,
    replace_primary_share_columns: bool = False,
) -> dict[str, Any]:
    """Apply PIT ADR ratios to a validated native or USD bulk dataset and write Parquet."""
    src_dir = Path(dataset_dir)
    manifest_path = src_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError("source dataset manifest.json missing")
    src_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    schema_id = src_manifest.get("dataset_schema") if isinstance(src_manifest, dict) else None
    table = _resolve_adr_table(adr_ratios)

    if schema_id == "sec-bulk-fundamentals-usd-v1":
        validated = validate_usd_translated_fundamentals_dataset(src_dir)
        rows_usd = load_usd_translated_rows(src_dir / "fundamentals_usd.parquet")
        converted = apply_adr_ratios_to_usd_rows(
            rows_usd, table, replace_primary_share_columns=replace_primary_share_columns
        )
        source_lineage = {
            "source_dataset_schema": validated["dataset_schema"],
            "source_table_sha256": validated["files"]["fundamentals_usd.parquet"]["sha256"],
        }
    elif schema_id == "sec-bulk-companyfacts-v1":
        validated = validate_bulk_companyfacts_dataset(src_dir)
        rows_nat = load_bulk_fundamental_rows(src_dir / "fundamentals.parquet")
        converted = apply_adr_ratios_to_bulk_rows(
            rows_nat, table, replace_primary_share_columns=replace_primary_share_columns
        )
        source_lineage = {
            "source_dataset_schema": validated["dataset_schema"],
            "source_table_sha256": validated["files"]["fundamentals.parquet"]["sha256"],
        }
    else:
        raise ValueError(f"unsupported source dataset_schema for ADR conversion: {schema_id!r}")

    policy = {**converted.policy, **source_lineage}
    write_adr_adjusted_dataset(
        output_dir,
        list(converted.records),
        is_usd=converted.is_usd,
        policy=policy,
        status_counts=converted.counts,
    )
    return validate_adr_adjusted_fundamentals_dataset(output_dir)


__all__ = [
    "ADR_ADJUSTED_FUNDAMENTALS_DATASET_SCHEMA",
    "ADR_ADJUSTED_FUNDAMENTALS_WRITER_PROFILE",
    "ADR_ADJUSTED_USD_DATASET_SCHEMA",
    "ADR_ADJUSTED_USD_WRITER_PROFILE",
    "SecAdrConversionOutput",
    "SecYFinanceShareCrossCheck",
    "apply_adr_ratios_to_bulk_rows",
    "apply_adr_ratios_to_usd_rows",
    "build_adr_adjusted_fundamentals_dataset",
    "cross_verify_dataset_with_yfinance",
    "cross_verify_shares_with_yfinance",
    "load_usd_translated_rows",
    "validate_adr_adjusted_fundamentals_dataset",
]
