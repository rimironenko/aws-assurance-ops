from __future__ import annotations

from typing import Any

import pytest

from assurance_ops import archiver, handlers

from .conftest import ENVIRONMENT_ARN


def test_project_names_are_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSURANCE_PROJECTS", "payments, billing ,")
    assert handlers._projects() == ["payments", "billing"]
    monkeypatch.setenv("ASSURANCE_PROJECTS", "")
    assert handlers._projects() == []


def test_archive_ignores_events_for_another_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSURANCE_ENVIRONMENT", ENVIRONMENT_ARN)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("nothing should be archived")

    monkeypatch.setattr(archiver, "archive", unexpected)

    assert handlers.archive({"detail": {"environmentId": "env-other"}}, None) == {"snapshot": None}


def test_archive_ignores_projects_the_stack_does_not_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSURANCE_ENVIRONMENT", ENVIRONMENT_ARN)
    monkeypatch.setenv("ASSURANCE_PROJECTS", "payments")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def unexpected(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("nothing should be archived")

    monkeypatch.setattr(archiver, "archive", unexpected)

    event = {"detail": {"environmentId": "env-1234", "project": "billing"}}
    assert handlers.archive(event, None) == {"snapshot": None}
