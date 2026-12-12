# SEC DERA Form 4 & Form 13F Bulk ZIP Ingestion

OMD provides offline-replayable SEC DERA Bulk ZIP ingestion for **Form 3/4/5 Insider Transactions** (`2006q1+`) and **Form 13F Institutional Holdings** (`2013q2+`) under `ohmydata.providers.sec`:

- Public APIs: `ohmydata.providers.sec.form4` / `ohmydata.providers.sec.form13f` (re-exported from `ohmydata.providers.sec`)
- CLI subcommands: `omd sec form4 {plan,fetch,build,sync,validate}` and `omd sec form13f {plan,fetch,build,sync,validate}`

---

## 1. Official Source Endpoints & Archive Naming

SEC hosts these datasets on `https://www.sec.gov` under two directory prefixes depending on release vintage (never `/files/dera/data/`):

- **Pre-migration archives**: `https://www.sec.gov/files/structureddata/data/{dataset}/`
  - Form 3/4/5: through `2026q1`
  - Form 13F: through `01mar2026-31may2026`
- **Post-migration archives**: `https://www.sec.gov/files/datastandardsinnovation/data/{dataset}/`
  - Form 3/4/5: starting `2026q2`
  - Form 13F: starting `01jun2026-31aug2026`

OMD tries the vintage-expected prefix first and falls back to the alternate prefix **only on HTTP 404**. All requests honor `SecHttpClient` allowlists, User-Agent hygiene, redacted logging, `SecRateLimiter`, bounded streaming downloads, and ZIP security/bomb limits (`BulkZipSecurityError`, `BulkZipBombError`).

### Form 4 Archive Schedule (`2006q1+`)
- Period key format: `YYYYq[1-4]` (`Form4Quarter`).
- Archive filename: `{year}q{quarter}_form345.zip`.
- Default forms filter: `("4", "4/A")` (configurable up to `("3", "3/A", "4", "4/A", "5", "5/A")`).

### Form 13F Archive Schedule (`2013q2+`)
- `2013q2` through `2023q4`: quarterly archives `{year}q{quarter}_form13f.zip`.
- `2024+`: SEC replaced quarterly Form 13F ZIPs with filing-window archives:
  1. `01jan2024-29feb2024_form13f.zip` (2-month bridge)
  2. `01marYYYY-31mayYYYY_form13f.zip`
  3. `01junYYYY-31augYYYY_form13f.zip`
  4. `01sepYYYY-30novYYYY_form13f.zip`
  5. `01decYYYY-{28|29}feb{YYYY+1}_form13f.zip`
- `Form13fPeriod.parse("2024q1")` raises a clear error pointing callers to `form13f_period_range("2023q4", "2024q4")` or explicit `DDmmmYYYY-DDmmmYYYY` tokens.
- Default forms filter: `("13F-HR", "13F-HR/A", "13F-NT", "13F-NT/A")`.

---

## 2. Point-in-Time (PIT) Semantics

SEC DERA Form 3/4/5 and Form 13F TSV archives contain **date-only `FILING_DATE`** (`DD-MMM-YYYY`) and **no `ACCEPTANCE_DATETIME`**.

- `accepted_at` is always `None` (`null` in Parquet), with submission quality flag `ACCEPTANCE_TIME_MISSING`.
- `accepted-at-plus-lag` is explicitly rejected (`ValueError`).
- Supported policies (`--availability-policy`):
  - `observation-only` (default): `availability_anchor = observed_at` (`provider_first_observed_at` from `SnapshotStore`), `availability_basis = "PROVIDER_FIRST_OBSERVED"`, `availability_precision = "TIMESTAMP"`.
  - `filing-date-plus-lag` with `--lag-days N` (`0..30`): `availability_anchor = None`, `availability_date = filing_date + N days`, `availability_basis = "INFERRED_SCHEDULE"`, `availability_precision = "DATE"`, flags `DATE_ONLY_DISCLOSURE` and `PIT_INFERRED`.

Never treat backfill `observed_at` as historical filing acceptance time.

---

## 3. Critical Form 13F `VALUE` Unit Contract (`2023-01-03`)

Beginning **`2023-01-03`**, SEC switched Form 13F `VALUE` (`INFOTABLE`) and `TABLEVALUETOTAL` (`SUMMARYPAGE`) from **thousands of USD** to **whole USD**:

| Condition | `value_unit` | `value_scale_to_usd` | USD conversion (consumer side) |
|---|---|---|---|
| `filing_date < date(2023, 1, 3)` | `USD_THOUSANDS` | `1000` | `value * Decimal(value_scale_to_usd)` |
| `filing_date >= date(2023, 1, 3)` | `USD_DOLLARS` | `1` | `value * Decimal(value_scale_to_usd)` |

Key facts verified on SEC archives:
- The unit boundary is keyed by **`FILING_DATE`**, not `PERIODOFREPORT`. Late filings or amendments submitted on/after `2023-01-03` for older report quarters report whole dollars.
- Archives spanning the transition (e.g. `2023q1`) can contain both `USD_THOUSANDS` (`02-JAN-2023`) and `USD_DOLLARS` (`03-JAN-2023`) filings; OMD emits `MIXED_VALUE_UNITS_IN_ARCHIVE` in partition quality metadata.
- OMD never silently multiplies or rescales `value` / `table_value_total` and preserves raw `value_native` / `table_value_total_native` alongside `value_unit` and `value_scale_to_usd`.

---

## 4. Parquet Output Schemas (`sec-core-parquet-v1`)

Partitions are atomically published under `<root>/core/<dataset_schema>/source_period=<key>/artifact=<sha256>/partition=<id>/` with zstd Parquet tables, `quality.json`, `manifest.json`, and an append-only `catalog.json`.

### Form 4 (`sec-form4-insider-v1`)
1. `submissions.parquet` (PK: `accession_number`): filing metadata, nullable `accepted_at`, PIT availability columns, `aff10b5one` (nullable boolean; `None` pre-2023), `quality_flags`.
2. `reporting_owners.parquet` (PK: `(accession_number, rptowner_cik)`): raw `rptowner_relationship` plus parsed nullable booleans (`is_director`, `is_officer`, `is_ten_percent_owner`, `is_other`), `rptowner_title`, `rptowner_txt`.
3. `nonderiv_transactions.parquet` (PK: `(accession_number, nonderiv_trans_sk)`): transactions preserving `None` for blank prices/shares (`trans_pricepershare_native`, `trans_shares_native`), `trans_code`, `trans_acquired_disp_cd`, `direct_indirect_ownership`.
4. `nonderiv_holdings.parquet` (PK: `(accession_number, nonderiv_holding_sk)`): post-transaction direct/indirect holdings.
5. `deriv_transactions.parquet` (PK: `(accession_number, deriv_trans_sk)`): options/RSUs/derivatives (handles `EXCERCISE_DATE` spelling in SEC `DERIV_TRANS.tsv`).
6. `deriv_holdings.parquet` (PK: `(accession_number, deriv_holding_sk)`): derivative holdings (`EXERCISE_DATE`).

### Form 13F (`sec-form13f-holdings-v1`)
1. `submissions.parquet` (PK: `accession_number`): manager `cik` (10-digit zero-padded), `submission_type`, `cover_is_amendment`, `is_amendment`, `amendment_no`, `amendment_type` (`RESTATEMENT` vs `NEW HOLDINGS`), `table_value_total`, `table_value_total_native`, `value_unit`, `value_scale_to_usd`, PIT columns, `quality_flags`.
2. `holdings.parquet` (PK: `(accession_number, infotable_sk)`): `cusip`, `figi`, `value`, `value_native`, `value_unit`, `value_scale_to_usd`, `sshprnamt`, `sshprnamttype` (`SH` / `PRN`), `putcall` (`Call` / `Put`), `investment_discretion`, voting authority (`voting_auth_{sole,shared,none}`).
3. `other_managers.parquet` (PK: `(accession_number, other_manager_sk)`): included sub-managers (`manager_cik`, `name`, file/CRD numbers).

---

## 5. CLI Examples & Consumer Scope Boundary

```bash
# Plan quarterly coverage and inspect expected Form 13F units
omd sec form4 plan --root /data/sec-form4 --quarters 2022q1:2026q3 --json
omd sec form13f plan --root /data/sec-13f --quarters 2018q1:2019q4 --json

# Live fetch using stdin User-Agent, then deterministic offline build & validate
printf 'MyApp/1.0 (ops@example.com)\n' | \
  omd sec form13f fetch --root /data/sec-13f --quarters 2018q4:2019q3 --user-agent-stdin
omd sec form13f build --root /data/sec-13f --quarters 2018q4:2019q3 \
  --availability-policy filing-date-plus-lag --lag-days 1
omd sec form13f validate --root /data/sec-13f --quarters 2018q4:2019q3 --json

# Offline replay rebuild (no network allowed)
omd sec form4 sync --root /data/sec-form4 --quarters 2023q1:2023q4 --offline --ciks 0000320193
```

**Scope boundary**: OMD owns raw ingestion, snapshot verification, typed parsing, explicit units, and PIT metadata. Downstream consumers own universe construction, amendment/restatement consolidation, Form 4 role/cluster-buy signals, and Form 13F crowding or institutional ownership factors.
