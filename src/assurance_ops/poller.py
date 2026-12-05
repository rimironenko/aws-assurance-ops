"""Detect finished assessments and regressed controls by comparing stored state.

AWS Assurance publishes no events, so each poll reads the status of every
control and compares it with what the previous poll stored.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from botocore.exceptions import ClientError

from assurance_ops.client import FAILED_STATUSES, TERMINAL_STATUSES, Assurance
from assurance_ops.files import write_atomic
from assurance_ops.models import ControlKey, ControlState

SOURCE = "assurance-ops"
FINISHED = "Assessment Finished"
FAILED = "Assessment Failed"
REGRESSED = "Control Regressed"

# not_applicable is left out: a requirement moving in or out of scope is not a regression.
_RANK = {"met": 2, "partial": 1, "not_met": 0, "unable_to_assess": 0}


@dataclass(frozen=True)
class Event:
    detail_type: str
    detail: dict[str, Any]


class StateStore(Protocol):
    def load(self, key: str) -> dict[str, Any] | None: ...
    def save(self, key: str, state: dict[str, Any]) -> None: ...


class StateError(Exception):
    """The local state file cannot be read."""


class FileStore:
    """State in one JSON file, for running the poller from a terminal."""

    def __init__(self, path: Path) -> None:
        self._path = path
        try:
            self._data: dict[str, dict[str, Any]] = json.loads(path.read_text()) if path.exists() else {}
        except ValueError as error:
            raise StateError(f"{path} is not a valid state file: {error}") from error

    def load(self, key: str) -> dict[str, Any] | None:
        return self._data.get(key)

    def save(self, key: str, state: dict[str, Any]) -> None:
        self._data[key] = state

    def flush(self) -> None:
        write_atomic(self._path, (json.dumps(self._data, indent=2, sort_keys=True) + "\n").encode())


class DynamoStore:
    def __init__(self, table: Any) -> None:
        self._table = table

    def load(self, key: str) -> dict[str, Any] | None:
        item = self._table.get_item(Key={"pk": key}).get("Item")
        return json.loads(item["state"]) if item else None

    def save(self, key: str, state: dict[str, Any]) -> None:
        self._table.put_item(Item={"pk": key, "state": json.dumps(state, sort_keys=True)})


def stored_state(state: ControlState, reported: str | None) -> dict[str, Any]:
    return {
        "status": state.status,
        "percentage": state.percentage,
        "requirements": state.requirements,
        "reported": reported,
    }


def compare(
    previous: dict[str, Any] | None, state: ControlState, subject: dict[str, str]
) -> tuple[list[Event], dict[str, Any]]:
    """Events for one control, and the state to store for the next poll."""
    running = state.assessment_status is not None and state.assessment_status not in TERMINAL_STATUSES
    if previous is None:
        # The first poll records a baseline. Reporting every control as newly
        # finished would flood whatever is listening. A run that is still going
        # is left unreported so that its end produces an event.
        return [], stored_state(state, None if running else state.assessment_id)
    if running:
        # Keep the last settled state as the baseline while a run is in progress.
        return [], previous

    events = []
    reported = previous.get("reported")
    if state.assessment_id and state.assessment_id != reported:
        reported = state.assessment_id
        failed = state.assessment_status in FAILED_STATUSES
        events.append(
            Event(
                FAILED if failed else FINISHED,
                {
                    **subject,
                    "assessmentId": state.assessment_id,
                    "assessmentStatus": state.assessment_status,
                    "controlStatus": state.status,
                    "outcomePercentage": state.percentage,
                    "previousOutcomePercentage": previous.get("percentage"),
                },
            )
        )

    reasons = _regressions(previous, state)
    if reasons is not None:
        events.append(
            Event(
                REGRESSED,
                {
                    **subject,
                    "assessmentId": state.assessment_id,
                    "controlStatus": state.status,
                    "previousControlStatus": previous.get("status"),
                    "outcomePercentage": state.percentage,
                    "previousOutcomePercentage": previous.get("percentage"),
                    "requirements": reasons,
                },
            )
        )
    return events, stored_state(state, reported)


def _regressions(previous: dict[str, Any], state: ControlState) -> list[dict[str, str]] | None:
    """Requirement changes behind a regression, or None if the control did not regress."""
    changes = []
    before = previous.get("requirements", {})
    for requirement, status in sorted(state.requirements.items()):
        old = before.get(requirement)
        if old in _RANK and status in _RANK and _RANK[status] < _RANK[old]:
            changes.append({"requirementId": requirement, "from": old, "to": status})

    old_pct, new_pct = previous.get("percentage"), state.percentage
    dropped = old_pct is not None and new_pct is not None and new_pct < old_pct
    lost_compliance = previous.get("status") == "COMPLIANT" and state.status == "NEEDS_ATTENTION"
    if changes or dropped or lost_compliance:
        return changes
    return None


@dataclass
class PollResult:
    events: list[Event] = field(default_factory=list)
    states: dict[str, dict[str, Any]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)

    def commit(self, store: StateStore) -> None:
        for key, state in self.states.items():
            store.save(key, state)


def poll(assurance: Assurance, projects: list[str], store: StateStore) -> PollResult:
    """Compare every control with stored state.

    Nothing is written to the store. Call `commit` once the events have been
    delivered, so a failed delivery is reported again on the next poll. A
    control that cannot be read is listed in `errors` and keeps its old state.
    """
    result = PollResult()
    for project in projects:
        for framework in assurance.enabled_frameworks(project):
            for control in assurance.controls(framework):
                key = control.key
                store_key = _store_key(assurance.environment_id, project, key)
                subject = {
                    "environmentId": assurance.environment_id,
                    "project": project,
                    **key.params(),
                }
                try:
                    state = assurance.control_state(project, key)
                except ClientError as error:
                    result.errors.append(f"{project} {key.control_id}: {error.response['Error']['Code']}")
                    continue
                previous = store.load(store_key)
                found, new = compare(previous, state, subject)
                if new != previous:
                    result.states[store_key] = new
                result.events.extend(found)
    return result


def _store_key(environment_id: str, project: str, key: ControlKey) -> str:
    return "#".join((environment_id, project, key.framework, key.version, key.control_id))


def publish(events_client: Any, events: list[Event], bus: str = "default") -> int:
    """Send events to EventBridge. Returns how many entries were rejected."""
    rejected = 0
    entries = [
        {
            "Source": SOURCE,
            "DetailType": event.detail_type,
            "Detail": json.dumps(event.detail),
            "EventBusName": bus,
        }
        for event in events
    ]
    for start in range(0, len(entries), 10):
        response = events_client.put_events(Entries=entries[start : start + 10])
        rejected += response.get("FailedEntryCount", 0)
    return rejected
