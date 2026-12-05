from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from botocore.stub import Stubber

from assurance_ops import poller
from assurance_ops.client import Assurance
from assurance_ops.models import ControlState

from .fakes import FakeAssurance

SUBJECT = {"project": "payments", "controlId": "1.1"}


def _state(
    status: str = "COMPLIANT",
    percentage: float | None = 100.0,
    assessment: str | None = "a-1",
    assessment_status: str | None = "FINISHED",
    **requirements: str,
) -> ControlState:
    return ControlState(status, percentage, assessment, assessment_status, requirements)


def _after(previous: ControlState, current: ControlState) -> list[poller.Event]:
    _, stored = poller.compare(None, previous, SUBJECT)
    events, _ = poller.compare(stored, current, SUBJECT)
    return events


def test_first_poll_records_a_baseline_without_events() -> None:
    events, stored = poller.compare(None, _state(), SUBJECT)
    assert events == []
    assert stored["reported"] == "a-1"


def test_unchanged_control_is_silent() -> None:
    assert _after(_state(r1="met"), _state(r1="met")) == []


def test_new_assessment_is_reported_once() -> None:
    _, stored = poller.compare(None, _state(), SUBJECT)
    first, stored = poller.compare(stored, _state(assessment="a-2"), SUBJECT)
    second, _ = poller.compare(stored, _state(assessment="a-2"), SUBJECT)

    assert [event.detail_type for event in first] == [poller.FINISHED]
    assert first[0].detail["assessmentId"] == "a-2"
    assert second == []


def test_running_assessment_is_not_reported() -> None:
    assert _after(_state(), _state(assessment="a-2", assessment_status="IN_PROGRESS")) == []


def test_run_in_progress_at_the_first_poll_is_reported_when_it_ends() -> None:
    events = _after(
        _state(assessment="a-2", assessment_status="IN_PROGRESS"),
        _state("NEEDS_ATTENTION", 50.0, "a-2", "NEEDS_ATTENTION"),
    )
    assert poller.FINISHED in [event.detail_type for event in events]


def test_regression_is_measured_from_before_the_run_started() -> None:
    _, stored = poller.compare(None, _state(r1="met"), SUBJECT)
    _, stored = poller.compare(stored, ControlState("NOT_ASSESSED", None, "a-2", "IN_PROGRESS"), SUBJECT)
    events, _ = poller.compare(
        stored, _state("NEEDS_ATTENTION", 0.0, "a-2", "NEEDS_ATTENTION", r1="not_met"), SUBJECT
    )

    assert [event.detail_type for event in events] == [poller.FINISHED, poller.REGRESSED]
    assert events[1].detail["previousOutcomePercentage"] == 100.0


def test_failed_run_is_reported_as_failed_not_regressed() -> None:
    events = _after(_state(), _state(assessment="a-2", assessment_status="ERROR"))
    assert [event.detail_type for event in events] == [poller.FAILED]


def test_requirement_moving_down_is_a_regression() -> None:
    events = _after(
        _state(r1="met", r2="met"),
        _state("NEEDS_ATTENTION", 75.0, "a-2", "NEEDS_ATTENTION", r1="met", r2="partial"),
    )

    assert [event.detail_type for event in events] == [poller.FINISHED, poller.REGRESSED]
    assert events[1].detail["requirements"] == [{"requirementId": "r2", "from": "met", "to": "partial"}]
    assert events[1].detail["previousOutcomePercentage"] == 100.0


def test_percentage_drop_alone_is_a_regression() -> None:
    events = _after(_state("NEEDS_ATTENTION", 80.0), _state("NEEDS_ATTENTION", 60.0))
    assert [event.detail_type for event in events] == [poller.REGRESSED]


def test_improvement_is_not_a_regression() -> None:
    events = _after(
        _state("NEEDS_ATTENTION", 50.0, r1="not_met"),
        _state("COMPLIANT", 100.0, "a-2", r1="met"),
    )
    assert [event.detail_type for event in events] == [poller.FINISHED]


def test_requirement_leaving_scope_is_not_a_regression() -> None:
    assert _after(_state(r1="met"), _state(r1="not_applicable")) == []


def test_events_never_carry_rationale(tmp_path: Path) -> None:
    fake = FakeAssurance()
    fake.add("1.1", _state(r1="met"))
    store = poller.FileStore(tmp_path / "state.json")
    poller.poll(cast(Assurance, fake), ["payments"], store).commit(store)
    fake.states["1.1"] = _state("NEEDS_ATTENTION", 0.0, "a-2", "NEEDS_ATTENTION", r1="not_met")
    events = poller.poll(cast(Assurance, fake), ["payments"], store).events

    assert len(events) == 2
    allowed = {
        "environmentId", "framework", "frameworkVersion", "project", "controlId",
        "assessmentId", "assessmentStatus", "controlStatus",
        "previousControlStatus", "outcomePercentage", "previousOutcomePercentage", "requirements",
    }  # fmt: skip
    for event in events:
        assert set(event.detail) <= allowed


def test_poll_keeps_state_between_runs(tmp_path: Path) -> None:
    fake = FakeAssurance()
    fake.add("1.1", _state())
    path = tmp_path / "state.json"

    store = poller.FileStore(path)
    first = poller.poll(cast(Assurance, fake), ["payments"], store)
    assert first.events == []
    first.commit(store)
    store.flush()

    fake.states["1.1"] = _state(assessment="a-2")
    events = poller.poll(cast(Assurance, fake), ["payments"], poller.FileStore(path)).events

    assert len(events) == 1
    assert events[0].detail["environmentId"] == "env-1234"
    assert events[0].detail["framework"] == "AWS:CIS-AWS-Benchmark"


def test_uncommitted_poll_reports_the_same_events_again(tmp_path: Path) -> None:
    fake = FakeAssurance()
    fake.add("1.1", _state())
    store = poller.FileStore(tmp_path / "state.json")
    poller.poll(cast(Assurance, fake), ["payments"], store).commit(store)

    fake.states["1.1"] = _state(assessment="a-2")
    lost = poller.poll(cast(Assurance, fake), ["payments"], store)
    again = poller.poll(cast(Assurance, fake), ["payments"], store)

    assert lost.events == again.events != []


def test_unreadable_control_does_not_stop_the_poll(tmp_path: Path) -> None:
    fake = FakeAssurance()
    fake.add("1.1", _state())
    fake.add("1.2", _state())
    store = poller.FileStore(tmp_path / "state.json")
    poller.poll(cast(Assurance, fake), ["payments"], store).commit(store)

    fake.broken = {"1.1"}
    fake.states["1.2"] = _state(assessment="a-2")
    result = poller.poll(cast(Assurance, fake), ["payments"], store)

    assert [event.detail["controlId"] for event in result.events] == ["1.2"]
    assert result.errors == ["payments 1.1: ConflictException"]


def test_unchanged_controls_are_not_written_back(tmp_path: Path) -> None:
    fake = FakeAssurance()
    fake.add("1.1", _state())
    store = poller.FileStore(tmp_path / "state.json")
    poller.poll(cast(Assurance, fake), ["payments"], store).commit(store)

    assert poller.poll(cast(Assurance, fake), ["payments"], store).states == {}


def test_dynamo_store_round_trip() -> None:
    class Table:
        def __init__(self) -> None:
            self.items: dict[str, dict[str, Any]] = {}

        def get_item(self, Key: dict[str, str]) -> dict[str, Any]:
            item = self.items.get(Key["pk"])
            return {"Item": item} if item else {}

        def put_item(self, Item: dict[str, Any]) -> None:
            self.items[Item["pk"]] = Item

    store = poller.DynamoStore(Table())
    assert store.load("k") is None
    store.save("k", {"percentage": 87.5, "reported": None})
    assert store.load("k") == {"percentage": 87.5, "reported": None}


def test_publish_sends_batches_of_ten(eventbridge: tuple[Any, Stubber]) -> None:
    client, stubber = eventbridge
    events = [poller.Event(poller.FINISHED, {"controlId": str(n)}) for n in range(12)]

    def entries(numbers: range) -> dict[str, Any]:
        return {
            "Entries": [
                {
                    "Source": "assurance-ops",
                    "DetailType": "Assessment Finished",
                    "Detail": json.dumps({"controlId": str(n)}),
                    "EventBusName": "audit",
                }
                for n in numbers
            ]
        }

    stubber.add_response("put_events", {"FailedEntryCount": 0, "Entries": []}, entries(range(10)))
    stubber.add_response("put_events", {"FailedEntryCount": 1, "Entries": []}, entries(range(10, 12)))

    assert poller.publish(client, events, "audit") == 1


def test_published_entry_shape(eventbridge: tuple[Any, Stubber]) -> None:
    client, stubber = eventbridge
    detail = {"controlId": "1.1"}
    stubber.add_response(
        "put_events",
        {"FailedEntryCount": 0, "Entries": []},
        {
            "Entries": [
                {
                    "Source": "assurance-ops",
                    "DetailType": "Assessment Finished",
                    "Detail": json.dumps(detail),
                    "EventBusName": "default",
                }
            ]
        },
    )

    assert poller.publish(client, [poller.Event(poller.FINISHED, detail)]) == 0


def test_corrupt_state_file_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"env#payments": ')
    with pytest.raises(poller.StateError, match=r"state\.json"):
        poller.FileStore(path)
