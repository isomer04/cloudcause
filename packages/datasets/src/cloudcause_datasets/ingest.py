"""Turn one uploaded file into normalized records, or refuse it clearly.

Everything here works on bytes already held in memory, never on a path, because
the gateway reads the raw request stream and discards it. Starlette's
``UploadFile`` is a ``SpooledTemporaryFile`` that flushes to a real temp file
above 1 MB, so the obvious FastAPI signature would put every file that matters on
disk; the ingest endpoints deliberately do not use it.

Refusals name columns and row numbers. They never quote a row value, so an error
message cannot hand somebody's billing data to a log.
"""

from __future__ import annotations

import csv
import io
import json
import re
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from math import isfinite
from typing import Any

from cloudcause_contracts import (
    ACCEPTED_CONTENT_TYPES,
    AuditEvent,
    CloudResource,
    CostRecord,
    DatasetRowRejection,
    DatasetSourceKind,
    MetricSeries,
    Provider,
    Recommendation,
    Settings,
    as_utc,
)
from cloudcause_focus import (
    parse_aws_rows,
    parse_azure_cost_management,
    parse_gcp_billing_export,
    usage_date,
)

GZIP_MAGIC = b"\x1f\x8b"

#: Refused as a decompression bomb past this expansion, checked as it streams.
MAX_EXPANSION_RATIO = 200

#: A cost export is not a secret, so anything shaped like one is a mistake or an
#: attack. Either way it is refused rather than stored.
CREDENTIAL_FIELD_MARKERS = (
    "aws_secret_access_key",
    "aws_session_token",
    "secret_access_key",
    "client_secret",
    "private_key",
    "private_key_id",
    "refresh_token",
    "password",
    "sas_token",
    "connection_string",
)

#: Columns that identify each provider's export by content, not by the URL.
AWS_COST_MARKERS = ("line_item_usage_start_date", "identity_line_item_id")
GCP_COST_MARKERS = ("usage_start_time", "service.description")
AZURE_COST_MARKER = "UsageDate"

#: Per provider, the date column and the columns that hold money or quantity. A row
#: where one of them is filled in but unreadable is rejected by name.
COST_DATE_COLUMNS: dict[Provider, str] = {
    "aws": "line_item_usage_start_date",
    "azure": "UsageDate",
    "gcp": "usage_start_time",
}
COST_AMOUNT_COLUMNS: dict[Provider, tuple[str, ...]] = {
    "aws": (
        "line_item_unblended_cost",
        "line_item_net_amortized_cost",
        "line_item_usage_amount",
    ),
    "azure": ("Cost", "CostUSD", "AmortizedCost", "UsageQuantity"),
    "gcp": ("cost", "credits.amount", "usage.amount"),
}

_CURRENCY_CODE = re.compile(r"[A-Z]{3}")

#: CloudTrail wraps its records in this envelope. Detection is by content, the
#: same way :func:`_sniff_cost` tells a CUR from an Azure query result.
CLOUDTRAIL_ENVELOPE_KEY = "Records"

#: Without these a record cannot become an :class:`AuditEvent` at all.
CLOUDTRAIL_REQUIRED_FIELDS = ("eventID", "eventName", "eventTime", "eventSource")

#: Scalar diagnostics worth keeping. Deliberately an allowlist: ``requestParameters``
#: and ``responseElements`` carry arbitrary caller-supplied content, and copying
#: them wholesale would smuggle row values into a field nothing scrubs.
CLOUDTRAIL_ATTRIBUTE_FIELDS = ("requestID", "eventCategory", "eventType", "errorCode")

#: CloudTrail's spellings for the token counts :meth:`AuditEvent.token_count`
#: reads, mapped to CloudCause's. Present only when Bedrock model invocation
#: logging was merged into the export; plain CloudTrail does not report them.
CLOUDTRAIL_TOKEN_FIELDS = {
    "inputTokenCount": "input_token_count",
    "outputTokenCount": "output_token_count",
    "totalTokenCount": "total_token_count",
}

#: Where a merged export puts those counts, in the order they are searched.
CLOUDTRAIL_TOKEN_CONTAINERS = ("additionalEventData", "responseElements")

EVIDENCE_MODELS: dict[DatasetSourceKind, Any] = {
    "metrics": MetricSeries,
    "audit": AuditEvent,
    "inventory": CloudResource,
    "recommendations": Recommendation,
}

#: The daily aggregation key. Dropping ``billing_account_id`` would break the
#: ``account`` grouping dimension that ``group_changes`` and the MCP
#: ``get_cost_breakdown`` tool advertise; dropping ``currency`` would hide the
#: mixing that :func:`check_single_currency` refuses outright.
AGGREGATION_FIELDS = (
    "provider",
    "billing_account_id",
    "usage_date",
    "service_name",
    "sku_id",
    "region_id",
    "resource_id",
    "charge_category",
    "currency",
)


class IngestError(ValueError):
    """The upload cannot be used. ``status`` decides 413 versus 422."""

    status = 422
    code = "unprocessable_upload"

    def __init__(self, detail: str, *, code: str | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        if code:
            self.code = code


class UploadTooLargeError(IngestError):
    """Over a byte or row cap. Rejected at the first byte past the limit."""

    status = 413
    code = "upload_too_large"


class UnsupportedContentTypeError(IngestError):
    code = "unsupported_content_type"


class FormatMismatchError(IngestError):
    """The content is not the provider's export, whatever the URL claimed."""

    code = "provider_format_mismatch"


class CurrencyConflictError(IngestError):
    code = "mixed_currency"


class CredentialInUploadError(IngestError):
    code = "credential_shaped_field"


@dataclass
class ParsedSource:
    """One accepted file: what was stored, and everything that was not."""

    kind: DatasetSourceKind
    provider: Provider
    detected_format: str
    raw_rows: int = 0
    accepted_rows: int = 0
    costs: list[CostRecord] = field(default_factory=list)
    metrics: list[MetricSeries] = field(default_factory=list)
    audit_events: list[AuditEvent] = field(default_factory=list)
    resources: list[CloudResource] = field(default_factory=list)
    recommendations: list[Recommendation] = field(default_factory=list)
    rejections: list[DatasetRowRejection] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    data_through: datetime | None = None
    data_through_note: str = ""
    period_start: date | None = None
    period_end: date | None = None
    currency: str | None = None
    compressed: bool = False

    def stored_records(self) -> int:
        return (
            len(self.costs)
            + len(self.metrics)
            + len(self.audit_events)
            + len(self.resources)
            + len(self.recommendations)
        )




def check_content_type(content_type: str | None) -> str:
    """Allowlist the media type before a byte is parsed."""

    value = (content_type or "").split(";")[0].strip().lower()
    if value in ACCEPTED_CONTENT_TYPES:
        return value
    if value in ("application/x-gzip", "application/x-gzip-compressed"):
        return "application/gzip"
    raise UnsupportedContentTypeError(
        f"content-type {value or 'missing'!r} is not accepted; use one of "
        f"{', '.join(ACCEPTED_CONTENT_TYPES)}"
    )


def decompress_if_needed(payload: bytes, settings: Settings) -> tuple[bytes, bool]:
    """Expand a single-member gzip within a size and ratio cap, or pass through.

    Three guards, because a 25 MB upload can hide a 20 GB expansion: the magic
    bytes must match, the decompressed size is capped as it streams out, and the
    expansion ratio is capped so a bomb is refused before the size cap is hit. A
    second gzip member is refused too, since it would hide content behind the
    first one that was checked.
    """

    if not payload.startswith(GZIP_MAGIC):
        return payload, False
    limit = settings.upload_max_decompressed_bytes
    engine = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    pending = payload
    try:
        while True:
            out.extend(engine.decompress(pending, 1024 * 1024))
            if len(out) > limit:
                raise UploadTooLargeError(
                    f"the gzip member expands past the {limit:,} byte decompressed limit"
                )
            # Checked per chunk, not at the end: a bomb is refused after a few
            # hundred kilobytes instead of after expanding to the size cap.
            if len(out) / max(len(payload), 1) > MAX_EXPANSION_RATIO:
                raise UploadTooLargeError(
                    f"the gzip expansion ratio passed {MAX_EXPANSION_RATIO}x, which is refused as "
                    "a decompression bomb"
                )
            pending = engine.unconsumed_tail
            if not pending:
                break
    except zlib.error as error:
        raise IngestError(f"the gzip member could not be read: {error}") from error
    if not engine.eof:
        raise IngestError("the gzip member is truncated")
    if engine.unused_data:
        raise IngestError(
            "gzip uploads must contain exactly one member; a second member would hide content "
            "behind the one that was checked"
        )
    return bytes(out), True


def refuse_credential_shaped_content(payload: bytes) -> None:
    """Refuse anything carrying a credential-shaped field name.

    Checked on the raw text rather than the parsed rows so it also covers a JSON
    body that never validates into a contract object, and over the whole payload
    rather than a prefix so a secret cannot hide past the first megabyte.
    """

    lowered = payload.lower()
    for marker in CREDENTIAL_FIELD_MARKERS:
        if marker.encode() in lowered:
            raise CredentialInUploadError(
                f"the upload contains a field named like a credential ({marker}). A cost export "
                "needs no secret, so it is refused rather than stored."
            )




def _decode(payload: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "utf-16"):
        try:
            return payload.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise IngestError("the file is not UTF-8 or UTF-16 text")


def _csv_rows(text: str, settings: Settings) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    rows: list[dict[str, Any]] = []
    try:
        for row in reader:
            rows.append(row)
            if len(rows) > settings.upload_max_rows:
                raise UploadTooLargeError(
                    f"the file holds more than {settings.upload_max_rows:,} rows"
                )
    except csv.Error as error:
        raise IngestError(f"the CSV could not be read past line {reader.line_num}: {error}") from error
    return rows


def _json_document(text: str) -> Any:
    try:
        return json.loads(text, parse_constant=_refuse_constant)
    except json.JSONDecodeError as error:
        raise IngestError(
            f"the file is not valid JSON: {error.msg} at line {error.lineno}, column {error.colno}"
        ) from error
    except RecursionError:
        raise IngestError("the file is nested too deeply to be a billing export") from None


def _refuse_constant(name: str) -> Any:
    """``NaN`` and ``Infinity`` are not JSON, and not amounts of money either."""

    raise IngestError(f"the file contains {name}, which is not a number")


def sniff_cost_format(provider: Provider, payload: bytes) -> str:
    """Identify the export by content and confirm it matches ``provider``.

    Detection is deliberately not driven by the ``provider`` in the URL: a user
    who drops an Azure export in the AWS slot gets a 422 naming the columns that
    were expected and the ones that were found, not a silently empty comparison.
    """

    return _sniff_cost(provider, payload)[0]


def _sniff_cost(provider: Provider, payload: bytes) -> tuple[str, str, Any | None]:
    """``sniff_cost_format``, also returning the decoded text and parsed document.

    The caller needs both to parse rows, and decoding a 25 MB export or parsing
    its JSON twice is pure waste. ``document`` is ``None`` for CSV.
    """

    text = _decode(payload)
    stripped = text.lstrip()
    document: Any | None = None
    if stripped.startswith(("{", "[")):
        document = _json_document(text)
        detected, found = _sniff_json_cost(document)
    else:
        header = _csv_header(text)
        detected, found = _sniff_csv_cost(header)
    if detected is None:
        raise FormatMismatchError(
            "the file does not look like a supported cost export. Expected AWS CUR columns "
            f"({', '.join(AWS_COST_MARKERS)}), a GCP billing export ({', '.join(GCP_COST_MARKERS)}), "
            f"or an Azure Cost Management query result (columns including {AZURE_COST_MARKER}). "
            f"Found: {found or 'no recognizable columns'}"
        )
    if not detected.startswith(provider):
        raise FormatMismatchError(
            f"this file is a {detected} export but it was uploaded as {provider}. Upload it under "
            f"/sources/{detected.split('-')[0]}/cost instead."
        )
    return detected, text, document


def _csv_header(text: str) -> list[str]:
    reader = csv.reader(io.StringIO(text))
    try:
        return [column.strip() for column in next(reader)]
    except StopIteration:
        raise IngestError("the CSV file is empty") from None
    except csv.Error as error:
        raise IngestError(f"the CSV header could not be read: {error}") from error


def _sniff_csv_cost(header: Sequence[str]) -> tuple[str | None, str]:
    columns = set(header)
    found = ", ".join(sorted(columns)[:8])
    if any(marker in columns for marker in AWS_COST_MARKERS):
        return "aws-cur-csv", found
    if any(marker in columns for marker in GCP_COST_MARKERS):
        return "gcp-billing-export-csv", found
    return None, found


def _sniff_json_cost(document: Any) -> tuple[str | None, str]:
    if isinstance(document, Mapping):
        properties = document.get("properties", document)
        if isinstance(properties, Mapping) and "columns" in properties and "rows" in properties:
            names = [
                str(column.get("name"))
                for column in properties.get("columns", [])
                if isinstance(column, Mapping)
            ]
            if AZURE_COST_MARKER in names:
                return "azure-cost-management-json", ", ".join(names[:8])
            return None, ", ".join(names[:8]) or "columns without a UsageDate"
        rows = document.get("rows")
        if isinstance(rows, list) and rows and isinstance(rows[0], Mapping):
            detected, found = _sniff_csv_cost(list(rows[0].keys()))
            return detected, found
        items = document.get("items")
        if isinstance(items, list) and items and isinstance(items[0], Mapping):
            detected, found = _sniff_csv_cost(list(items[0].keys()))
            return detected, found
    if isinstance(document, list) and document and isinstance(document[0], Mapping):
        return _sniff_csv_cost(list(document[0].keys()))
    return None, "no recognizable columns"


def _cost_rows(
    detected: str, text: str, document: Any | None, settings: Settings
) -> list[Mapping[str, Any]]:
    if detected.endswith("csv") and document is None:
        return _csv_rows(text, settings)
    if document is None:  # pragma: no cover - sniffing decided the shape already
        document = _json_document(text)
    if isinstance(document, list):
        rows = document
    elif isinstance(document, Mapping):
        rows = document.get("rows") or document.get("items") or []
    else:  # pragma: no cover - sniffing already refused these
        rows = []
    if len(rows) > settings.upload_max_rows:
        raise UploadTooLargeError(f"the file holds more than {settings.upload_max_rows:,} rows")
    return [row for row in rows if isinstance(row, Mapping)]


def parse_cost_source(provider: Provider, payload: bytes, settings: Settings) -> ParsedSource:
    """Parse, validate, date, and aggregate one cost export."""

    detected, text, document = _sniff_cost(provider, payload)
    result = ParsedSource(kind="cost", provider=provider, detected_format=detected)

    if detected == "azure-cost-management-json":
        document = document if document is not None else _json_document(text)
        properties = document.get("properties", document)
        columns = [
            str(column.get("name")) if isinstance(column, Mapping) else ""
            for column in properties.get("columns", [])
        ]
        raw_rows: list[Any] = list(properties.get("rows", []))
        if len(raw_rows) > settings.upload_max_rows:
            raise UploadTooLargeError(f"the file holds more than {settings.upload_max_rows:,} rows")
        named = [
            dict(zip(columns, row, strict=False)) if isinstance(row, list) else {} for row in raw_rows
        ]
    else:
        raw_rows = named = _cost_rows(detected, text, document, settings)
    result.raw_rows = len(raw_rows)

    row_numbers, rejections = _readable_rows(provider, named)
    unreadable = sum(1 for item in rejections if item.code in ("unreadable_amount", "extra_cells"))
    readable = [raw_rows[number - 1] for number in row_numbers]
    if provider == "azure":
        records = parse_azure_cost_management(
            {"properties": {"columns": [{"name": name} for name in columns], "rows": readable}}
        )
    elif provider == "aws":
        records = parse_aws_rows(readable)
    else:
        records = parse_gcp_billing_export(readable)

    if records:
        if provider == "azure":
            result.data_through, result.data_through_note = azure_data_through(records)
        elif provider == "aws":
            result.data_through, result.data_through_note = _aws_data_through(readable, records)
        else:
            result.data_through, result.data_through_note = gcp_data_through(readable, records)

    usable, unusable = _validate_cost_records(records, row_numbers)
    rejections = sorted([*rejections, *unusable], key=lambda item: item.row_number)
    result.rejections.extend(rejections)
    result.accepted_rows = len(usable)
    if not usable:
        raise IngestError(
            "no usable cost rows were found. "
            + (
                f"{len(rejections)} row(s) were rejected; the first reason was "
                f"{rejections[0].code}: {rejections[0].detail}"
                if rejections
                else "the file parsed but contained no rows."
            )
        )
    if unreadable:
        result.warnings.append(
            f"{unreadable:,} row(s) hold a cost or quantity that is not a plain number, such as one "
            "with a thousands separator, or have more cells than the header. Their cost is missing "
            "from every total. Export the amounts as plain numbers and upload the file again."
        )

    result.currency = check_single_currency(usable)
    result.costs = aggregate_cost_records(usable)
    dates = [record.usage_date for record in result.costs]
    result.period_start, result.period_end = min(dates), max(dates)
    if result.raw_rows and len(result.costs) < result.raw_rows:
        result.warnings.append(
            f"{result.raw_rows:,} raw rows were collapsed to {len(result.costs):,} daily rows at the "
            "grain the analytics layer consumes. The raw count is reported here and then forgotten."
        )
    if result.data_through_note:
        result.warnings.append(result.data_through_note)
    return result


def _readable_rows(
    provider: Provider, rows: Sequence[Mapping[str, Any]]
) -> tuple[list[int], list[DatasetRowRejection]]:
    """The 1-based numbers of rows whose date and amounts can be read at all.

    The parsers turn an unreadable amount into zero, which is right for an absent
    column and wrong for ``1,234.56``: the row would be accepted at no cost and the
    total would be quietly too small.
    """

    readable: list[int] = []
    rejections: list[DatasetRowRejection] = []
    for number, row in enumerate(rows, start=1):
        try:
            usage_date(row.get(COST_DATE_COLUMNS[provider]))
        except (ValueError, OverflowError):
            rejections.append(
                DatasetRowRejection(
                    row_number=number,
                    code="unreadable_date",
                    detail=f"{COST_DATE_COLUMNS[provider]} is empty or not a date",
                )
            )
            continue
        # ``csv.DictReader`` files cells past the header under ``None``. An unquoted
        # "1,234.56" is two cells, so the cost column would read as 1.
        if any(str(cell).strip() for cell in row.get(None) or ()):  # type: ignore[call-overload]
            rejections.append(
                DatasetRowRejection(
                    row_number=number,
                    code="extra_cells",
                    detail="the row has more cells than the header, so its columns cannot be trusted",
                )
            )
            continue
        bad = [name for name in COST_AMOUNT_COLUMNS[provider] if not _is_amount(row.get(name))]
        if bad:
            rejections.append(
                DatasetRowRejection(
                    row_number=number,
                    code="unreadable_amount",
                    detail=f"{', '.join(bad)} is not a plain number",
                )
            )
            continue
        readable.append(number)
    return readable, rejections


def _is_amount(value: Any) -> bool:
    """An absent amount is fine. A present one has to be a finite number."""

    if value is None or (isinstance(value, str) and not value.strip()):
        return True
    try:
        return isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


def _validate_cost_records(
    records: Sequence[CostRecord], row_numbers: Sequence[int]
) -> tuple[list[CostRecord], list[DatasetRowRejection]]:
    """Drop rows that cannot carry a comparison, naming the column at fault."""

    usable: list[CostRecord] = []
    rejections: list[DatasetRowRejection] = []
    for index, record in zip(row_numbers, records, strict=True):
        if not record.service_name or record.service_name == "unknown":
            rejections.append(
                DatasetRowRejection(
                    row_number=index,
                    code="missing_service",
                    detail="no service name column could be read for this row",
                )
            )
            continue
        if record.billed_cost == 0.0 and record.effective_cost == 0.0 and record.usage_quantity == 0.0:
            rejections.append(
                DatasetRowRejection(
                    row_number=index,
                    code="empty_row",
                    detail="cost and usage columns were both zero or absent",
                )
            )
            continue
        record.currency = record.currency.strip().upper()
        if not _CURRENCY_CODE.fullmatch(record.currency):
            # Printed next to every amount, so it cannot be free text.
            rejections.append(
                DatasetRowRejection(
                    row_number=index,
                    code="unreadable_currency",
                    detail="the currency column is not a three-letter code",
                )
            )
            continue
        usable.append(record)
    return usable, rejections


def check_single_currency(records: Iterable[CostRecord]) -> str:
    """One currency per dataset, or a refusal naming both.

    ``compare_periods`` assigns ``self.currency = record.currency or self.currency``
    with the last row winning, so a mixed-currency upload would sum unlike money
    under one arbitrary label. The fixtures are USD only, which is why no existing
    test catches it and why this has to be refused at the door.
    """

    currencies = sorted({record.currency for record in records if record.currency})
    if len(currencies) > 1:
        raise CurrencyConflictError(
            f"the file mixes {len(currencies)} currencies ({', '.join(currencies)}). CloudCause "
            "does not convert between them, so one dataset carries one currency. Split the export "
            "by currency and upload them as separate datasets."
        )
    return currencies[0] if currencies else "USD"


def aggregate_cost_records(records: Sequence[CostRecord]) -> list[CostRecord]:
    """Collapse rows to daily grain, which is what the analytics layer consumes.

    An hourly CUR typically shrinks by one to two orders of magnitude here, and
    the grain is unchanged from what the fixtures already feed the comparison.
    """

    buckets: dict[tuple, CostRecord] = {}
    for record in records:
        key = (
            *(getattr(record, name) for name in AGGREGATION_FIELDS),
            tuple(sorted(record.tags.items())),
        )
        existing = buckets.get(key)
        if existing is None:
            buckets[key] = record.model_copy(deep=True)
            continue
        existing.usage_quantity += record.usage_quantity
        existing.billed_cost += record.billed_cost
        existing.effective_cost += record.effective_cost
        existing.commitment_discount_id = existing.commitment_discount_id or record.commitment_discount_id
        existing.resource_name = existing.resource_name or record.resource_name
    aggregated = list(buckets.values())
    # Rounded once, after the sum. Rounding at every step drops any row worth less
    # than half a millionth, and an hourly export can hold a great many of those.
    for record in aggregated:
        record.usage_quantity = round(record.usage_quantity, 6)
        record.billed_cost = round(record.billed_cost, 6)
        record.effective_cost = round(record.effective_cost, 6)
    aggregated.sort(
        key=lambda record: (record.usage_date, record.service_name, record.resource_key())
    )
    # Numbered after the sort so the ids follow the order a reader sees.
    for index, record in enumerate(aggregated):
        record.source_record_id = f"upload-{record.usage_date.isoformat()}-{index:06d}"
    return aggregated




HOURS_PER_DAY = 24


def end_of_day(day: date) -> datetime:
    """The last second of a UTC day: the boundary a complete day reports."""

    return datetime.combine(day, time(23, 59, 59), tzinfo=UTC)


def _observed_grain(counts: Sequence[int]) -> int:
    """What a complete day looks like in this file: the fullest day seen.

    A day's bucket count is distinct hour-of-day values, so it can never exceed
    24 and a complete day reaches exactly that. The maximum is therefore the
    right estimator and is robust in the only direction that matters: a quiet or
    truncated day lowers a count and so cannot drag the bar down, whereas a
    median would. Two earlier days of 5 and 24 buckets describe an hourly export
    with one truncated day, not a 5-row-per-day export.
    """

    return max(counts)


def _as_datetime(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    text = str(value).strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return as_utc(parsed)


def _hour_buckets(rows: Sequence[Mapping[str, Any]]) -> dict[date, set[int]]:
    buckets: dict[date, set[int]] = {}
    for row in rows:
        stamp = _as_datetime(row.get("line_item_usage_start_date"))
        if stamp is not None:
            buckets.setdefault(stamp.date(), set()).add(stamp.hour)
    return buckets


def _aws_data_through(
    rows: Sequence[Mapping[str, Any]], records: Sequence[CostRecord]
) -> tuple[datetime, str]:
    """A short final day is visibly incomplete - but only against the file's own grain.

    A real Cost and Usage Report is hourly, so a last date carrying 5 of 24 start
    hours was cut mid-day. That question can only be asked before aggregation: once
    rows collapse to a daily grain, a partial day is indistinguishable from a quiet one.

    Measuring against a constant 24 was wrong for the other common shape. A
    daily-grain export - one row per resource per day, which is what Cost Explorer
    and most hand-built exports produce - carries exactly one bucket on every date
    including the last. Against a hard 24 that file's final day is always "1 of 24
    hourly buckets", so every daily-grain upload lost its last day to a caveat that
    described the file's format rather than any gap in it. The bar is therefore the
    fullest other day in this same file: a complete day is whatever a complete day
    looks like here.
    """

    if not records:  # pragma: no cover - callers reject empty files first
        return datetime.now(tz=UTC), ""
    last_date = max(record.usage_date for record in records)
    buckets = _hour_buckets(rows)
    observed = len(buckets.get(last_date, ()))
    if observed >= HOURS_PER_DAY:
        return end_of_day(last_date), ""

    earlier = sorted(day for day in buckets if day < last_date)
    if not earlier:
        return end_of_day(last_date), (
            f"{last_date.isoformat()} carries {observed} of {HOURS_PER_DAY} hourly buckets and is "
            "the only date in the file, so there is no other day to compare it against. Coverage "
            "is reported through it but treated as provisional."
        )

    expected = _observed_grain([len(buckets[day]) for day in earlier])
    if expected < HOURS_PER_DAY:
        return end_of_day(last_date), (
            f"This export carries {expected} row(s) per day rather than hourly detail, so a "
            f"partial final day is indistinguishable from a quiet one. {last_date.isoformat()} is "
            "taken as complete. If that day was still accruing, treat conclusions about it as "
            "provisional."
        )
    if observed >= expected:
        return end_of_day(last_date), ""
    return end_of_day(max(earlier)), (
        f"{last_date.isoformat()} carries only {observed} of {expected} hourly buckets seen on "
        f"every other day in this file, so it is a partial day. Coverage is reported through "
        f"{max(earlier).isoformat()}; the missing hours are unavailable data, never zero usage."
    )


def gcp_data_through(
    rows: Sequence[Mapping[str, Any]], records: Sequence[CostRecord]
) -> tuple[datetime, str]:
    """GCP carries ``usage_end_time``, so the last day is checked against midnight.

    Public because the live BigQuery connector applies the same rule to query
    rows: upload and live must agree on what a complete GCP day looks like.
    """

    if not records:  # pragma: no cover - callers reject empty files first
        return datetime.now(tz=UTC), ""
    last_date = max(record.usage_date for record in records)
    ends = [
        stamp
        for stamp in (_as_datetime(row.get("usage_end_time")) for row in rows)
        if stamp is not None and stamp.date() >= last_date
    ]
    if not ends:
        return end_of_day(last_date), (
            f"no usage_end_time column was present, so {last_date.isoformat()} is taken as complete."
        )
    latest = max(ends)
    midnight = datetime.combine(last_date, time(0, 0), tzinfo=UTC)
    if (latest - midnight).total_seconds() >= 24 * 3600 - 1:
        return end_of_day(last_date), ""
    earlier = [record.usage_date for record in records if record.usage_date < last_date]
    boundary = end_of_day(max(earlier)) if earlier else latest
    return boundary, (
        f"usage on {last_date.isoformat()} ends at {latest.time().isoformat()} rather than midnight, "
        f"so it is a partial day. Coverage is reported through {boundary.isoformat()}."
    )


def azure_data_through(records: Sequence[CostRecord]) -> tuple[datetime, str]:
    """Azure Cost Management returns daily grain with no intraday signal.

    There is nothing in the file that could distinguish a partial final day from a
    quiet one, so the maximum date is taken as complete and the summary says so.
    That is the honest answer; guessing would be worse. Public because the live
    Query API connector applies the same rule.
    """

    if not records:  # pragma: no cover - callers reject empty files first
        return datetime.now(tz=UTC), ""
    last_date = max(record.usage_date for record in records)
    return end_of_day(last_date), (
        f"Azure Cost Management results carry daily grain with no intraday detail, so "
        f"{last_date.isoformat()} is taken as complete. If that day was still accruing, treat "
        "conclusions about it as provisional."
    )




def _cloudtrail_actor(identity: Any) -> tuple[str | None, str]:
    """Name the principal behind one record, and say what kind it is.

    ``AssumedRole`` uses the session issuer's stable role ARN. The event identity
    ARN ends in a per-request session name, while the issuer ARN preserves the
    account and role path needed to distinguish same-named roles.

    An identity that names nobody yields ``None`` rather than a placeholder, so
    the allocator can tell "no principal recorded" from "a principal called
    unknown".
    """

    if not isinstance(identity, Mapping):
        return None, "unknown"
    identity_type = str(identity.get("type") or "unknown").strip() or "unknown"
    session = identity.get("sessionContext")
    issuer = session.get("sessionIssuer") if isinstance(session, Mapping) else None
    issuer = issuer if isinstance(issuer, Mapping) else {}
    if identity_type == "AssumedRole":
        candidates: tuple[Any, ...] = (
            issuer.get("arn"),
            identity.get("arn"),
            issuer.get("userName"),
        )
    elif identity_type == "AWSService":
        candidates = (identity.get("invokedBy"),)
    elif identity_type in ("IAMUser", "Root"):
        candidates = (identity.get("arn"), identity.get("userName"), identity.get("accountId"))
    else:
        candidates = (
            identity.get("arn"),
            identity.get("userName"),
            identity.get("principalId"),
            identity.get("accountId"),
        )
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip(), identity_type
    return None, identity_type


def _cloudtrail_resource_ids(record: Mapping[str, Any]) -> list[str]:
    """The ARNs the record names, in order and without duplicates."""

    entries = record.get("resources")
    ids: list[str] = []
    if not isinstance(entries, list):
        return ids
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        arn = entry.get("ARN") or entry.get("arn")
        if isinstance(arn, str) and arn.strip() and arn.strip() not in ids:
            ids.append(arn.strip())
    return ids


def _cloudtrail_attributes(record: Mapping[str, Any]) -> dict[str, str]:
    attributes: dict[str, str] = {}
    for name in CLOUDTRAIL_ATTRIBUTE_FIELDS:
        value = record.get(name)
        if isinstance(value, (str, int, float, bool)) and str(value).strip():
            attributes[name] = str(value).strip()
    for container in CLOUDTRAIL_TOKEN_CONTAINERS:
        data = record.get(container)
        if not isinstance(data, Mapping):
            continue
        for native, normalized in CLOUDTRAIL_TOKEN_FIELDS.items():
            value = data.get(native)
            if normalized not in attributes and isinstance(value, (int, float, str)):
                attributes[normalized] = str(value).strip()
    return attributes


def cloudtrail_record_to_audit_event(
    record: Mapping[str, Any], provider: Provider
) -> dict[str, Any]:
    """Map one CloudTrail record onto :class:`AuditEvent` field names.

    Returns a dict rather than a model so the caller's ``model_validate`` still
    produces one row rejection per bad record, naming the field and not its value.

    ``summary`` takes ``errorMessage`` when there is one, because that field is
    already treated as untrusted text downstream and scrubbed before it is shown.
    """

    missing = [name for name in CLOUDTRAIL_REQUIRED_FIELDS if not record.get(name)]
    if missing:
        raise ValueError("missing or empty fields: " + ", ".join(missing))
    actor, actor_type = _cloudtrail_actor(record.get("userIdentity"))
    error_message = record.get("errorMessage")
    return {
        "provider": provider,
        "event_id": str(record["eventID"]),
        "event_name": str(record["eventName"]),
        "event_time": record["eventTime"],
        "source": str(record["eventSource"]),
        "actor": actor,
        "actor_type": actor_type,
        "region_id": str(record["awsRegion"]) if record.get("awsRegion") else None,
        "source_ip": str(record["sourceIPAddress"]) if record.get("sourceIPAddress") else None,
        "resource_ids": _cloudtrail_resource_ids(record),
        "summary": str(error_message) if isinstance(error_message, str) else "",
        "attributes": _cloudtrail_attributes(record),
    }


def _detect_evidence_shape(
    provider: Provider, kind: DatasetSourceKind, document: Any
) -> tuple[str, list[Any]]:
    """Identify the evidence file by content and hand back its item array.

    CloudCause's own ``{"items": [...]}`` shape and CloudTrail's
    ``{"Records": [...]}`` envelope are both accepted. A CloudTrail file posted
    to the wrong provider or the wrong kind is refused by name rather than
    parsed into an empty source.
    """

    if isinstance(document, Mapping) and isinstance(document.get(CLOUDTRAIL_ENVELOPE_KEY), list):
        if provider != "aws":
            raise FormatMismatchError(
                f"this file is an AWS CloudTrail export but it was uploaded as {provider}. "
                "Upload it under /sources/aws/audit instead."
            )
        if kind != "audit":
            raise FormatMismatchError(
                f"this file is an AWS CloudTrail export but it was uploaded as {kind}. "
                "Upload it under /sources/aws/audit instead."
            )
        return "aws-cloudtrail-json", document[CLOUDTRAIL_ENVELOPE_KEY]
    if isinstance(document, list):
        return f"cloudcause-{kind}-json", document
    if isinstance(document, Mapping):
        items = document.get("items")
        if items is None:
            raise IngestError(
                "expected a JSON object with an 'items' array, as documented in "
                "fixtures/README.md, or an AWS CloudTrail export with a 'Records' array."
            )
        if not isinstance(items, list):
            raise IngestError("'items' must be an array")
        return f"cloudcause-{kind}-json", items
    raise IngestError("expected a JSON object with an 'items' array")


def parse_evidence_source(
    provider: Provider, kind: DatasetSourceKind, payload: bytes, settings: Settings
) -> ParsedSource:
    """Parse one documented CloudCause evidence shape, or a CloudTrail export."""

    model = EVIDENCE_MODELS.get(kind)
    if model is None:  # pragma: no cover - the router validates kind first
        raise IngestError(f"{kind} is not an evidence source kind")
    document = _json_document(_decode(payload))
    detected, items = _detect_evidence_shape(provider, kind, document)
    if len(items) > settings.upload_max_rows:
        raise UploadTooLargeError(f"the file holds more than {settings.upload_max_rows:,} items")

    native_cloudtrail = detected == "aws-cloudtrail-json"
    result = ParsedSource(
        kind=kind, provider=provider, detected_format=detected, raw_rows=len(items)
    )
    parsed: list[Any] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            result.rejections.append(
                DatasetRowRejection(
                    row_number=index, code="not_an_object", detail="array entries must be objects"
                )
            )
            continue
        if native_cloudtrail:
            try:
                candidate = cloudtrail_record_to_audit_event(item, provider)
            except ValueError as error:
                result.rejections.append(
                    DatasetRowRejection(
                        row_number=index, code="schema_mismatch", detail=str(error)
                    )
                )
                continue
        else:
            # The provider comes from the URL and wins: an item claiming another
            # provider would otherwise be filed under it and never be read back.
            candidate = {**item, "provider": provider}
        try:
            parsed.append(model.model_validate(candidate))
        except Exception as error:  # noqa: BLE001 - reported as a row rejection
            result.rejections.append(
                DatasetRowRejection(
                    row_number=index,
                    code="schema_mismatch",
                    detail=_field_errors(error),
                )
            )
    if not parsed:
        detail = result.rejections[0].detail if result.rejections else "the array was empty"
        raise IngestError(f"no usable {kind} items were found in a {detected} file: {detail}")

    result.accepted_rows = len(parsed)
    if kind == "metrics":
        result.metrics = parsed
        stamps = [point.timestamp for series in parsed for point in series.points]
    elif kind == "audit":
        result.audit_events = parsed
        stamps = [event.event_time for event in parsed]
    elif kind == "inventory":
        result.resources = parsed
        # created_at is when a resource was born, not a window this file covers,
        # so inventory reports no period at all rather than a misleading one.
        stamps = []
    else:
        result.recommendations = parsed
        stamps = []
    if stamps:
        result.data_through = max(stamps)
        result.period_start = min(stamps).date()
        result.period_end = max(stamps).date()
    else:
        result.data_through = datetime.now(tz=UTC)
        result.data_through_note = (
            f"{kind} carries no period of its own, so its freshness is recorded as the upload time."
        )
        result.warnings.append(result.data_through_note)
    return result


def _field_errors(error: Exception) -> str:
    """Name the offending fields without echoing their values."""

    errors = getattr(error, "errors", None)
    if not callable(errors):
        return type(error).__name__
    names: list[str] = []
    for entry in errors():
        location = ".".join(str(part) for part in entry.get("loc", ())) or "(root)"
        names.append(f"{location} ({entry.get('type', 'invalid')})")
    return "invalid or missing fields: " + ", ".join(sorted(set(names))[:6])


def parse_source(
    provider: Provider, kind: DatasetSourceKind, payload: bytes, settings: Settings
) -> ParsedSource:
    """Parse whichever kind was addressed by the URL."""

    refuse_credential_shaped_content(payload)
    expanded, compressed = decompress_if_needed(payload, settings)
    # On the decoded text: UTF-16 puts a NUL between letters, so the raw bytes of a
    # field name would not match.
    refuse_credential_shaped_content(_decode(expanded).encode())
    try:
        result = (
            parse_cost_source(provider, expanded, settings)
            if kind == "cost"
            else parse_evidence_source(provider, kind, expanded, settings)
        )
    except IngestError:
        raise
    except (ArithmeticError, AttributeError, LookupError, TypeError, ValueError) as error:
        # A file in the right shape can still hold anything. That is the upload's
        # fault, not the gateway's, so it is a refusal and not a 500. The class
        # name only: the message may quote a row value.
        raise IngestError(
            f"the file is not a readable {kind} export ({type(error).__name__})"
        ) from None
    result.compressed = compressed
    return result
