"""Public SEC DERA Form 4 (Insider Transactions) bulk ZIP API."""

from __future__ import annotations

from ._dera_common import SecDeraOutcomeStatus, SecDeraPeriodOutcome, SecDeraZipLimits
from ._form4_batch import SecForm4Batch
from ._form4_dataset import (
    FORM4_DATASET_SCHEMA,
    FORM4_TABLE_SPECS,
    validate_form4_catalog,
    validate_form4_partition,
    write_form4_partition,
)
from ._form4_extract import (
    REQUIRED_FORM4_COLUMNS,
    REQUIRED_FORM4_MEMBERS,
    extract_form4_from_zip_bytes,
)
from ._form4_models import (
    DEFAULT_FORM4_FORMS,
    FORM4_MIN_QUARTER,
    FORM4_PARSER_VERSION,
    FORM4_SNAPSHOT_SERIALIZATION,
    SUPPORTED_FORM4_FORMS,
    Form4Quarter,
    SecForm4DerivHoldingRow,
    SecForm4DerivTransRow,
    SecForm4NonDerivHoldingRow,
    SecForm4NonDerivTransRow,
    SecForm4QuarterRequest,
    SecForm4QuarterResult,
    SecForm4ReportingOwnerRow,
    SecForm4SubmissionRow,
    form4_quarter_range,
    latest_completed_form4_quarter,
    normalize_form4_forms,
    parse_rptowner_relationship,
)

__all__ = [
    "DEFAULT_FORM4_FORMS",
    "FORM4_DATASET_SCHEMA",
    "FORM4_MIN_QUARTER",
    "FORM4_PARSER_VERSION",
    "FORM4_SNAPSHOT_SERIALIZATION",
    "FORM4_TABLE_SPECS",
    "REQUIRED_FORM4_COLUMNS",
    "REQUIRED_FORM4_MEMBERS",
    "SUPPORTED_FORM4_FORMS",
    "Form4Quarter",
    "SecDeraOutcomeStatus",
    "SecDeraPeriodOutcome",
    "SecDeraZipLimits",
    "SecForm4Batch",
    "SecForm4DerivHoldingRow",
    "SecForm4DerivTransRow",
    "SecForm4NonDerivHoldingRow",
    "SecForm4NonDerivTransRow",
    "SecForm4QuarterRequest",
    "SecForm4QuarterResult",
    "SecForm4ReportingOwnerRow",
    "SecForm4SubmissionRow",
    "extract_form4_from_zip_bytes",
    "form4_quarter_range",
    "latest_completed_form4_quarter",
    "normalize_form4_forms",
    "parse_rptowner_relationship",
    "validate_form4_catalog",
    "validate_form4_partition",
    "write_form4_partition",
]
