"""AWS Lambda entry points. Configuration comes from environment variables."""

from __future__ import annotations

import logging
import os
from typing import Any

import boto3

from assurance_ops import archiver, poller
from assurance_ops.client import Assurance
from assurance_ops.models import ControlKey

log = logging.getLogger()
log.setLevel(logging.INFO)


def _projects() -> list[str]:
    names = os.environ.get("ASSURANCE_PROJECTS", "").split(",")
    return [name.strip() for name in names if name.strip()]


def poll(event: dict[str, Any], context: Any) -> dict[str, int]:
    session = boto3.Session()
    assurance = Assurance.connect(session, os.environ["ASSURANCE_ENVIRONMENT"])
    store = poller.DynamoStore(session.resource("dynamodb").Table(os.environ["STATE_TABLE"]))

    result = poller.poll(assurance, _projects() or assurance.projects(), store)
    rejected = poller.publish(session.client("events"), result.events)
    if rejected:
        # State is left as it was, so the next run reports these events again.
        raise RuntimeError(f"EventBridge rejected {rejected} of {len(result.events)} event(s)")
    result.commit(store)
    log.info("published %d event(s)", len(result.events))
    if result.errors:
        # Raised after the commit so the failure shows in the function's error metric.
        raise RuntimeError(f"{len(result.errors)} control(s) could not be read: {result.errors[:10]}")
    return {"events": len(result.events)}


def archive(event: dict[str, Any], context: Any) -> dict[str, str | None]:
    detail = event["detail"]
    session = boto3.Session()
    assurance = Assurance.connect(session, os.environ["ASSURANCE_ENVIRONMENT"])
    if detail.get("environmentId") != assurance.environment_id:
        log.info("ignoring an event for another environment")
        return {"snapshot": None}
    # Anyone who can put events on the bus can send this source, so stay within the stack's projects.
    projects = _projects()
    if projects and detail.get("project") not in projects:
        log.warning("ignoring an event for a project this stack does not watch")
        return {"snapshot": None}
    sink = archiver.S3Sink(session.client("s3"), os.environ["ARCHIVE_BUCKET"])
    key = ControlKey(detail["framework"], detail["frameworkVersion"], detail["controlId"])

    prefix = archiver.archive(
        assurance,
        sink,
        detail["project"],
        key,
        detail["assessmentId"],
        journal=os.environ.get("ARCHIVE_JOURNAL", "") == "true",
    )
    log.info("snapshot %s", prefix or "already archived")
    return {"snapshot": prefix}
