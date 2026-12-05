"""An in-memory stand-in for the Assurance client wrapper."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from typing import Any

from botocore.exceptions import ClientError

from assurance_ops.client import Control
from assurance_ops.models import ControlKey, ControlState, Framework

FRAMEWORK = Framework("AWS:CIS-AWS-Benchmark", "3.0", "SCHEDULED")


def control_key(control_id: str) -> ControlKey:
    return ControlKey(FRAMEWORK.name, FRAMEWORK.version, control_id)


class FakeAssurance:
    environment_id = "env-1234"

    def __init__(self, framework: Framework = FRAMEWORK) -> None:
        self.framework = framework
        self.listed: list[Control] = []
        self.states: dict[str, ControlState] = {}
        self.journals: dict[str, list[dict[str, Any]]] = {}
        self.scope: dict[str, int] = {}
        self.runs: dict[str, int] = {}
        self.linked: dict[str, list[dict[str, Any]]] = {}
        self.annotated: dict[str, list[dict[str, Any]]] = {}
        self.metadata: dict[tuple[str, int], dict[str, Any]] = {}
        self.content: dict[tuple[str, int], bytes] = {}
        self.downloads = 0
        self.broken: set[str] = set()

    def add(self, control_id: str, state: ControlState, workflow: str = "automated-scan") -> ControlKey:
        key = control_key(control_id)
        self.listed.append(Control(key, f"Control {control_id}", workflow))
        self.states[control_id] = state
        return key

    def projects(self) -> list[str]:
        return ["payments"]

    def enabled_frameworks(self, project: str) -> list[Framework]:
        return [self.framework]

    def controls(self, framework: Framework) -> Iterator[Control]:
        return iter(self.listed)

    def control_state(self, project: str, key: ControlKey) -> ControlState:
        if key.control_id in self.broken:
            error = {"Error": {"Code": "ConflictException", "Message": "busy"}}
            raise ClientError(error, "GetControlStatus")
        return self.states[key.control_id]

    def control_status(self, project: str, key: ControlKey) -> dict[str, Any]:
        state = self.states[key.control_id]
        return {
            "controlId": key.control_id,
            "status": state.status,
            "outcomePercentage": state.percentage,
            "lastAssessmentId": state.assessment_id,
            "lastAssessmentStatus": state.assessment_status,
            "requirementStatuses": [
                {"requirementId": ident, "status": status} for ident, status in state.requirements.items()
            ],
        }

    def control_resource_count(self, project: str, key: ControlKey) -> int:
        return self.scope.get(key.control_id, 0)

    def assessments_since(self, project: str, key: ControlKey, since: datetime) -> int:
        return self.runs.get(key.control_id, 0)

    def journal(self, project: str, key: ControlKey, assessment_id: str) -> list[dict[str, Any]]:
        return self.journals.get(assessment_id, [])

    def assessment(self, project: str, key: ControlKey, assessment_id: str) -> dict[str, Any]:
        state = self.states[key.control_id]
        return {
            "assessmentId": assessment_id,
            "controlId": key.control_id,
            "status": state.assessment_status,
            "outcomePercentage": state.percentage,
            "result": '{"schemaVersion": 1, "summary": "ok"}',
        }

    def annotations(self, project: str, key: ControlKey, assessment_id: str) -> list[dict[str, Any]]:
        return self.annotated.get(assessment_id, [])

    def evidence_for_control(self, project: str, key: ControlKey) -> list[dict[str, Any]]:
        return self.linked.get(key.control_id, [])

    def evidence(self, project: str, evidence_id: str, version: int | None = None) -> dict[str, Any]:
        assert version is not None
        return self.metadata[(evidence_id, version)]

    def evidence_content(
        self, project: str, evidence_id: str, version: int | None = None
    ) -> tuple[bytes, str]:
        assert version is not None
        self.downloads += 1
        return self.content[(evidence_id, version)], "application/pdf"


def scan_plan(scoped: int, reads: int | None = None) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "schemaVersion": 3,
        "totals": {"projectResourceCount": scoped + 1, "scopedResourceCount": scoped},
    }
    if reads is not None:
        plan["readCounts"] = {"total": reads + 1, "read": reads, "absent": 1, "unreadable": 0, "deleted": 0}
    return {"recordId": f"plan-{scoped}", "recordType": "executed_scan_plan", "content": json.dumps(plan)}
