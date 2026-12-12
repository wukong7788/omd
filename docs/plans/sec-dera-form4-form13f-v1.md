# P2 Phase 1: SEC DERA Form 4 & Form 13F Bulk ZIP Ingestion Contract

## Status
Implemented (awaiting review).

## Scope
Add two SEC DERA Bulk ZIP pipelines under `ohmydata.providers.sec`:
1. **Form 3/4/5 Insider Transactions (`form4`)**: historical quarters `2006q1+`, default forms `("4", "4/A")`.
2. **Form 13F Institutional Holdings (`form13f`)**: historical quarters `2013q2..2023q4` and `2024+` filing windows (`01jan2024-29feb2024`, then 3-month `mar-may`/`jun-aug`/`sep-nov`/`dec-feb` windows), filling the pre-`2019q4` N-PORT gap and continuing through current windows.

Out of scope: 10-K/10-Q narrative text/NLP slicing (Phase 2) and any downstream strategy logic (cluster buys, crowding factors, universe filtering rules).

---

## Live-Source Contract Audit Decisions (Pre-Implementation Verification)

Read-only verification of SEC landing pages, readme PDFs, and 9 real archives (`2006q1`, `2022q4`, `2023q1`, `2026q3` Form 345; `2013q2`, `2018q4`, `2022q4`, `2023q1`, `01jun2026-31aug2026` Form 13F) surfaced seven real-source divergences from documentation and naive expectations:

1. **Archive host path transition & 404 on `/files/dera/`**:
   - Form 3/4/5 and Form 13F use `/files/structureddata/data/...` up to `2026q1` (Form 345) / `01mar2026-31may2026` (Form 13F), and `/files/datastandardsinnovation/data/...` thereafter.
   - *Decision*: `source_urls` orders the vintage-expected prefix first and falls back to the alternate prefix on HTTP `404` only.
2. **No `ACCEPTANCE_DATETIME` in either Form 3/4/5 or Form 13F TSVs**:
   - *Decision*: Keep `accepted_at = None`, emit `ACCEPTANCE_TIME_MISSING`, reject `accepted-at-plus-lag`, and support `observation-only` (`PROVIDER_FIRST_OBSERVED`) and explicit `filing-date-plus-lag` (`DATE_ONLY_DISCLOSURE`).
3. **Form 4 `REPORTINGOWNER.tsv` schema vs SEC PDF**:
   - Official archives have `RPTOWNER_RELATIONSHIP`, `RPTOWNER_TITLE`, `RPTOWNER_TXT` (no `ISDIRECTOR`/`ISOFFICER`/`ISTENPERCENTOWNER`/`OFFICERTITLE` columns). Legacy rows concatenate tokens without commas (`OfficerOther`, `TenPercentOwnerOther`), and some rows leave `RPTOWNER_RELATIONSHIP` blank.
   - *Decision*: Retain `rptowner_relationship` verbatim and derive nullable booleans (`None` when blank) via an explicit strict token parser (`parse_rptowner_relationship`).
4. **Form 4 column name spelling & vintage drift**:
   - `SUBMISSION.tsv` spells `FORM3_HOLDINGS_REPORTED` (plural) and introduced `AFF10B5ONE` in 2023+. `DERIV_TRANS.tsv` spells `EXCERCISE_DATE` while `DERIV_HOLDING.tsv` spells `EXERCISE_DATE`.
   - *Decision*: Make `AFF10B5ONE` optional (`None` pre-2023, `has_aff10b5one_column` recorded) and accept `EXCERCISE_DATE` with `EXERCISE_DATE` fallback in `DERIV_TRANS`.
5. **Form 13F `2024+` discontinuance of `YYYYqN_form13f.zip`**:
   - SEC stopped publishing `YYYYqN_form13f.zip` after `2023q4` and switched to `01jan2024-29feb2024` followed by 3-month filing windows.
   - *Decision*: Model `Form13fPeriod` to represent both `YYYYq[1-4]` (`2013q2..2023q4`) and exact `DDmmmYYYY-DDmmmYYYY` windows (`2024+`), with `form13f_period_range` resolving quarter bounds cleanly across the transition.
6. **Form 13F `VALUE` unit boundary keyed by `FILING_DATE >= 2023-01-03`**:
   - Live rows proved late filings submitted in 2026 for `PERIODOFREPORT=2001-09-30` carry whole dollars.
   - *Decision*: Key `classify_form13f_value_unit(filing_date)` on `FILING_DATE >= date(2023, 1, 3)`, retain raw `value` & `value_native` unscaled, store `value_unit` + `value_scale_to_usd` per row, and emit `MIXED_VALUE_UNITS_IN_ARCHIVE` when mixed.
7. **Form 13F `13F-NT`, header/cover mismatches, and duplicate `OTHERMANAGER2` keys**:
   - `13F-NT`/`13F-NT/A` lack `SUMMARYPAGE`/`INFOTABLE`; rare filings mismatch `SUBMISSIONTYPE` vs `COVERPAGE.ISAMENDMENT`; `OTHERMANAGER.tsv` has unique `(ACCESSION_NUMBER, OTHERMANAGER_SK)` whereas auxiliary `OTHERMANAGER2` does not.
   - *Decision*: Allow `SUMMARYPAGE` optional per submission, preserve both header and cover flags with `AMENDMENT_HEADER_COVER_MISMATCH`, normalize 6–8 digit CIKs to 10 digits, and ingest `SUBMISSION`, `COVERPAGE`, `SUMMARYPAGE`, `OTHERMANAGER`, `INFOTABLE`.

---

## Module Architecture

- Shared DERA infrastructure (all < 500 lines):
  - `_dera_common.py`: `SecDeraZipLimits`, ZIP structural/bomb validation, `SnapshotStore` persistence/replay, `SecHttpClient` bounded 404-fallback download, outcome classification (`SYNCED`, `EMPTY`, `MISSING`, `TRANSIENT_FAILURE`, `PERMANENT_FAILURE`).
  - `_dera_parse.py`: `_BoundedDecompressStream`, strict TSV streaming parser, scalar parsers, PIT policy helpers.
  - `_dera_parquet.py`: deterministic `sec-core-parquet-v1` PyArrow writer and partition validator.
  - `_dera_catalog.py`: append-only `sec-dera-catalog-v1` integrity verifier.
- Dataset packages: `_form4_{models,extract_tables,extract,dataset,batch}.py` + `form4.py`; `_form13f_{models,extract,dataset,batch}.py` + `form13f.py`.
- CLI integration: `_cli_config.py`, `_cli_dera.py`, wired cleanly into `sec/cli.py`.
