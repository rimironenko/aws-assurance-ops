from __future__ import annotations

from datetime import date
from typing import Any, cast

import pytest
from botocore.stub import Stubber

from assurance_ops import usage
from assurance_ops.client import Assurance
from assurance_ops.models import ControlState, Framework

from .fakes import FRAMEWORK, FakeAssurance, scan_plan


def _collect(fake: FakeAssurance, **options: Any) -> list[usage.ControlUsage]:
    return usage.collect(cast(Assurance, fake), "payments", **options).rows


def test_scan_counts_sum_over_scan_plans() -> None:
    records = [
        {"recordId": "1", "recordType": "narrative", "content": "Scanned 12 resources"},
        scan_plan(120, reads=300),
        scan_plan(30, reads=45),
    ]
    assert usage.scan_counts(records) == (150, 345)


def test_scan_counts_without_read_counts() -> None:
    assert usage.scan_counts([scan_plan(7)]) == (7, None)


@pytest.mark.parametrize(
    "content", ["not json", "[]", '{"totals": "many"}', '{"readCounts": {"read": 3}}', None]
)
def test_scan_counts_ignore_unreadable_plans(content: str | None) -> None:
    record = {"recordId": "1", "recordType": "executed_scan_plan", "content": content}
    assert usage.scan_counts([record]) is None


def test_a_run_is_billed_in_whole_batches() -> None:
    row = usage.ControlUsage("f", "1", "c", "", "automated-scan", "SCHEDULED", 150, "journal", None, 30.5)
    assert row.formula_apus_per_run == 1.5
    assert row.apus_per_run == 2
    assert row.monthly_apus == pytest.approx(61.0)
    assert row.monthly_formula_apus == pytest.approx(45.75)


@pytest.mark.parametrize(("resources", "apus"), [(0, 1), (3, 1), (100, 1), (101, 2), (221, 3)])
def test_every_run_costs_at_least_one_apu(resources: int, apus: int) -> None:
    row = usage.ControlUsage("f", "1", "c", "", "automated-scan", "SCHEDULED", resources, "journal", None, 1)
    assert row.apus_per_run == apus


def test_documents_count_ten_resources_per_kilobyte() -> None:
    row = usage.ControlUsage("f", "1", "c", "", "document", "SCHEDULED", 0, "none", 5 * 1024, 30.5)
    assert row.document_resources == 50
    assert row.formula_apus_per_run == 0.5
    assert row.apus_per_run == 1


def test_journal_is_preferred_over_current_scope() -> None:
    fake = FakeAssurance()
    fake.add("1.1", ControlState("COMPLIANT", 100.0, "a-1", "FINISHED"))
    fake.add("1.2", ControlState("NOT_ASSESSED"))
    fake.journals["a-1"] = [scan_plan(200, reads=640)]
    fake.scope = {"1.1": 999, "1.2": 40}

    rows = {row.control_id: row for row in _collect(fake)}

    assert (rows["1.1"].resources, rows["1.1"].source, rows["1.1"].reads) == (200, "journal", 640)
    assert (rows["1.2"].resources, rows["1.2"].source) == (40, "scope")


def test_document_controls_have_no_scanned_resources() -> None:
    fake = FakeAssurance()
    fake.add("3.1", ControlState("NOT_ASSESSED"), workflow="document")
    fake.scope = {"3.1": 12}

    (row,) = _collect(fake)

    assert (row.resources, row.source) == (0, "none")


def test_rows_are_sorted_by_monthly_usage() -> None:
    fake = FakeAssurance()
    fake.add("small", ControlState("NOT_ASSESSED"))
    fake.add("large", ControlState("NOT_ASSESSED"))
    fake.add("medium", ControlState("NOT_ASSESSED"))
    fake.scope = {"small": 10, "large": 500, "medium": 60}

    assert [row.control_id for row in _collect(fake)] == ["large", "medium", "small"]


def test_continuous_mode_projects_from_observed_runs() -> None:
    fake = FakeAssurance(Framework(FRAMEWORK.name, FRAMEWORK.version, "CONTINUOUS"))
    fake.add("1.1", ControlState("NOT_ASSESSED"))
    fake.runs = {"1.1": 14}

    (row,) = _collect(fake, lookback_days=7)

    assert row.runs_per_month == pytest.approx(61.0)


def test_shared_evidence_is_downloaded_once() -> None:
    fake = FakeAssurance()
    fake.add("1.1", ControlState("NOT_ASSESSED"))
    fake.add("1.2", ControlState("NOT_ASSESSED"))
    policy = {"evidenceId": "ev-1", "version": 2}
    fake.linked = {"1.1": [policy], "1.2": [policy]}
    fake.content[("ev-1", 2)] = b"x" * 2048

    rows = _collect(fake, documents=True)

    assert [row.document_bytes for row in rows] == [2048, 2048]
    assert fake.downloads == 1


def test_unreadable_control_is_left_out_and_reported() -> None:
    fake = FakeAssurance()
    fake.add("1.1", ControlState("NOT_ASSESSED"))
    fake.add("1.2", ControlState("NOT_ASSESSED"))
    fake.broken = {"1.1"}

    report = usage.collect(cast(Assurance, fake), "payments")

    assert [row.control_id for row in report.rows] == ["1.2"]
    assert report.errors == ["1.1: ConflictException"]


def test_billed_apus_reads_every_page(cost_explorer: tuple[Any, Stubber]) -> None:
    client, stubber = cost_explorer
    usage_type = "USE1-ComplianceAutomation-Basic-Assessments"

    def page(day: str, amount: str, token: str | None) -> dict[str, Any]:
        group = {"Keys": [usage_type], "Metrics": {"UsageQuantity": {"Amount": amount, "Unit": "APU"}}}
        other = {
            "Keys": ["USE1-Requests-Tier1"],
            "Metrics": {"UsageQuantity": {"Amount": "9", "Unit": "N/A"}},
        }
        body: dict[str, Any] = {
            "ResultsByTime": [{"TimePeriod": {"Start": day, "End": day}, "Groups": [other, group]}]
        }
        if token:
            body["NextPageToken"] = token
        return body

    stubber.add_response("get_cost_and_usage", page("2026-12-01", "12.5", "next"))
    stubber.add_response("get_cost_and_usage", page("2026-12-02", "0", None))

    billed = usage.billed_apus(client, date(2026, 12, 1), date(2026, 12, 3))

    assert billed == {"2026-12-01": {usage_type: 12.5}}


def test_render_shows_totals() -> None:
    rows = [
        usage.ControlUsage("f", "1", "1.1", "", "automated-scan", "SCHEDULED", 200, "journal", None, 30.5)
    ]
    text = usage.render(rows, 0.10)
    assert "1 control, 61.0 APU/month, about $6.10" in text


def test_render_shows_the_unrounded_formula() -> None:
    rows = [usage.ControlUsage("f", "1", "1.1", "", "automated-scan", "SCHEDULED", 3, "journal", None, 30.5)]
    text = usage.render(rows, 0.10)
    assert "1 control, 30.5 APU/month, about $3.05" in text
    assert "with no rounding: 0.9 APU/month, about $0.09" in text
