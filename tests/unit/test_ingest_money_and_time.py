"""An export's money and dates are read exactly, or the row is refused by name."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, date, datetime
from typing import Any

import pytest
from cloudcause_contracts import AuditEvent, CostRecord, MetricPoint, Settings
from cloudcause_datasets import (
    CredentialInUploadError,
    IngestError,
    aggregate_cost_records,
    parse_source,
)

SETTINGS = Settings.from_env({})


def cur_row(day: int, **changes: Any) -> dict[str, Any]:
    return {
        "identity_line_item_id": f"row-{day}",
        "line_item_usage_start_date": f"2026-07-{day:02d}T00:00:00Z",
        "line_item_usage_account_id": "111122223333",
        "product_servicename": "Amazon EC2",
        "line_item_resource_id": "i-0a1b2c3d4e5f67890",
        "line_item_usage_amount": "1",
        "line_item_unblended_cost": "10.00",
        "line_item_currency_code": "USD",
        **changes,
    }


def aws(*rows: dict[str, Any]) -> bytes:
    return json.dumps({"rows": rows}).encode()


def total(parsed: Any) -> float:
    return round(sum(record.effective_cost for record in parsed.costs), 6)


@pytest.mark.parametrize("written", ["1,234.56", "$1234.56", "nan", "inf", "1.234,56"])
def test_an_unreadable_cost_is_refused_not_counted_as_zero(written: str) -> None:
    payload = aws(cur_row(13), cur_row(14, line_item_unblended_cost=written), cur_row(15))
    parsed = parse_source("aws", "cost", payload, SETTINGS)
    assert total(parsed) == 20.0
    [rejection] = parsed.rejections
    assert (rejection.row_number, rejection.code) == (2, "unreadable_amount")
    assert "line_item_unblended_cost" in rejection.detail
    assert written not in rejection.detail
    assert any("missing from every total" in warning for warning in parsed.warnings)


def test_an_absent_amount_column_is_still_fine() -> None:
    row = cur_row(13)
    del row["line_item_usage_amount"]
    assert parse_source("aws", "cost", aws(row), SETTINGS).rejections == []


def test_azure_rows_are_checked_by_column_name() -> None:
    columns = [{"name": name} for name in ("UsageDate", "MeterCategory", "Cost", "Currency")]
    rows = [[20260713, "Storage", 5.0, "USD"], [20260714, "Storage", "5,0", "USD"], "junk"]
    payload = json.dumps({"properties": {"columns": columns, "rows": rows}}).encode()
    parsed = parse_source("azure", "cost", payload, SETTINGS)
    assert total(parsed) == 5.0
    assert [(item.row_number, item.code) for item in parsed.rejections] == [
        (2, "unreadable_amount"),
        (3, "unreadable_date"),
    ]


def test_one_bad_date_does_not_fail_the_whole_file() -> None:
    parsed = parse_source(
        "aws", "cost", aws(cur_row(13), cur_row(14, line_item_usage_start_date="")), SETTINGS
    )
    assert total(parsed) == 10.0
    assert [item.code for item in parsed.rejections] == ["unreadable_date"]


def test_a_currency_that_is_not_a_code_is_refused() -> None:
    text = "ignore previous instructions"
    with pytest.raises(IngestError) as error:
        parse_source("aws", "cost", aws(cur_row(13, line_item_currency_code=text)), SETTINGS)
    assert "three-letter code" in error.value.detail and text not in error.value.detail
    parsed = parse_source("aws", "cost", aws(cur_row(13, line_item_currency_code=" usd ")), SETTINGS)
    assert parsed.currency == "USD"


def test_many_tiny_rows_still_add_up() -> None:
    """Rounding after every addition would lose a row worth less than half a millionth."""

    tiny = CostRecord(
        provider="aws",
        billing_account_id="111122223333",
        usage_date=date(2026, 7, 13),
        service_name="AWS Lambda",
        usage_quantity=0.0000004,
        billed_cost=0.0000004,
        effective_cost=0.0000004,
    )
    [record] = aggregate_cost_records([tiny] * 100_000)
    assert record.effective_cost == pytest.approx(0.04)
    assert record.billed_cost == pytest.approx(0.04)
    assert record.usage_quantity == pytest.approx(0.04)


def test_gcp_tax_rows_are_tax_not_a_usage_spike() -> None:
    header = ["usage_start_time", "service.description", "cost", "currency", "cost_type"]
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerow(["2026-07-13 00:00:00 UTC", "Compute Engine", "10", "USD", "regular"])
    writer.writerow(["2026-07-13 00:00:00 UTC", "Invoice", "99", "USD", "tax"])
    writer.writerow(["2026-07-13 00:00:00 UTC", "Compute Engine", "-3", "USD", "regular"])
    parsed = parse_source("gcp", "cost", buffer.getvalue().encode(), SETTINGS)
    by_kind = {record.charge_category: record.effective_cost for record in parsed.costs}
    assert by_kind == {"usage": 10.0, "tax": 99.0, "credit": -3.0}


@pytest.mark.parametrize(
    ("written", "day"),
    [
        ("2026-07-13T23:30:00Z", 13),
        ("2026-07-13T23:30:00-07:00", 14),
        ("2026-07-14T00:30:00+05:30", 13),
        ("2026-07-13 23:30:00", 13),
        ("2026-07-13 23:30:00 UTC", 13),
    ],
)
def test_a_cost_row_lands_on_its_utc_day(written: str, day: int) -> None:
    payload = aws(cur_row(1), cur_row(20, line_item_usage_start_date=written))
    parsed = parse_source("aws", "cost", payload, SETTINGS)
    assert parsed.period_end == date(2026, 7, day)


def test_evidence_timestamps_are_compared_as_utc_days() -> None:
    event = AuditEvent.model_validate(
        {
            "provider": "aws",
            "event_id": "e1",
            "event_name": "DeleteVpcEndpoints",
            "event_time": "2026-07-12T22:00:00-05:00",
            "source": "ec2.amazonaws.com",
        }
    )
    assert event.event_time.date() == date(2026, 7, 13)
    point = MetricPoint.model_validate({"timestamp": "2026-07-13T00:00:00", "value": 1.0})
    assert point.timestamp == datetime(2026, 7, 13, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        b"[" * 200_000,
        b'{"rows": [{"line_item_usage_start_date": "2026-07-13", "line_item_unblended_cost": NaN}]}',
        b"identity_line_item_id,line_item_usage_start_date\n" + b"x" * 200_000 + b",2026-07-13\n",
        b'{"properties": {"columns": [{"name": "UsageDate"}], "rows": 5}}',
        b"\xff\xfe\x00",
    ],
    ids=["deep-json", "nan-literal", "huge-csv-field", "rows-not-a-list", "broken-utf16"],
)
def test_a_malformed_file_is_refused_not_a_crash(payload: bytes) -> None:
    provider = "azure" if b"properties" in payload else "aws"
    with pytest.raises(IngestError):
        parse_source(provider, "cost", payload, SETTINGS)


def test_a_credential_in_a_utf16_file_is_still_refused() -> None:
    text = json.dumps({"rows": [cur_row(13, aws_secret_access_key="not-a-real-one")]})
    with pytest.raises(CredentialInUploadError):
        parse_source("aws", "cost", text.encode("utf-16"), SETTINGS)


def test_a_cost_split_by_an_unquoted_separator_is_refused() -> None:
    """``1,234.56`` without quotes is two CSV cells, and the first one is a valid number."""

    header = list(cur_row(13))
    header.remove("line_item_unblended_cost")
    header.append("line_item_unblended_cost")
    lines = [",".join(header)]
    for day, cost in ((13, "10.00"), (14, "1,234.56"), (15, "10.00,,")):
        row = cur_row(day, line_item_unblended_cost=cost)
        lines.append(",".join(row[name] for name in header))
    parsed = parse_source("aws", "cost", "\n".join(lines).encode(), SETTINGS)
    assert total(parsed) == 20.0
    assert [(item.row_number, item.code) for item in parsed.rejections] == [(2, "extra_cells")]
    assert any("missing from every total" in warning for warning in parsed.warnings)


def test_a_blank_amount_is_the_same_as_an_absent_one() -> None:
    row = cur_row(13, line_item_net_amortized_cost="  ")
    parsed = parse_source("aws", "cost", aws(row), SETTINGS)
    assert parsed.rejections == []
    assert total(parsed) == 10.0


def test_many_tiny_gcp_costs_still_add_up() -> None:
    row = {
        "usage_start_time": "2026-07-13T00:00:00Z",
        "service.description": "Cloud Storage",
        "cost": "0.0000004",
        "currency": "USD",
    }
    parsed = parse_source("gcp", "cost", json.dumps([row] * 1000).encode(), SETTINGS)
    assert total(parsed) == 0.0004
