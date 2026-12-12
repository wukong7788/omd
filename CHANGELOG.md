# Changelog

## 0.12.0 — 2026-12-12

### Added

- Add SEC DERA Form 3/4/5 insider transactions (`2006q1+`) and Form 13F
  institutional holdings (`2013q2+`) bulk ZIP ingestion under
  `ohmydata.providers.sec` (`form4` / `form13f` modules, documented in
  `docs/providers/sec-dera-form4-form13f.md`):
  - `Form4Quarter`, `SecForm4QuarterRequest`, `extract_form4_from_zip_bytes`,
    `SecForm4Batch`, `parse_rptowner_relationship`, and six normalized Parquet
    tables (`sec-form4-insider-v1`: `submissions`, `reporting_owners`,
    `nonderiv_transactions`, `nonderiv_holdings`, `deriv_transactions`,
    `deriv_holdings`) handling `RPTOWNER_RELATIONSHIP` missing-comma concatenations,
    optional `AFF10B5ONE` (`2023+`), `EXCERCISE_DATE` column spelling,
    unpadded CIKs, and null-preserving missing prices/quantities.
  - `Form13fPeriod`, `SecForm13fPeriodRequest`, `extract_form13f_from_zip_bytes`,
    `SecForm13fBatch`, `classify_form13f_value_unit`, and three normalized
    Parquet tables (`sec-form13f-holdings-v1`: `submissions`, `holdings`,
    `other_managers`) covering both `2013q2..2023q4` quarterly ZIPs and `2024+`
    filing-window archives (`01jan2024-29feb2024` onward), `RESTATEMENT` vs
    `NEW HOLDINGS`, `13F-NT` notices, and explicit `FILING_DATE >= 2023-01-03`
    `VALUE` unit tagging (`USD_THOUSANDS` vs `USD_DOLLARS`, without silent
    rescaling).
  - Shared bounded ZIP/TSV safety and replay primitives (`_dera_common`,
    `_dera_parse`, `_dera_parquet`, `_dera_catalog`) with HTTP `404`-only
    fallback across `/files/structureddata/` and
    `/files/datastandardsinnovation/`, `BulkZipSecurityError`/`BulkZipBombError`
    guards, `SnapshotStore` immutable replay (`--offline`), date-only PIT
    availability metadata (`accepted_at = null`, rejecting
    `accepted-at-plus-lag`), and explicit `SYNCED`/`EMPTY`/`MISSING`/
    `TRANSIENT_FAILURE`/`PERMANENT_FAILURE` outcomes.
  - Batch CLI subcommands `omd sec form4 {plan,fetch,build,sync,validate}` and
    `omd sec form13f {plan,fetch,build,sync,validate}` supporting `--config`,
    `--user-agent-file`/`--user-agent-stdin`, `--ciks`/`--universe-ciks`,
    `--max-rps`, `--empty-policy`, and output limits.
- Update `docs/providers/data-quality-pitfalls.md` and `README.md` with SEC
  DERA Form 4 and Form 13F schemas, PIT rules, and `2023-01-03` unit switch
  guidance, plus plan record `docs/plans/sec-dera-form4-form13f-v1.md`.

### Changed

- Extract shared SEC CLI YAML/JSON/TOML configuration loader into
  `ohmydata.providers.sec._cli_config` to keep `cli.py` modular alongside the
  new DERA commands without altering existing `omd sec nport` or
  `omd sec financials` behavior.

## 0.11.0 — 2026-12-10

### Added

- Add zero-extra stdlib Massive (formerly Polygon.io) US equity/ETF market data
  provider (`ohmydata.providers.massive`, documented in
  `docs/providers/massive.md`):
  - `MassiveClient`, `MASSIVE_CAPABILITIES`, `FREE_TIER_RATE_LIMIT`
    (`MassiveRateLimitPolicy(max_requests=5, window_seconds=61.0)` via
    thread-safe `SlidingWindowRateLimiter`), `fetch_daily_bars`,
    `fetch_grouped_daily_bars`, `fetch_dividends`, and `fetch_splits` with
    explicit `Authorization: Bearer` injection, HTTPS same-host redirect and
    `next_url` cycle/origin guards, `Retry-After`-aware `RetryPolicy`, secret
    redaction, and `FetchProvenance` receipts.
  - Explicit `MassiveAdjustmentMode` (`UNADJUSTED`, `SPLIT_ADJUSTED`,
    `TOTAL_RETURN`), `MassiveBatchPolicy` (`STRICT`, `ALLOW_PARTIAL`), and
    `MassiveEmptyPolicy`, plus public CRSP/Yahoo-style backward dividend
    adjustment helper `compute_backward_adj_close` (summing same-ex-date
    distributions, preserving native `float` volumes, and parsing `/v2/aggs`
    timestamps as UTC calendar dates so `02:00 UTC` delayed sessions align to
    the US trading date).
- Add parallel OpenWrt Docker / server Scheme-A Massive sync deployment under
  `deploy/r10a0/` (`sync_massive.py`, `stitching.py`, `local_delivery.py`,
  `run-openwrt-massive.sh`, `.env.massive.example`, updated `Dockerfile` and
  `deploy/r10a0/README.md`) supporting atomic local directory publication
  (`LocalPublisher`, `PUBLISH_MODE=local`) or isolated R2 (`MassiveR2`),
  overlap parity gates, post-baseline split retro-scaling, full-curve
  `adj_close` recomputation, and `[Massive试验]` Feishu notifications without
  altering existing `yfinance` defaults.

## 0.10.2 — 2026-12-07

### Added

- Add `SnapshotStore.list_snapshots`, `latest_snapshot`, and `replay_latest`
  (`ohmydata.core.snapshot`) for deterministic, manifest/observation-ledger and
  SHA-256 validated lookup and bounded replay by `RequestSpec`.
- Add verified local snapshot replay and pure offline re-parsing to SEC ADR
  ratio extraction (`fetch_sec_adr_ratios_from_submissions_zip`,
  `build_adr_ratios_dataset`, `omd sec financials fetch-adr-ratios`):
  - On `--cache-dir` miss, `--snapshot-dir` / `snapshot_store` replays the
    deterministic latest validated snapshot by default (`replay_snapshots=True`,
    opt out via `--no-replay-snapshots` / `replay_snapshots=False`), mapping
    `sec-filing-document-bytes-v1` to `cover_only=False` and
    `sec-filing-cover-prefix-bytes-v1` to `cover_only=True` with `0.10.1`
    fail-closed unresolved-cover protection, zero HTTP/rate-limiter usage, no
    redundant snapshot observation writes, and automatic `--cache-dir` refresh
    under `ADR_RATIO_PARSER_VERSION`.
  - Support `--offline` / `offline=True` (no `--user-agent` or network
    required), falling back to `FETCH_FAILED` (`MissingSnapshot`) when a local
    snapshot is absent while still propagating `SnapshotIntegrityError`
    fail-closed on tampered, oversized, or unsupported snapshots.

## 0.10.1 — 2026-12-06

### Fixed

- Fix SEC Form `20-F` `DIRECT_ORDINARY` (`1:1`) detection in `_adr_ratio_parser`:
  match standard `"Securities registered or to be registered pursuant to Section 12(b)"`
  (and `12 (b)` spacing variants), bound the Section 12(b) table segment before Section 12(g) /
  15(d) / outstanding-share checkboxes so Table of Contents `"American Depositary Shares Not
  applicable"` or terminated historical ADR notes no longer suppress legitimate direct ordinary /
  `New York [Registry] Shares` listings (`ASML`, `SPOT`, `STM`, `CHKP`, `DOX`, `ICLR`, `PHG`,
  `PAGS`), and recognize `"American Depository"` (`o`) alongside `"Depositary"`.
- Expand deterministic `20-F` ADS ratio extraction for real FPI phrasings including
  `"shares of the registrant's Common Stock"` (`TM` `10:1`), trailing `"representing <N> ...
  shares each"` / `"evidenced by ..., and represent <N> shares each"` (`DEO` `4:1`, `TS` `2:1`),
  and parenthetical alias clauses (`PBR` `2:1`), plus `"change/adjustment ... ratio from <old>
  to <new>"` historical transition isolation (`TCOM` `1:1`, `EDU` `10:1`, `HIMX` `2:1`, `TAL`
  `1/3`), while continuing to leave CPO-to-ordinary-share hybrids (`CX`) `UNKNOWN` rather than
  applying an unsafe multiplier.
- Harden SEC HTTP / ADR document fetching (`SecHttpClient`, `_adr_ratio_fetch`): classify
  `http.client.HTTPException` (including `IncompleteRead`) as transient for retries, stream chunked
  and ranged oversized (`> 64 MiB`) `20-F` covers up to `16 MiB` (`sec-filing-cover-prefix-bytes-v1`)
  to resolve mega-bank cover ratios (`HSBC` `0001089113-25-000040`) without disabling DoS bounds or
  silently downgrading unresolved oversize filings, and version `--cache-dir` entries with
  `ADR_RATIO_PARSER_VERSION` (`sec-adr-ratio-parser-v2`) so upgrades automatically re-evaluate stale
  cached filings.

## 0.10.0 — 2026-12-05

### Added

- Add auditable, free, PIT-safe SEC Form `20-F` / `40-F` ADR ratio extraction
  and dataset persistence in `ohmydata.providers.sec`:
  - `parse_sec_adr_ratio_from_document` / `extract_clean_filing_text`
    (`SecAdrRatioStatus`: `RESOLVED`, `DIRECT_ORDINARY`, `AMBIGUOUS`, `UNKNOWN`,
    `FETCH_FAILED`) parsing Section 12(b) cover tables and body text while
    isolating historical pre-split clauses and rejecting preferred-interest /
    percentage false positives.
  - `fetch_sec_adr_ratios_from_submissions_zip`, `build_adr_ratios_dataset`,
    `write_adr_ratios_dataset`, `validate_adr_ratios_dataset`,
    `load_adr_ratio_table`, `SecAdrRatioRecord`, `SecAdrRatioTable`
    (`sec-adr-ratios-v1` Parquet + manifest with `SecRateLimiter`,
    `SecHttpClient` retries, optional atomic resume cache `--cache-dir`,
    optional `SnapshotStore`, and complete per-CIK/per-filing coverage &
    failure outcomes).
- Add explicit PIT-safe ADR-equivalent share and EPS conversion in
  `ohmydata.providers.sec.adr_conversion` (`apply_adr_ratios_to_bulk_rows`,
  `apply_adr_ratios_to_usd_rows`, `build_adr_adjusted_fundamentals_dataset`,
  `validate_adr_adjusted_fundamentals_dataset`, schemas
  `sec-bulk-fundamentals-adr-v1` and `sec-bulk-fundamentals-usd-adr-v1`), plus
  optional `adr_output_dir` / `adr_ratios` / `replace_primary_share_columns`
  parameters on `build_bulk_companyfacts_dataset` and CLI commands
  `omd sec financials fetch-adr-ratios`, `omd sec financials apply-adr-ratios`,
  and `--adr-output` / `--adr-ratios` / `--replace-primary-share-columns` on
  `bulk-project` and `translate-usd`. Conversions scale only share counts and
  ordinary-basis EPS, never altering company-level dollar totals, and retain
  native `*_ordinary` values alongside `*_adr` columns and provenance.
- Add non-PIT diagnostic helper `cross_verify_shares_with_yfinance` /
  `cross_verify_dataset_with_yfinance` (`SecYFinanceShareCrossCheck`) to
  corroborate current `20-F` ADR ratios and flag `1000x` SEC scaling defects
  (such as `PAGS`) without mutating PIT ratios.

### Changed

- Tighten `ohmydata.tools.fundamental_qc` (`detect_shares_eps_mismatch`,
  `run_fundamental_qc`) default `max_plausible_shares` from `1e13` to `1e12`
  and add tiered `uncorroborated_shares_threshold=2e11` (blocking
  uncorroborated `> 2e11` share counts such as `PAGS` `3.3e11` and `BAK`
  `7.96e11` as `IMPLAUSIBLE_SHARE_COUNT` `ERROR` while emitting `WARNING` when
  corroborated by `net_income / eps_diluted`).
- Permit `SecHttpClient.open(..., accept="text/plain")` for legacy `.txt` SEC
  filings while preserving strict allowlists on `text/html`, `xml`, `zip`, and
  `json`.

### Fixed

- Reject uncorroborated `>= 500x` PIT share-count jumps exceeding `2e11` shares
  (and uncorroborated `> 1e12` counts) to `None` with `ERROR`-severity
  `DILUTED_SHARES_REJECTED` / `DEI_SHARES_REJECTED` flags in SEC bulk ZIP
  adjudication (`_bulk_zip_shares`), and prevent `> 2e11` unverified `ERROR`
  share rows (`LU` `1.36T`, `BAK` `7.96e11`, `PAGS` `3.3e11`) from polluting
  subsequent causal PIT share baselines.
- Fix `SecAdrRatioTable.lookup_for_filing` so `20-F/A` amendments without
  repeated ratio disclosures inherit same-period base `20-F` ratios across both
  exact-accession and subsequent causal `prior_pit_filing` lookups.

## 0.9.0 — 2026-12-05

### Added

- Add consumer-agnostic, offline Polars/Pandas fundamental quality control module
  `ohmydata.tools.fundamental_qc` (re-exported from `ohmydata.tools`):
  `FundamentalQcReport`, `FundamentalQualityCategory`,
  `detect_gross_profit_identity_violations`, `detect_shares_eps_mismatch`,
  `detect_cross_period_scale_jumps`, and `run_fundamental_qc`, emitting
  structured `QualityFinding` records across native SEC bulk columns and
  `*_usd` translated columns.
- Record structured provenance and audit flags inside `SecBulkFundamentalRow.source_tags_json`
  (`quality_flags`, `revenue.selection_reason`, `revenue.bypassed_candidates`,
  `rejected_diluted_shares`, and `rejected_dei_common_shares_outstanding`)
  while preserving `fundamentals.parquet` and `fundamentals_usd.parquet`
  schemas (`sec-bulk-companyfacts-v1`) and clean-row output unchanged.

### Fixed

- Fix SEC `bulk-project` revenue concept selection (`select_metric_fact` /
  `select_revenue_fact_with_evidence`) to prefer same-filing, same-currency
  candidate aliases matching `cost_of_revenue + gross_profit` within 1%
  (avoiding false `0` or partial sub-item truncation such as `FLS` and `TDC`)
  and non-zero positive aliases over false `0`, while flagging unresolvable
  `>= 100x` scale conflicts or `revenue << gross_profit` (`MKSI`) as
  `REVENUE_IDENTITY_CONFLICT` without silently altering native values.
- Add PIT-safe share-count and DEI shares outstanding cross-validation
  (`adjudicate_row_shares`) across `diluted_shares`, `dei_shares_outstanding`,
  same-filing `net_income / eps_diluted`, and strictly prior
  `accepted_at < filing.accepted_at` PIT baselines, rejecting `<= 0` /
  `> 1e13` / scale-falsified outliers (`AXP`, `NAV`, `BTI`, `AJG`, `EIX`) to
  `None` across both `FY` and `Q4_DERIVED` rows while preserving legitimate
  pre-spinoff small share counts (`FOX` / `VTRS`).

## 0.8.2 — 2026-12-05

### Added

- Add typed yfinance snapshot dataset and manifest v1/v2 contracts in
  `ohmydata.providers.yfinance` (`R10A0_SNAPSHOT_DATASET`,
  `US_DUAL_SNAPSHOT_DATASET`, `YFinanceSnapshotDatasetSpec`,
  `YFinanceSnapshotFileSpec`, `YFinanceSnapshotManifest`,
  `get_yfinance_snapshot_dataset`, `parse_yfinance_snapshot_manifest`, and
  `validate_yfinance_snapshot_coverage`), supporting per-symbol effective
  start dates (`symbol_start_dates`) and `symbol_rows` verification for
  late-listed ETFs such as `DBMF` (`2019-05-08`).
- Add `YFinanceDailyBarsResult.symbol_row_counts()` and
  `symbol_date_ranges()` read-only helpers, `US_DUAL_UNIVERSE` (16 ETFs:
  `r10a0` + `DBMF`, `PDBC`, `BIL`) in `ohmydata.tools.universes`, and
  `reject_unexpected_sessions` / `unexpected_sessions` in
  `validate_yfinance_daily_bar_coverage`.
- Parameterize `deploy/r10a0` OpenWrt publisher for multi-dataset R2 delivery
  (`OMD_DATASET=us_dual` -> `omd/yfinance/us_dual`, `schema_version=2`,
  `OMD US_DUAL` Feishu notifications, cross-prefix isolation guard, and
  staggered pre-`11:20` BJT scheduling) while keeping `omd/yfinance/r10a0`
  (`schema_version=1`) unchanged.

## 0.8.1 — 2026-11-29

### Fixed

- Fail closed in `resolve_quarterly_fy_fp` when `_resolve_filing_periods`
  leaves a quarterly filing unresolved (`accn_period is None`) and its facts
  disagree on `fp` or `fy`, instead of falling back to the first fact in tag
  order.

## 0.8.0 — 2026-11-29

### Added

- Add 5 fundamental concepts (`SEC_MULTI_TAXONOMY_CONCEPTS_VERSION = "sec-multi-taxonomy-fundamentals-v2"`)
  and corresponding columns across `SecBulkFundamentalRow`, `fundamentals.parquet`,
  `SecUsdTranslatedFundamentalRow`, and `fundamentals_usd.parquet`:
  `cost_of_revenue(_usd)`, `rnd(_usd)`, `sbc(_usd)`,
  `amortization_of_intangibles(_usd)` (excluding forward-looking amortization schedule
  tags), and balance-sheet instant `cash_and_equivalents(_usd)` (preferring
  `CashCashEquivalentsAndShortTermInvestments` under US-GAAP, including short-term
  investments when reported under that concept, before `CashAndCashEquivalentsAtCarryingValue`
  and `Cash`).
- Add deterministic 10-Q `Q2` (`Q2_6M_YTD - Q1_3M`) and `Q3` (`Q3_9M_YTD - Q2_6M_YTD`)
  single-quarter derivation across all `_ADDITIVE_FLOW_METRICS` into `period_kind="Q"`
  rows while keeping direct `60-120` day values as strict priority and enforcing
  non-amendment cohorts, identical `(namespace, tag, unit, fiscal_year, period_start)`,
  matching currency, `curr.accepted_at >= prev.accepted_at`, `60-120` day end-date
  spacing, exact `Decimal` arithmetic, and `source_tags_json` lineage.
- Derive missing `gross_profit` as `exact_sum((revenue, cost_of_revenue.copy_negate()))`
  with same-currency enforcement and `source_tags_json` lineage across direct
  `_build_fundamental_row`, 10-Q `Q2`/`Q3` YTD-derived rows, and `Q4_DERIVED` rows.

### Changed

- Translate new flow metrics (`cost_of_revenue`, `rnd`, `sbc`,
  `amortization_of_intangibles`) via flow FX (`PERIOD_AVERAGE` when external FX is
  used) and `cash_and_equivalents` via balance-sheet spot FX (`PERIOD_END_SPOT`).
- Preserve `sec-bulk-companyfacts-v1` and `sec-bulk-fundamentals-usd-v1` dataset
  schema identifiers and accept both 29-column legacy `v1` and extended `v1` Parquet
  schemas in `validate_bulk_companyfacts_dataset`, `load_bulk_fundamental_rows`, and
  `validate_usd_translated_fundamentals_dataset`.
- Split SEC bulk concept maps, YTD/Q4/gross-profit derivation, and auto-FX window
  resolution into `_bulk_zip_concepts.py`, `_bulk_zip_derive.py`, and
  `_fx_translation_auto.py` while preserving all existing public and internal imports.

## 0.7.0 — 2026-11-27

### Added

- Add native lazy and eager Polars local readers for Sharadar datasets
  (`scan_local_bars_pl`, `read_local_bars_pl`, `scan_local_actions_pl`,
  `read_local_actions_pl` in `ohmydata.providers.sharadar`) under
  `ohmydata[polars]`, supporting CSV/Parquet predicate pushdown, explicit
  numeric/string `schema_overrides`, strict date parsing, and literal
  `"NA"`/`"NAN"`/`"NULL"` ticker preservation.
- Add native Polars `DataFrame` support across `ohmydata.tools.eod_qc`
  (`run_eod_qc`, `detect_*`, and dual-DataFrame `apply_corrections` preserving
  the caller's `polars.DataFrame` or `pandas.DataFrame` type).
- Add `SharadarTruncatedDownloadError` (subclass of `SharadarError` and
  `TransientProviderError`), `DEFAULT_MAX_EXTRACTED_BYTES` (4 GiB), and
  `SharadarBulkTableRequest` parameters `overwrite: bool = False` and
  `max_extracted_bytes`.

### Changed

- Rewrite `ohmydata.tools.eod_qc` internal detectors on Polars
  (`ohmydata[polars]` — `polars` and `pyarrow` — is now required for both
  Polars and Pandas callers).
- Default `SharadarBulkTableRequest.overwrite` to `False` (raising
  `FileExistsError` rather than silently overwriting existing local CSV/ZIP
  files); callers refreshing files in-place must pass `overwrite=True`.
- Update `YFinanceClient.fetch_daily_bars` to pass `"keepna": True` (and
  record `"keepna": True` in `provenance.effective_parameters`), retry
  transient transport errors (`TimeoutError`, `ConnectionError`, `OSError`) on
  both batch and `PER_SYMBOL` recovery paths, and propagate batch download
  exceptions when `repair_policy=NONE` instead of collapsing them to an empty
  frame.
- Fail fast with `ValueError` in `build_bulk_companyfacts_dataset` when
  non-default USD translation kwargs are supplied without `usd_output_dir`,
  and distinguish auto-FX progress messaging from offline runs in
  `omd sec financials bulk-project`.
- Extract `write_fx_rate_table` into `src/ohmydata/providers/sec/_fx_rates_io.py`
  (preserving all public imports) and record actual fetched observation sources
  in `policy["fx_auto_fetch_source"]` instead of hardcoding `frankfurter_ecb`.

### Fixed

- Preserve literal `"NA"`, `"NAN"`, `"NULL"`, and `"N/A"` tickers in Pandas
  Sharadar CSV readers (`keep_default_na=False, na_values=[""]`), fix
  >100-row Polars CSV integer-to-float / late `"NA"` schema inference errors,
  and strip UTF-8 BOM in Sharadar provenance CSV headers.
- Harden `SharadarClient` to require `https://` `base_url`, reject non-HTTPS
  and cross-host `api_key`-leaking redirects, redact and retry
  `http.client.HTTPException` / truncated downloads, bound `fetch_status` reads
  to 64 KiB, classify `>= 400` status responses, and set
  `available=(status_code == 200)`.
- Support `YYYYMMDD` and `YYYY/MM/DD` date formats in `eod_qc` date parsing
  (preventing silent row drops and false `PASSED` verdicts), handle null
  `close` on overnight-gap split candidates without `TypeError`, guard Polars
  `NaN`/`inf` split ratio comparisons, and fix Pandas nullable `pd.NA`/`pd.NaT`
  and `bool` comparisons in `apply_corrections`.
- Fix `yfinance` multi-symbol flat actions fallback (`SchemaMismatchError`
  instead of `"UNKNOWN"`), filter non-finite action values, align OHLC `1e-9`
  relative ULP tolerance between `yfinance.quality` and `eod_qc`, check
  numeric `volume` dtype, and avoid empty-frame `pd.concat` dtype corruption
  during full per-symbol recovery.
- Guard `response.headers is None` in `fx_rates._fetch_frankfurter_bytes`.

## 0.6.2 — 2026-11-27

### Added

- Add `QualityCategory.DISTRIBUTION_EX_DATE` and `DISTRIBUTION_ACTIONS`
  (`dividend` + `capital_gain`) in `ohmydata.tools.eod_qc`, enriching
  split/distribution findings with `adj_close_ret`, `dividend_value`,
  `distribution_amount`, `dividend_adjusted_ret`, `close_adj_ret_diff`, and
  `distribution_confirmed_by_action` metrics.
- Add `skip_corporate_action_symbols` and `error_jump_threshold` parameters
  to `run_eod_qc` (plus `adjustment_basis` and `error_jump_threshold` to
  `detect_suspect_missing_splits`) so volatility indices (e.g. `^VIX`,
  `^VIX3M`) retain `NON_POSITIVE_PRICE`, `OHLC_GEOMETRY`, and
  `TRAILING_STALENESS` checks while skipping split/currency/action/zero-volume
  false positives.
- Extract non-zero `Capital Gains` events (`action="capital_gain"`) in
  `ohmydata.providers.yfinance.extract_yfinance_actions_df` and include them
  in `eod_qc` distribution and reverse-split dividend mismatch checks.

### Changed

- Classify large ex-distribution raw price drops with smooth `adj_close`
  returns as non-blocking `DISTRIBUTION_EX_DATE` (`INFO`) under
  `SPLIT_ADJUSTED_WITH_ADJ_CLOSE` and `UNADJUSTED_WITH_ADJ_CLOSE` (both with
  and without `actions_df`), and grade unexplained `SUSPECT_MISSING_SPLIT`
  jumps as `ERROR` at `>= error_jump_threshold` (default `0.35`) and
  `WARNING` between `jump_threshold` and `error_jump_threshold`.
- Pass `"repair": False` explicitly in `YFinanceClient.fetch_daily_bars`
  `download_kwargs` and record `"repair": False` in
  `provenance.effective_parameters`.

## 0.6.1 — 2026-11-27

### Changed

- Upgrade pinned `yfinance` dependency from `1.7.0` to `1.8.0` (resolving
  `curl-cffi>=0.17.0`) and update `EXPECTED_YFINANCE_VERSION` to `"1.8.0"`.
  Verified via `omd audit-drift --universe r10a0` (`0` raw OHLCV drift and
  `<= 1.83e-4` `adj_close` rounding diff across 13 ETFs over 2016–2026) and
  live `YFinanceClient.fetch_fundamentals` regression checks (`earnings_estimate`,
  `eps_trend`, and `eps_revisions` remain parser-compatible with `1.8.0`'s new
  `methodology` column).

## 0.6.0 — 2026-11-27

### Added

- Add native `ohmydata.providers.sharadar` provider (`SharadarClient`,
  `SharadarTable`, `SharadarAdjustmentMode`, `SharadarCapabilities`,
  `SHARADAR_CAPABILITIES`, `SharadarBulkTableRequest`,
  `SharadarBulkDownloadResult`, `SharadarTableStatusResult`,
  `read_local_bars`, `read_local_actions`, `SharadarError`, `redact_secret`,
  `classify_sharadar_http_error`) with caller-injected `api_key`, stdlib-only
  streaming ZIP/CSV download, SHA-256 verification, strict secret redaction,
  and explicit adjustment-mode local readers.
- Add offline EOD quality-control and explicit correction overlay module
  `ohmydata.tools.eod_qc` (`run_eod_qc`, `EodQcReport`, `QualityFinding`,
  `QualityCategory`, `QualitySeverity`, `EodAdjustmentBasis`,
  `CorrectionRecord`, `CorrectionReceipt`, `apply_corrections`,
  `detect_non_positive_prices`, `detect_ohlc_violations`,
  `detect_suspect_missing_splits` with separate `SPINOFF_BASIS_DIFFERENCE`
  classification, `detect_oscillating_currency_jumps`,
  `detect_reverse_split_dividend_mismatch`, `detect_trailing_staleness`,
  `detect_zero_volume`).
- Add `YFinanceCapabilities` / `YFINANCE_CAPABILITIES` and opt-in
  `YFinanceDailyBarsRequest.include_actions` (`YFinanceDailyBarsResult.actions`)
  for dividend/split extraction without altering existing default `download_fn`
  calls or `STANDARD_COLUMNS`.
- Add canonical provider pitfalls registry
  [`docs/providers/data-quality-pitfalls.md`](docs/providers/data-quality-pitfalls.md)
  linked from [`README.md`](README.md).

### Fixed

- Tighten `ohmydata.providers.yfinance.evaluate_symbol_outcomes` to flag
  non-positive or non-finite `adj_close` values (such as negative historical
  `adj_close`) as `INVALID_VALUES`, and isolate per-symbol invalid/empty
  outcomes under `ALLOW_PARTIAL` and `PER_SYMBOL` recovery while preserving
  strict whole-batch failure under `STRICT`.

## 0.5.3 — 2026-11-27

### Added

- Support one-shot native + USD bulk dataset output via
  `build_bulk_companyfacts_dataset(..., usd_output_dir=...)`,
  `build_usd_translated_from_projection`, and CLI
  `omd sec financials bulk-project --usd-output <dir>`, reusing the in-memory
  projection and failing fast on invalid FX flags.
- Add `resolve_auto_fx_table` and `validate_translation_params` in the SEC FX
  translation layer to determine minimal required PIT FX date windows and emit
  `fx_auto_fetched` metadata in `manifest.json` policy.

### Changed

- Automatically fetch free daily ECB/Frankfurter FX rates by default
  (`auto_fetch_fx=True`) in `translate_bulk_dataset_to_usd`,
  `build_usd_translated_fundamentals_dataset`, and CLI
  `omd sec financials translate-usd` when no explicit FX rate table is supplied
  and unresolved non-USD rows remain (`--no-auto-fx` / `auto_fetch_fx=False`
  preserves strict offline behavior).

## 0.5.2 — 2026-11-27

### Added

- Add a free, zero-key, PIT-safe daily FX rate table fetcher and atomic
  Parquet/CSV writer backed by Frankfurter (official ECB daily reference rates)
  in `fx_rates.py` (`fetch_frankfurter_fx_rates`,
  `parse_frankfurter_timeseries_payload`, `validate_frankfurter_url`,
  `write_fx_rate_table`, plus `SecFxRateTable.iter_observations`), inverting
  `base=USD` quotes to `usd_per_unit` with 34-digit `Decimal` precision and
  exposing CLI subcommand `omd sec financials fetch-fx-rates` for
  `translate-usd --fx-rates` on pure-foreign ADR filings.

## 0.5.1 — 2026-11-26

### Added

- Add an explicit, opt-in, PIT-safe FX-to-USD translation layer
  (`fx_translation.py`: `SecFxRateTable`, `load_fx_rate_table`,
  `translate_bulk_fundamentals_to_usd`, `translate_bulk_dataset_to_usd`,
  `build_usd_translated_fundamentals_dataset`,
  `write_usd_translated_fundamentals_dataset`,
  `validate_usd_translated_fundamentals_dataset`) supporting `NATIVE_USD`,
  `TRANSLATED_FILING_IMPLIED` (dual-currency convenience translation with
  `<= 2%` spread and 3+-currency debt-tranche guards), and
  `TRANSLATED_EXTERNAL_FX` (`PERIOD_AVERAGE`/`SPOT` bounded by UTC
  `accepted_at` and staleness limits), plus CLI `omd sec financials translate-usd`.
- Add deterministic multiprocessing (`workers: int = 1`, `1..64`) to
  `project_bulk_companyfacts_zips`, `build_bulk_companyfacts_dataset`, and
  `omd sec financials bulk-project --workers`, maintaining byte-identical
  Parquet/manifest SHA-256 outputs and aggregate `BulkZipBombError` limits.

### Changed

- Accelerate strict RFC 8259 SEC companyfacts JSON parsing
  (`_companyfacts_json.py`) while preserving all byte-size, depth, node-count,
  duplicate-key, `NaN`/`Infinity`, and exact `Decimal` checks.

### Fixed

- Harden `parse_sec_companyfacts_payload` against real SEC EDGAR omitted or
  out-of-range fiscal focus values (`fy` in `{None, 0, >9999}` such as Excel
  serial dates, and `fp` in `{None, "", "CY"}`) on isolated historical or DEI
  rows while preserving strict `SchemaMismatchError` validation on structural
  and type corruption.
- Resolve dual-currency `20-F`/`40-F` convenience translations (such as
  `CNY`/`TWD`/`INR` alongside `USD`) deterministically to one primary functional
  currency per `SecBulkFundamentalRow` without mixing currencies, while
  retaining all native currencies in `facts.parquet` and recording
  `currency_selection` provenance in `source_tags_json`.

## 0.5.0 — 2026-11-26

- Add CIK-direct SEC financials fetching (`SecFinancialsRequest.ciks`) and
  immutable `cik=<10-digit>` v5 partitions (`write_cik_financials_partition`,
  `validate_cik_financials_partition`, `read_cik_financials_partition`) that
  retain historical `symbols` in `manifest.json`, while preserving v3/v4
  `symbol=` partition compatibility.
- Add foreign ADR / FPI support across `20-F`, `20-F/A`, `40-F`, `40-F/A`, and
  `6-K` forms with dual `us-gaap` + `ifrs-full` + `dei` parsing that preserves
  original reporting currencies without implicit USD conversion, and introduce
  the plugin-based `fpi_6k` architecture (`fetch_sec_fpi_6k_quarters`,
  `SecFpi6KParserRegistry`, XBRL-first with TSMC registered in
  `default_fpi_6k_registry()` while keeping `tsm_6k` intact).
- Uncap `companyfacts` history (`count: int | None`, `start_year`/`end_year`,
  `fetch_sec_canonical_quarters_by_cik`) and add the offline SEC bulk ZIP
  consumer (`bulk_zip.py`: `project_bulk_companyfacts_zips`,
  `write_bulk_companyfacts_dataset`, `validate_bulk_companyfacts_dataset`,
  `build_bulk_companyfacts_dataset`) joining `companyfacts.zip` and paginated
  `submissions.zip` for second-level PIT `acceptanceDateTime` with zip-bomb and
  path-traversal guards.
- Add end-to-end incremental SEC financials sync (`financials_sync.py`:
  `load_cik_universe`, injectable `SecRateLimiter`, atomic `SecCursorStore`,
  auto-reconcile on root overflow, immutable `batches/<batch_id>/` v5 storage,
  and structured `SYNCED`/`EMPTY`/`TRANSIENT_FAILURE`/`PERMANENT_FAILURE`
  receipts) plus CLI subcommands `omd sec financials sync-incremental`,
  `omd sec financials bulk-project`, and `--ciks`/`--cik` on
  `sync`/`validate`/`inspect`.
- Expose explicit ADR share-basis & cover-page DEI share metadata
  (`adr_metadata.py`: `SecShareBasis`, `SecDeiSharesMetadata`,
  `SecAdrShareMetadata`, and explicit `convert_ordinary_shares_to_adr_equivalent`)
  without implicit scaling or mutating existing v3/v4 `vintage_identity` when
  unset.
- Extend `earnings_8k` metrics (`Sec8KMetric`: `REVENUE`, `GROSS_PROFIT`,
  `GAAP_DILUTED_EPS`, `fetch_sec_8k_quarterly_metrics`,
  `fetch_sec_8k_quarterly_batch`, `fetch_sec_8k_metrics_for_discovery_events`)
  while preserving existing EPS APIs.

## 0.4.12 — 2026-11-26

- Upgrade the optional `sec-financials` dependency pin from `edgartools==5.56.0`
  to `edgartools==6.4.0`.
  - Update all SEC parser-version provenance strings and runtime pin guards from
    `-edgartools-5.56.0` to `-edgartools-6.4.0` across live, SGML, XBRL package,
    observed XBRL, document-source, and embedded-linkbase producers so `6.4.0`
    `configuration_identity` and `evidence_identity` hashes remain isolated from
    prior `5.56.0` projections; old `5.56.0` parser-version strings are rejected.
  - Migrate offline SGML/XBRL `Financials` statement getters from removed
    `include_dimensions=...` to `edgartools 6.x` `view="detailed"|"standard"`,
    while preserving strict native XBRL dimensional filtering in the statement
    parser with zero `DeprecationWarning`s.
  - Explicitly classify `edgar.exceptions` parse/missing boundaries in the live
    SEC adapter (`StatementNotFoundError` to `*_MISSING`, `ParsingError` and
    `DataObjectError` to `*_PARSE_FAILED`) without swallowing `TransportError`,
    `TooManyRequestsError`, `IdentityError`, or `SecUnitEvidenceError`.

## 0.4.11 — 2026-10-17

- Change the default Tushare trade-calendar fields to the endpoint keys
  `exchange,cal_date`; the old default over-requested optional provider fields.
  FunMoney can pass `fields=("exchange", "cal_date")` or rely on the new
  default, and should request `is_open` or `pretrade_date` explicitly only when
  consuming those fields. Select `EmptyPolicy.ALLOW` or `EmptyPolicy.ERROR` for
  the empty-result policy.
  Nonempty responses missing endpoint keys or any explicitly requested field
  continue to fail closed. A provider's zero-row, zero-column frame now follows
  the request's empty policy and, when allowed, returns the requested columns.

## 0.4.10 — 2026-09-30

- Add a public typed provider error category and safe structured provider-code
  field. Tushare maps only anchored known synthetic messages; unrecognized
  errors fail closed as `UnknownProviderError` and are not retried. Retry
  exhaustion preserves the final mapped transient category and safe code.

## 0.4.9 — 2026-09-28

- Replay pre-0.4.8 SEC event-ledger batches that retained the exact complete
  advertised submissions history closure while continuing to require either
  that full closure or the exact date-window closure. Arbitrary partial sets
  and extra pages remain coverage failures.
- Mark amendments that contain no parsed financial statements with
  `AMENDMENT_WITHOUT_FINANCIAL_STATEMENTS` and expose their proven original
  filing through `base_filing_accession_number`. Statement rows remain bound
  to their actual filing; OMD does not silently inherit rows from the base.

## 0.4.8 — 2026-09-27

- Resolve newer SEC 10-Q/10-Q/A filings omitted from companyfacts through their
  retained filing index and XBRL instance. Keep this source as distinct
  `SecFilingXbrlFactEvidence` with exact filing and period checks; unavailable
  or fact-free filings remain unresolved, malformed data raises a schema error,
  and conflicting amendment values remain ambiguous.
- Bound SEC filing-event discovery to the history pages whose advertised filing
  date ranges can overlap the requested UTC acceptance window, with a one-day
  pad on each side for filing-date/UTC boundaries. Missing ranges retain the
  conservative full-closure requirement; selected-page mismatches remain
  coverage failures. Version the canonical revenue precedence so a `Revenues`
  total can take priority over its contract-revenue subset within one accession
  or a proven 10-Q to 10-Q/A amendment chain, while retaining every native fact
  candidate.
- Accept direct GAAP diluted EPS disclosures labeled “basic and diluted” when
  the period and per-share row match; prefer an equivalent diluted-only label
  while preserving ambiguity when otherwise eligible values conflict.

## 0.4.7 — 2026-09-27

- Fix direct GAAP diluted EPS matching for SEC earnings exhibits whose
  quarterly date headers omit whitespace after “Ended” or follow statement
  title rows. Exclude combined basic/diluted and explicit one-time-adjusted
  EPS rows so only period-matched diluted GAAP candidates can enrich Q4.

## 0.4.6 — 2026-09-27

- Resolve canonical fiscal quarter sequence from SEC filing and report-period
  chronology in companyfacts projection instead of assuming raw `fact.fy` matches
  display year. Corrects non-calendar filers (such as CRM and CRWD) whose annual
  or quarterly XBRL metadata contains off-by-one `DocumentFiscalYearFocus` values,
  while retaining native `fact.fy` in evidence and falling back to native `fact.fy`
  when distinct implied base years are non-adjacent (>1 year) or lack a unique strict majority.
- Add direct GAAP diluted EPS discovery from SEC Form 8-K / 8-K-A Item 2.02 earnings
  release exhibits (`fetch_sec_8k_quarterly_eps`) and opt-in canonical quarter
  enrichment (`enrich_8k_q4_eps=True` in `fetch_sec_canonical_quarters` or
  `enrich_sec_canonical_quarters_with_8k_eps`). Extracts direct, non-derived GAAP diluted EPS
  disclosed for discrete target quarter ends, strictly rejecting guidance, non-GAAP / adjusted
  metrics, basic EPS, and annual-minus-9M derivation. Preserves complete provenance
  in `Sec8KReleaseEvidence` without fabricating period starts, enforces `acceptance_upper` cutoffs,
  enforces $[T, T + 90\text{ days}]$ target filing windows before fetching index/exhibit documents,
  fails closed with `CoverageError` on unestablished historical filing ranges or incomplete 8-K coverage,
  retains immutable index observations even when no EX-99 document matches, preserves candidate alternatives
  and filing provenance under `AMBIGUOUS` results across exhibits/filings, exposes `submissions_observation_ids`
  tuple, retains existing 10-K explicit Q4 facts as first priority, and leaves non-MISSING companyfacts
  fields unchanged during enrichment.

## 0.4.5 — 2026-09-25

- Add a bounded SEC-only TSMC 6-K quarterly earnings-release API. It verifies
  SEC ticker/CIK and exact EX-99.1 filing identity, retains immutable index
  and exhibit observations, and parses up to eight consecutive quarters with
  explicit gaps and fail-closed table/prose consistency checks. Native TWD
  amounts and ordinary-share EPS remain separate from directly disclosed USD
  revenue and USD-per-ADR EPS; fetching does not implicitly convert units.
- Permit explicitly requested `text/html` responses through the SEC HTTP
  client while retaining the existing HTTPS allowlist, redirect checks and
  content-type validation.
- Retain the release's TWD income-before-tax and net-income rows. Add an
  explicitly invoked, approximate USD translation using the exchange
  relationship implied by reported TWD and USD revenue; derived amounts are
  labeled separately from directly disclosed USD revenue and ADR EPS.

## 0.4.4 — 2026-09-25

- Accept SEC companyfacts CIKs represented as decimal strings while still
  requiring an exact match with the requested CIK. Ignore instant-context
  facts under the selected quarterly duration concepts; malformed duration
  rows still fail explicitly.
- Join companyfacts `filed` dates against the submissions `filingDate` rather
  than the UTC acceptance calendar day. This resolves valid late-day filings
  without changing acceptance-time cutoffs or missing-data policy.
- Raise the bounded submissions closure and discovery row ceiling from 100,000
  to 200,000 after verifying a 167,534-row SEC closure. The 64 MiB aggregate
  byte ceiling and per-source limits still apply.
- Identify foreign 20-F/6-K evidence as `UNKNOWN` with an explicit unsupported
  quarterly-contract reason. These filings are not projected as 10-K/Q facts.

## 0.4.3 — 2026-09-25

- Add `fetch_sec_canonical_quarters`, a SEC-only quarterly financial API for
  operating companies. It retains SEC companyfacts and submissions observations,
  returns up to eight fiscal quarters with typed Revenue, Gross Profit, Operating
  Income, and GAAP diluted EPS fields, and keeps exact native concept, unit,
  period, accession, acceptance time, and official filing URL evidence. Missing,
  ambiguous amendment, incomplete coverage, unresolved period, and eligibility
  outcomes remain distinct. The mapping is explicitly versioned; no Yahoo data
  or adjusted EPS is substituted.
- Add a lower-level SEC quarterly projection for caller-supplied filing vintages
  and explicit period evidence. Q4 additive USD flows require compatible FY and
  Q3 year-to-date facts; diluted EPS is never obtained by subtraction.
- Raise the bounded SEC submissions history limit from 16 to 256 pages, fixing
  issuers whose official closures exceed 16 pages while retaining byte and row
  limits. Add root-window incremental discovery with explicit reconciliation
  status; partial root candidates cannot be committed as a complete discovery
  batch.

## 0.4.2 — 2026-09-23

- Add an optional offline XNYS exchange-calendar API with bounded session
  queries and timezone-aware regular and early-close timestamps. Consumers
  retain their own session-selection and completed-session cutoff policies.

## 0.4.1 — 2026-09-23

- Expose selected Yahoo-native quote and revenue fields through the typed
  `YFinanceSymbolFundamentals.source_info` payload, retaining source timestamp
  and units alongside the existing per-source `info` outcome evidence.
- Add a public SEC ticker→CIK mapping API.
  It reuses `SecHttpClient` and `SnapshotStore`, validates the official mapping,
  classifies missing and ambiguous tickers explicitly, and supports resolving
  multiple tickers from one retained mapping snapshot. Ambiguity in one ticker
  does not prevent resolving other tickers from the same snapshot.

## 0.4.0 — 2026-09-23

- Add `fetch_sec_discovery_batch` as a typed live SEC event-discovery entry
  point. It reuses the complete retained Submissions closure introduced in
  0.3.3, then runs the existing offline discovery validation.
- Add per-symbol yfinance fundamentals outcomes and source read evidence,
  including explicit empty, incomplete, transient failure and permanent
  failure states. Retry classified transient accessor failures per source and
  retain attempt records without upstream exception text. The pinned yfinance
  version and daily-bar adjustment defaults are unchanged.

### Migration from 0.3.x

`YFinanceFundamentalsResult.records` now contains only symbols with material
data. Callers that previously indexed `records[symbol]` for every requested
symbol must inspect `symbol_results[symbol].outcome` first and choose how to
handle `INCOMPLETE`, `UNAVAILABLE` and failure outcomes. Consumer repositories
must pin `ohmydata==0.4.0` explicitly before adopting this behavior.

## 0.3.3 — 2026-09-23

- Add `fetch_sec_submissions_closure` to fetch and retain a complete SEC
  Submissions root and its advertised history pages using the injected SEC HTTP
  client. It returns snapshot-backed discovery sources and fails explicitly on
  missing pages, malformed schemas, conflicting accession metadata or bounds.

## 0.3.2 — 2026-09-13

- Narrow OMD SEC v2 live XBRL compatibility fix:
  - Consistently raise the raw XBRL instance byte ceiling from 2 MiB to 16 MiB across
    `edgartools_adapter` transport, materialization, chunked read streaming, and
    `_live_unit_corroboration` preparation (admitting large raw filings such as MSFT
    and GOOGL), while maintaining bounded streaming, max XML elements (200,000),
    max depth (128), exact byte limits, and rejecting inputs >16 MiB. Centralize
    `_RAW_INSTANCE_MAX_BYTES` in `_live_unit_corroboration` and import in `edgartools_adapter`
    to prevent cap drift.
  - Replace blanket same-(concept, context) signature conflict rejection with a narrow
    XBRL decimals compatibility rule: allow identical signatures; require identical
    `unit_ref`; treat equal numeric values as compatible across differing decimals;
    and for differing values with finite decimals, evaluate uncertainty intervals
    with rounding quantum $10^{-\text{decimals}}$ and require strictly positive interval
    overlap ($|V_1 - V_2| < H_1 + H_2$, where $H = 10^{-\text{decimals}} / 2$). Mere
    boundary-touch and INF with differing values remain conflicts. Malformed decimals
    and non-finite numeric values fail closed.
  - Preserve exact corroboration: retained native statement rows must still match one
    exact raw signature (concept, context, unit, value, decimals, period, dimensions, CIK)
    without approximation.
  - Preserve quarter binding semantics, parser version, public API shapes, unit
    normalization, point-in-time claims, and consumer code.

## 0.3.1 — 2026-09-13

- Add offline independent-quarter fact binding (`bind_sec_quarter_facts`,
  `bind_sec_independent_quarter_facts`, and `bind_sec_quarter_fact`) to structurally
  bind explicit caller-declared 10-Q quarter facts (`SecQuarterFactDeclaration`) to native
  non-dimensional duration statement rows of a single 10-Q accession without inferring
  discrete quarters from dates or duration alone. Enforces exact accession, context_ref,
  concept, statement type, period date, and unit match, rejecting Q4/YTD labels, dimensioned
  or non-finite values, duplicate rows, and oversized inputs. Returns immutable
  lineage (`SecQuarterBoundFact`, `SecQuarterBindingResult`) with deterministic binding
  identities; does not assert financial quality approval or point-in-time publication.

## 0.3.0 — 2026-09-13

- Add bounded idempotent SEC single-target PIT event recompute adapter
  (`execute_sec_metric_recompute`) and target-binding validation
  (`validate_recompute_target_binding`), integrating explicit dated-invalidation
  targets with existing `SecEventExecutor`, durable receipts, and required
  caller-supplied crash recovery callbacks. Warm executions replay retained bytes
  with zero graph computations. Preserves target-to-result lineage with
  normalized-input dependency coverage only; does not perform automatic consumer
  quality, commit, or PIT-eligibility derivation, nor publish consumer data.

- Add offline FY+YTD TTM diagnostic (`diagnose_sec_fy_ytd_ttm`) for sealed observed
  and document financial productions, evaluating exact arithmetic and fiscal bridge
  intervals without fabricating normalized versions or financial quality approval.

- Raise separate-document XBRL instance limit from 2MiB to 4MiB to
  admit observed directory declarations (such as GOOG 3,046,086 bytes) across
  document-source admission, link validation, financial production, unit decoding,
  and lifecycle restore/bundles. Preserve 16MiB aggregate source cap, all other
  per-role caps (primary 4MiB, XML linkbases 2MiB, metadata 2MiB), embedded-source
  contracts, legacy SGML semantics, and parser versions.

- Support explicitly retained schema-embedded SEC linkbases through a distinct
  five-receipt source domain and financial producer, with strict variant
  restoration and shared document lifecycle APIs. Preserve legacy identities.

- Plan exact dated metric invalidations from caller-declared issuer, security,
  recipe and availability scopes, with indexed target lookup, deterministic
  proof paths, defensive copies and bounded traversal/serialization.

- Apply existing explicit accounting diagnostics to sealed document-financial
  productions through a separate bounded entry, preserving old report identities
  and avoiding automatic financial quality approval.

- Persist document-financial lifecycle bundles with complete source/parser
  restoration, strict canonical identities and bounded recursive dependency
  reads. Preserve legacy observed bundle bytes and explicit caller quality
  and consumer-publication boundaries.

- Add a bounded document-financial known-by selector using exact caller quality
  and consumer-commit records. Reuse existing temporal selection rules while
  preserving legacy production type admission and identities; no implicit PASS
  or market-first-publication claim.

- Add distinct document-source financial production and full read-only
  source/parser restoration, preserving raw units and native row semantics.
  Seal checks reject nested identity mutation without modifying caller objects.
- Restrict document-source primary HTML to 256 attributes per element. This
  explicitly narrows the initial source-v1 admission range to bound resource
  use; identities for still-admitted inputs remain unchanged.

- Add SEC document-source closure production and strict read-only restoration:
  bind retained submissions, directory, primary and XBRL components by exact
  filing-local references and observation times, without requiring full SGML
  or claiming financial quality or first-publication evidence.

- Reduce SGML validation memory by scanning document spans and validating unused
  XBRL wrappers without copying their payloads. Existing source and dependency
  limits, parser identities, and financial output semantics remain unchanged.

- Add synchronous SEC event execution with injected acquisition/validation,
  retained operation receipts, explicit uncertain-outcome recovery, bounded retry
  waits and crash-released locking. Warm results replay retained bytes without
  callbacks; the executor does not grant financial PASS or publish consumer data.

- Add a runnable synthetic offline research example covering four-quarter TTM,
  immutable bundle reload, market/system cutoffs and future quality isolation.

- Add bounded accounting diagnostics for one retained observed SEC production:
  explicit same-context equalities and cash rollforwards, exact or explicitly
  assumed nearest-rounding tolerances, complete selected row evidence and
  distinct missing/incomparable outcomes. No automatic quality approval or
  consumer publication is created.

- Add bounded, immutable caller-declared issuer/security/provider-alias catalogs
  with explicit effective intervals and recording cutoffs. Exact-key indexed
  resolution preserves stable binding evidence for metric declarations and
  SEC dependency invalidation, without certifying listing history or PIT quality.

- Add bounded neutral metric graphs for TTM period bridges, CFO−CapEx, YoY,
  margins and PE/PS/FPE, with explicit financial declarations, sign/domain/
  rounding policies and SEC PIT selection. External price, company-cap and
  forecast-EPS evidence stays labeled as caller attestation. Results retain
  input lineage and availability bounds without certifying financial quality.

- Add immutable SEC work-report journals with explicit state transitions,
  total-attempt retry gates, retained discovery replay and output/quality
  references. Add immutable typed dependency indexes and auditable cutoff-aware
  invalidation plans. These report caller activity and declared lineage; they
  do not execute jobs, certify financial quality or publish consumer data.

- Add bounded offline SEC submissions event discovery and a replay-validated,
  immutable POSIX ledger that commits events and acceptance cursors together.
  Exact retries are idempotent; missing source pages, conflicting metadata and
  corrupted generations fail explicitly. This records discovery only and does
  not establish first publication or run a background refresh service.

- Add offline four-quarter revenue/net-income TTM sums with explicit quarter and
  scope declarations, existing PIT selection, bounded exact Decimal arithmetic,
  and input lineage. The availability bound describes eligible inputs; caller
  declarations do not establish issuer ownership or financial correctness.

- Add explicit live financial parser v2 with bounded raw-instance unit evidence,
  failure without partial results on invalid evidence, and v4 Parquet vintage
  links. Explicit live v1, standalone legacy parsing, and v3-only dataset bytes
  retain their original behavior and identities. New evidence does not establish
  publication time or financial quality; consumer adoption requires validation.

- Default retained SGML and declared-availability XBRL package production to
  their own parser/adapter v2, preserving complete raw units. Explicit v1
  retains historical output and identities. Both automatic SGML adapter versions
  remain rejected by MARKET_KNOWN; unit repair does not establish publication.

- Default observed SEC financial production to parser v2, preserving compound
  unit numerators and denominators from retained XML. Explicit parser v1 and
  historical bundle reconstruction retain their original bytes. Existing quality
  attestations do not transfer to corrected productions; legacy SEC provider,
  SGML and declared-availability package paths are not repaired by this change.

- Add immutable, bounded SEC observed-financial lifecycle bundles. Bundles
  replay caller-resolved source, package, and output observations, rebuild the
  pinned offline result before resealing it, and retain complete quality and
  consumer-commit histories without asserting public availability.

- Allow observed replay selection to ignore a valid same-dataset commit from a
  different quality policy. Missing or cross-production commit bindings still
  fail explicitly.

- Add bounded in-memory known-by replay for sealed SEC observed financial
  productions. Selection requires explicit producer versions, system cutoff,
  quality history, and consumer dataset commits; it does not invoke parsers,
  read snapshots, or establish public availability.

- Add a bounded, offline SEC observed-package financial production path.  It
  records only caller-observed receipt times and preserves the separate filing
  acceptance timestamp; it neither asserts first public availability nor
  creates PIT-selectable normalized versions.

- Make `MARKET_KNOWN` explicitly reject supplied automatic SEC SGML
  acceptance-proxy versions (`sec-sgml-financial-adapter-v1`) before policy,
  cutoff, or quality filtering. `SYSTEM_REPLAY`, persisted snapshots, and
  version identities retain their existing behavior.

- Accept one exact SGML `<XBRL>…</XBRL>` wrapper around retained embedded
  traditional-XBRL component text before the existing local XML checks. Bare
  XML and retained snapshot bytes remain unchanged; malformed wrappers fail.

- Accept the current SEC text-SGML `COMPANY CONFORMED NAME` header label in the
  offline full-SGML producer while retaining the legacy `CONFORMED NAME` label.
  Exactly one nonempty, one-line current-or-legacy value is required; former
  company-name history cannot satisfy the filing identity header.

- Add offline replay from a separately retained, receipt-bound SEC extracted
  traditional-XBRL package for inline-only filings. Package availability remains
  caller-declared and timestamp-bound; the library neither fetches nor parses
  inline XBRL.

- Add an offline SEC full-SGML traditional-XBRL production path. It replay-binds
  retained filing bytes, header acceptance time, parsed native rows, typed-row
  projections, and normalized versions; inline-only or incomplete filings fail
  explicitly and this does not prove original download authenticity.
- Add bounded, offline SEC structural quality findings for supplied
  replay-bound normalized rows. The fixed checks only annotate absent identity
  fields, incomplete or unknown periods, and exact duplicate-value candidates;
  they do not correct values, establish source correctness, or alter PIT
  selection or quality-policy outcomes.
- Add immutable, caller-authored SEC quality findings with bounded as-of
  adjudication-history lookup and v2 immutable PIT bundle persistence. Finding
  evidence is replay-verified by identity, including cross-provider snapshots;
  this does not add automatic accounting checks or financial corrections.
- Add an offline-only SEC typed-row projection and explicit PIT selector.
  Market-known reconstruction requires caller-attested precise source evidence;
  system replay additionally requires replay-verified observation, production,
  quality, and consumer-commit evidence at the cutoff. This API neither fetches
  SEC data nor treats `accepted_at` as source-availability proof.
- Add immutable, bounded SEC PIT receipt bundles. Bundles persist normalized,
  quality, and consumer-commit identities through `SnapshotStore` and rebuild
  versions only from caller-resolved source observations during replay.
- Add optional `max_payload_bytes` replay limits to `SnapshotStore`; the
  backwards-compatible default remains unlimited and an exceeded payload raises
  `SnapshotIntegrityError` before its bytes are fully read.

## 0.2.5 — 2026-09-11

- Add a nullable, syntactically derived SEC statement `currency` field and move
  the financial Parquet dataset and vintage identity to v3. Native units and
  values remain unchanged; existing v2 partitions require a new-root rebuild.

## 0.2.4 — 2026-09-09

- Fix the SEC native-fact adapter for edgartools 5.56.0: `XBRL.facts` is a
  `FactsView`, while original `Fact` objects belong to `XBRL.parser.facts`.
  Regression fixtures now use actual XBRL/FactsView/Statement objects.
- A selected filing with zero rows and parsing failures now raises
  `SecFinancialsParseError`; its `vintage` retains coverage/accession and its
  cause retains the first failure. Missing/empty filings without parser failures
  and explicitly flagged partial coverage retain their existing behavior.
  See [the financials contract](docs/financial-period-integrity.md).
- Native SEC duplicate facts now use exact Decimal precision intervals and retain
  the highest precision original fact per context, while rejecting true value or
  unit conflicts, mixed known/unknown precision, and arithmetic inputs beyond
  the bounded 10,000-digit guard.

## 0.2.3 — 2026-09-09

- Repair SEC financial-period extraction and filing eligibility in the OMD adapter
  against the existing edgartools 5.56.0 baseline; pin that tested optional dependency.
- Introduce financial dataset/identity v2 for period and dimension metadata and
  explicit coverage, with lossless decimal strings in Parquet and atomic immutable
  partition publication. Existing v1 datasets require rebuilding in a new root.
- Bind Yahoo financial values to actual report columns, retain nulls and per-metric
  source periods, and match prior-year columns by a documented calendar policy.
  Remove the silent EBIT fallback for operating income.
- Use actual quotes for FY1 calibration, preserve quote and forecast provenance,
  and expose unknown accounting comparability. Raw fallback remains available.
- See [migration and changed semantics](docs/financial-period-integrity.md).

## 0.2.2 — 2026-09-06

- Enhanced `yfinance` fundamentals pipeline with institutional Forward P/E calibration and GAAP distortion detection:
  - **Institutional FY1 Forward P/E Calibration**:
    - Calibrated `forward_pe` anchored to current fiscal year (`0y`) sell-side consensus instead of out-year (+1y).
    - Preserved raw provider-native values as `raw_forward_pe` and `raw_forward_eps` alongside `forward_pe_source` (`"FY1_CONSENSUS"` or `"RAW_FALLBACK"`).
    - Implemented defensive price derivation and currency/share-class unit mismatch protection for ADRs (ratio guard between 0.25 and 3.0) to safely fall back to raw values.
  - **GAAP vs. Non-GAAP Distortion Detection**:
    - Integrated Non-GAAP core operating consensus from `info.get("epsCurrentYear")` (`eps_current_year`).
    - Added algorithmic relative deviation calculation (`gaap_diff_pct = |eps_0y - eps_current_year| / min`) and distortion flagging (`has_gaap_distortion` when `gaap_diff_pct > 0.25`).
    - Protects algorithmic screeners and downstream valuation pipelines from spin-off, M&A, and accounting windfall false-value traps (e.g. `GEV`).

## 0.2.1 — 2026-09-04

- Upgraded official `yfinance` provider lock from `1.5.1` to `1.7.0` (`ohmydata[yfinance]`):
  - Solved `curl_cffi >= 0.16` compatibility issues and improved session robustness.
  - Runtime version assertion updated to `EXPECTED_YFINANCE_VERSION = "1.7.0"`.
- Built permanent, reusable **Zero-Drift Audit Engine** (`ohmydata.tools.drift_audit` and CLI command `omd audit-drift`):
  - Exact calendar date-set alignment, missing/extra session detection, and column-by-column numeric delta auditing (`open`, `high`, `low`, `close`, `adj_close`, `volume`).
  - Automated Markdown summary and JSON machine-readable audit receipt generation.
  - Supports `--raw-only` for bit-exact unadjusted bar verification and configurable tolerances (`--abs-tolerance`, `--rel-tolerance`).
- Registered canonical **`r10a0` Multi-Asset ETF Benchmark Universe** (`ohmydata.tools.universes`):
  - 13 unique US ETFs across `equity_risk`, `sector_cyclicals`, and `defensive` clusters (Cluster Variant v3) and macro regime states (`risk_on`, `risk_off`).
  - Audited 10+ years of history (2015-01-01 to 2026-09-01, 38,116 daily bars): achieved **100% bit-exact zero-drift on raw OHLCV** (0 diffs across all columns).
- Established provider governance policy in `AGENTS.md`:
  - Strict `repair=False, auto_adjust=False, actions=True, keepna=True` invariant for canonical ingestion and backtesting pipelines.
  - Bounded domain QC anomaly checks in `quality.py` (`check_ohlc_anomalies`, `check_price_jump_anomalies`, `check_volume_anomalies`).
  - Mandated `omd audit-drift` gate for all future provider upgrades.

## 0.2.0 — 2026-09-04

- Added official `yfinance` market data provider locked against `yfinance==1.5.1` baseline (`ohmydata[yfinance]`):
  - Daily bars ingestion (`YFinanceDailyBarsRequest`, `YFinanceDailyBarsResult`) supporting US equities (`AAPL`), share classes (`BRK-B`), index tickers (`^VIX`, `^GSPC`), HK stocks (`0700.HK`), and FX pairs (`GBPUSD=X`).
  - Shape normalization supporting MultiIndex column ordering variations and flat column single-symbol downloads into standard lowercase columns (`symbol`, `date`, `open`, `high`, `low`, `close`, `adj_close`, `volume`).
  - Bounded per-symbol repair policy (`YFinanceRepairPolicy.PER_SYMBOL`) with auditable `YFinanceRepairReceipt` tracking to rescue dropped symbols from batch downloads.
  - Quality and coverage validation (`validate_yfinance_daily_bar_coverage`) checking calendar sessions, missing symbols, and non-positive prices.
  - Valuation snapshot and fundamentals ingestion (`YFinanceFundamentalsRequest`, `YFinanceFundamentalsResult`):
    - Valuation metrics: trailing PE, forward PE, PEG, price-to-sales, market capitalization, shares outstanding.
    - Quarterly financials: latest quarter vs prior-year same-quarter comparisons for revenue, operating income, net income, operating cash flow, capex, and free cash flow.
    - Analyst consensus estimates across 4 horizons (`0q`, `+1q`, `0y`, `+1y`).
    - Safety invariants: epoch-0 (`1970-01-01`) invalid report date rejection, `quoteType` equity qualification (flags non-equities such as ETFs/indexes/mutual funds), and strict null preservation (never synthesizing `0.0` for missing fields).
  - High-level offline-testable `YFinanceClient` with dependency injection for unit tests without external network dependencies.

## 0.1.7 — 2026-09-03

- Corrected SEC N-PORT Structural Qualification pipeline with source-based independent replay
  and atomic staging publication:
  - Fact tables are staged in private sibling directories (`.tmp-qualify-{uuid}`) before publication.
  - Independent replay independently reconstructs all 4 fact tables from validated source partitions
    and compares schemas, row counts, row values, logical hashes, and file SHA-256 digests against
    staged candidate tables, catching coherent writer defects in tables and descriptors.
  - Qualification receipts written to disk now record exact measured replay counters
    (`replay_rows_read`, `replay_table_scans`), resolving zero counters on disk.
  - Replay-dependent gates (`ARTIFACTS_REOPENED`, `SOURCE_VALIDATED`, and reconstruction gates)
    are only set to True in the persisted receipt after independent validation succeeds.
  - Directory publication is atomic (`stage_dir.replace(output)`), and any error, cancellation,
    or deadline expiry leaves no published output directory and removes staging.
  - `expected_receipt` in `reconstruct_and_verify_qualification` participates fully in verification
    contracts.

## 0.1.6 — 2026-09-03

- Added SEC N-PORT Structural Qualification V1 subsystem (`omd sec nport qualify`
  and public Python API `qualify_sec_nport`).
- Implemented offline-only local artifact closure and catalog validation prerequisite
  to ensure qualification never proceeds on partial or tampered local states.
- Implemented exact partition resolution per quarter with strict ambiguity rejection
  (`AmbiguousPartitionError`) and canonical partition set resolution.
- Added comprehensive fact extractors:
  - Quarter & fund coverage facts (`quarter_fund_coverage.parquet`)
  - Vintage quality & exact decimal weight facts (`vintage_quality.parquet`)
  - Amendment & revision family relations (`amendment_facts.parquet`)
  - Identifier presence, multiplicity, duplicates, and conflict facts (`identifier_quality.parquet`)
  - Tamper-evident qualification receipt (`qualification_receipt.json`)
- Added post-persist independent replay validator ensuring byte, logical hash, schema,
  and row count integrity without trusting receipt gates.
- Added new core error types: `AmbiguousPartitionError` and `ResourceLimitError`.

## 0.1.5 — 2026-09-03

- Added SEC EDGAR company financials ingestion and Point-in-Time (PIT) dataset
  generator with isolated optional dependency `sec-financials` (`edgartools` + `pyarrow`).
- Implemented `SecFinancialsClient`, `SecFinancialsRequest`, `SecStatementRow`,
  and `SecCompanyFinancialVintage` for extracting three core financial statements
  (Balance Sheet, Income Statement, Cash Flow Statement) with standardized and native
  XBRL concepts, exact Decimal precision, and official EDGAR acceptance timestamps.
- Added `omd sec financials {sync,inspect,validate}` CLI subcommands with `--config`
  file support, `--latest` and `--limit` single/multi-filing filters, and SHA-256
  signed Parquet lake partitions.
- Migrated codebase static type checker from Pyright to Astral's `ty`.
- Updated `us-data-update` skill to support company financial statements and latest
  quarter reports.

## 0.1.4 — 2026-09-03

- Added offline SEC N-PORT request, transport, artifact, parsing, and EDGAR
  metadata primitives for caller-selected equity ETF series. Tests remain
  offline; network access is explicit and caller-injected.
- Added the resumable `omd sec nport` batch CLI and immutable
  `fund_vintages`/`holdings`/`identifiers` Parquet core dataset, with exact
  receipt lineage, `--config` file support (JSON, YAML, TOML), `--quarters full`
  and single-quarter shorthands, real-time stderr progress reporting and
  `--quiet` suppression, offline validation/inspection, explicit availability
  policy, and Git-safe output-root enforcement.
- Optimized core batch extraction performance with TSV predicate pushdown,
  in-memory collision verification, and cached vintage payload hash properties,
  achieving a >10x extraction speedup across multi-million row quarterly N-PORT
  archives.
- Added support for SEC EDGAR historical submissions files with raw column
  dictionaries and resilient single-series CIK matching across UIT Series ID
  registrations.

## 0.1.3 — 2026-08-09

- Added provider-neutral append-only source-fact registry and bounded offline ETF benchmark/constituent vintage artifacts. Tushare observations remain current-only where source availability is undocumented; completeness is fail-closed.

## 0.1.2 — 2026-08-04

- Added deterministic observed-result capture
  (`capture_tushare_result`, `TushareObservedResult`) that serializes
  validated provider-native frames into append-only snapshots with explicit
  `observed_at`, replay and round-trip verification, and no provider or
  credential access.

- Added typed `stock_basic` and `index_member_all` endpoints with strict
  selector/scope/date validation, explicit all-market and complete-history
  opt-ins, duplicate and conflicting-membership fail-closed semantics,
  provider-native value preservation, and documented row-cap ambiguity
  detection (6000 / 2000).

- Added pure look-through evidence recipes: observed ETF→index mapping
  versions (`build_etf_index_mapping_observations`), index-weight vintage
  audits (`audit_index_weight_vintage`) with separate retrieval, weight-total,
  expected-count, and economic-completeness statuses, and immutable
  manifest-only source bundles (`build_lookthrough_source_bundle`). No
  historical interval, `first_usable_session`, classification, or exposure is
  inferred. Bundles fail closed on missing mapped-index vintages and missing
  per-component industry observations.

- Added `docs/v0.1.2-lookthrough-migration.md` documenting the field-by-field
  consumer boundary and the explicit statement that the historical funmoney
  B6 look-through audit remains blocked.

## 0.1.1 — 2026-08-03

- Added typed Shanghai/Shenzhen ETF PCF constituent endpoints and deterministic
  fail-closed windowed history retrieval around the provider 3000-row limit.

## 0.1.0 — 2026-08-02

- Documented the v0.1.0 public-contract changes, fail-closed upgrade behavior,
  and funmoney/stock_notify consumer ownership boundaries.

- Added offline PIT fail-closed characterization fixtures covering revisions,
  date-only availability, consumer cutoff boundaries, exact snapshot replay,
  `fund_adj` pagination, and historical-vintage evidence.

- Hardened Tushare `fund_nav` and `fund_share` request/response semantics with
  real-calendar validation, scope checks, stable ordering, revision
  preservation, provider-native values, and explicit `fund_share` cap handling.

- Added immutable provider-native `RawFactEnvelope` metadata with conservative
  availability quality flags and explicit same-key row revision evidence.

- Hardened Tushare `daily_basic` selectors and response validation with real
  calendar dates, explicit symbol/date scope checks, stable identity ordering,
  and ambiguous-cap detection while preserving provider-native values.

- Hardened Tushare `index_weight` selectors and response validation: exact or
  complete single-month requests, requested-index/date scope checks, stable
  identity ordering, and provider-native weight preservation.

- Added the typed, injected-client Tushare stock `dividend` endpoint with
  provider-native revision preservation, explicit selectors, fields, and
  empty-result policy.

- Added provider-independent `AvailabilityEvidence` with explicit source,
  observation, UTC normalization, and conservative point-in-time semantics.

- Added immutable provider-independent snapshot observation receipts,
  exact-payload fact versions, and first-observed timestamp semantics while
  preserving legacy snapshot manifests and replay APIs.

- Added typed, injected-client Tushare stock `daily` and `adj_factor` endpoint
  requests with explicit selectors, ordered fields, stable key validation,
  empty-result policy, provenance, and ambiguous-cap detection.

## 0.0.6 — 2026-08-02

- Added an explicit `empty_object_policy` to the Pandas→Polars adapter. The
  default remains fail-closed; callers may opt into nullable Polars `String`
  columns for empty or all-null Pandas `object` columns.

## 0.0.5 — 2026-08-02

- Added the optional, representation-only Pandas↔Polars adapter with eager
  conversions, narrow dtype support, and fail-closed schema validation.
- Added the typed Tushare `etf_basic` endpoint with explicit filters, stable
  key validation and ordering, empty policy, provenance, and cap detection.

## 0.0.4 — 2026-08-01

- Added the explicit `NORMALIZE_SUPPORTED` weighted-dividend-yield coverage
  policy. It normalizes only over finite supported weight, preserves the
  original coverage metadata, reports a distinct formula identifier, and
  leaves minimum-coverage acceptance to the caller.

## 0.0.3 — 2026-07-31

- Added offline weighted portfolio and index dividend-yield recipes with
  explicit finite-coverage policies, provider-native units, and deterministic
  formula metadata.

## Unreleased — 0.0.2

- Fixed adjusted ETF bars to tolerate Tushare factor-date supersets for the
  requested symbol without creating extra output rows. Foreign symbols still
  fail, and strict coverage still requires every daily bar to have a finite
  adjustment factor.

## Unreleased — 0.0.1

- Added the offline-composable adjusted ETF bars recipe with explicit factor
  coverage policy, raw-value preservation, provenance, and validation.

- Added an injected-client Tushare adapter for trade calendar and fund endpoint
  requests with explicit validation, retry, provenance, pagination, and empty
  result policies. Tushare/Pandas remain optional.

- Added the offline-only `ohmydata` package scaffold and Python 3.11/3.12 CI.
- Added synthetic adjusted-ETF bar characterization tests and fixtures.
- Added the initial consumers' Tushare behavioral inventory and conflict log.

- Added provider-independent request identity, stable errors, classified retry,
  rate limiting, provenance, and atomic snapshot/replay primitives.
- Added typed Tushare Phase 2b endpoints for fund dividends, fund portfolios,
  daily basics, and index weights with bounded selectors, explicit fields,
  provenance, duplicate/cap validation, and provider-native units.
