"""Estimate Assurance Processing Unit usage per control.

The service does not return usage through its API. The estimate is built from
how many resources the last run of each control had in scope, billed in whole
batches of 100 with at least one APU for every run. It is meant to be checked
against billed usage with `reconcile`.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError

from assurance_ops.client import Assurance, Control
from assurance_ops.models import ControlKey, Framework

RESOURCES_PER_APU = 100
RUNS_PER_MONTH = 30.5
# Pricing page: uploaded artifacts count as 10 resources per KB.
RESOURCES_PER_KB = 10
USAGE_TYPE_SUFFIX = "ComplianceAutomation-Basic-Assessments"


@dataclass
class ControlUsage:
    framework: str
    version: str
    control_id: str
    title: str
    workflow: str
    mode: str
    resources: int
    source: str
    document_bytes: int | None
    runs_per_month: float
    reads: int | None = None

    @property
    def document_resources(self) -> float:
        if self.document_bytes is None:
            return 0.0
        return self.document_bytes / 1024 * RESOURCES_PER_KB

    @property
    def formula_apus_per_run(self) -> float:
        """The pricing page formula, with no rounding."""
        return (self.resources + self.document_resources) / RESOURCES_PER_APU

    @property
    def apus_per_run(self) -> int:
        """What a run is billed: whole batches of 100 resources, and never less than one.

        Bills seen so far charge one APU even for a run with nothing in scope.
        """
        return max(1, math.ceil(self.formula_apus_per_run))

    @property
    def monthly_apus(self) -> float:
        return self.apus_per_run * self.runs_per_month

    @property
    def monthly_formula_apus(self) -> float:
        return self.formula_apus_per_run * self.runs_per_month

    def as_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row["apus_per_run"] = self.apus_per_run
        row["monthly_apus"] = round(self.monthly_apus, 2)
        row["formula_apus_per_run"] = round(self.formula_apus_per_run, 4)
        row["monthly_formula_apus"] = round(self.monthly_formula_apus, 2)
        return row


@dataclass
class UsageReport:
    rows: list[ControlUsage] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def scan_counts(records: list[dict[str, Any]]) -> tuple[int, int | None] | None:
    """Resources in scope for the run and resource reads it made, from its journal.

    A run that scanned leaves an executed_scan_plan record. `totals.scopedResourceCount`
    is the number of resources the control applied to, and `readCounts.read` is how many
    reads the scan steps made, which is higher when a resource is read by several steps.
    Returns None when the run has no scan plan, which is normal for document controls.
    """
    scoped, reads, found, any_reads = 0, 0, False, False
    for record in records:
        if record.get("recordType") != "executed_scan_plan":
            continue
        try:
            plan = json.loads(record.get("content") or "")
        except ValueError:
            continue
        if not isinstance(plan, dict):
            continue
        totals, counts = plan.get("totals"), plan.get("readCounts")
        count = totals.get("scopedResourceCount") if isinstance(totals, dict) else None
        if not isinstance(count, int):
            continue
        scoped += count
        found = True
        if isinstance(counts, dict) and isinstance(counts.get("read"), int):
            reads += counts["read"]
            any_reads = True
    return (scoped, reads if any_reads else None) if found else None


def collect(
    assurance: Assurance,
    project: str,
    *,
    documents: bool = False,
    lookback_days: int = 7,
    now: datetime | None = None,
) -> UsageReport:
    """Usage per control. A control that cannot be read is listed in `errors` and left out."""
    if lookback_days < 1:
        raise ValueError("lookback_days must be at least 1")
    since = (now or datetime.now(UTC)) - timedelta(days=lookback_days)
    sizes: dict[tuple[str, int], int] = {}
    report = UsageReport()
    for framework in assurance.enabled_frameworks(project):
        for control in assurance.controls(framework):
            try:
                row = _control_usage(
                    assurance, project, framework, control, documents, since, lookback_days, sizes
                )
            except ClientError as error:
                report.errors.append(f"{control.key.control_id}: {error.response['Error']['Code']}")
                continue
            report.rows.append(row)
    report.rows.sort(key=lambda row: (row.monthly_apus, row.monthly_formula_apus), reverse=True)
    return report


def _control_usage(
    assurance: Assurance,
    project: str,
    framework: Framework,
    control: Control,
    documents: bool,
    since: datetime,
    lookback_days: int,
    sizes: dict[tuple[str, int], int],
) -> ControlUsage:
    key = control.key
    state = assurance.control_state(project, key)

    resources: int | None = None
    reads: int | None = None
    source = "none"
    if state.assessment_id:
        counts = scan_counts(assurance.journal(project, key, state.assessment_id))
        if counts is not None:
            resources, reads = counts
            source = "journal"
    if resources is None and control.workflow != "document":
        resources = assurance.control_resource_count(project, key)
        source = "scope"

    if framework.mode == "CONTINUOUS":
        observed = assurance.assessments_since(project, key, since)
        runs_per_month = observed * RUNS_PER_MONTH / lookback_days
    else:
        runs_per_month = RUNS_PER_MONTH

    return ControlUsage(
        framework=key.framework,
        version=key.version,
        control_id=key.control_id,
        title=control.title,
        workflow=control.workflow,
        mode=framework.mode,
        resources=resources or 0,
        source=source,
        document_bytes=_document_bytes(assurance, project, key, sizes) if documents else None,
        runs_per_month=runs_per_month,
        reads=reads,
    )


def _document_bytes(
    assurance: Assurance, project: str, key: ControlKey, sizes: dict[tuple[str, int], int]
) -> int:
    total = 0
    for item in assurance.evidence_for_control(project, key):
        ident = (item["evidenceId"], item["version"])
        if ident not in sizes:
            content, _ = assurance.evidence_content(project, *ident)
            sizes[ident] = len(content)
        total += sizes[ident]
    return total


def billed_apus(ce_client: Any, start: date, end: date) -> dict[str, dict[str, float]]:
    """Billed APUs per day and usage type from Cost Explorer. `end` is exclusive."""
    days: dict[str, dict[str, float]] = {}
    params: dict[str, Any] = {
        "TimePeriod": {"Start": start.isoformat(), "End": end.isoformat()},
        "Granularity": "DAILY",
        "Metrics": ["UsageQuantity"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "USAGE_TYPE"}],
    }
    while True:
        response = ce_client.get_cost_and_usage(**params)
        for result in response["ResultsByTime"]:
            day = result["TimePeriod"]["Start"]
            for group in result.get("Groups", []):
                # The usage type carries a Region prefix, and Cost Explorer cannot filter
                # a dimension by suffix, so every usage type is read and matched here.
                if not group["Keys"][0].endswith(USAGE_TYPE_SUFFIX):
                    continue
                amount = float(group["Metrics"]["UsageQuantity"]["Amount"])
                if amount:
                    days.setdefault(day, {})[group["Keys"][0]] = amount
        token = response.get("NextPageToken")
        if not token:
            return days
        params["NextPageToken"] = token


def render(rows: list[ControlUsage], price_per_apu: float) -> str:
    header = ("CONTROL", "TYPE", "RESOURCES", "FROM", "DOC KB", "APU/RUN", "RUNS/MO", "APU/MO", "USD/MO")
    table = [header]
    for row in rows:
        doc_kb = "-" if row.document_bytes is None else f"{row.document_bytes / 1024:.1f}"
        table.append(
            (
                row.control_id,
                row.workflow or "-",
                str(row.resources),
                row.source,
                doc_kb,
                str(row.apus_per_run),
                f"{row.runs_per_month:.1f}",
                f"{row.monthly_apus:.1f}",
                f"{row.monthly_apus * price_per_apu:.2f}",
            )
        )
    widths = [max(len(line[i]) for line in table) for i in range(len(header))]
    lines = [
        "  ".join(
            cell.ljust(width) if i == 0 else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(line, widths, strict=True))
        )
        for line in table
    ]
    total = sum(row.monthly_apus for row in rows)
    formula = sum(row.monthly_formula_apus for row in rows)
    lines.append("")
    noun = "control" if len(rows) == 1 else "controls"
    lines.append(f"{len(rows)} {noun}, {total:.1f} APU/month, about ${total * price_per_apu:.2f}")
    lines.append(
        f"By the pricing page formula, with no rounding: {formula:.1f} APU/month, "
        f"about ${formula * price_per_apu:.2f}"
    )
    return "\n".join(lines)
