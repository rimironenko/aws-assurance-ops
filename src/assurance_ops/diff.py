"""Compare two archived snapshots of the same control."""

from __future__ import annotations

import json
from typing import Any

from assurance_ops.archiver import Sink, SnapshotError, read_manifest

_IDENTITY = ("environmentId", "project", "framework", "frameworkVersion", "controlId")


def diff(older: Sink, newer: Sink) -> dict[str, Any]:
    """What changed between two snapshots. Each sink is rooted at one snapshot."""
    before, after = _load(older), _load(newer)
    if before["identity"] != after["identity"]:
        raise SnapshotError("the two snapshots are of different controls")
    return {
        "outcomePercentage": {"from": before["percentage"], "to": after["percentage"]},
        "assessmentStatus": {"from": before["status"], "to": after["status"]},
        "requirements": _requirement_changes(before["requirements"], after["requirements"]),
        "evidence": _evidence_changes(before["evidence"], after["evidence"]),
        "warnings": before["warnings"] + after["warnings"],
    }


def render(changes: dict[str, Any]) -> str:
    pct, status = changes["outcomePercentage"], changes["assessmentStatus"]
    lines = [
        f"outcome: {_show(pct['from'])} -> {_show(pct['to'])}",
        f"status:  {status['from']} -> {status['to']}",
    ]
    for item in changes["requirements"]:
        lines.append(f"requirement {item['requirementId']}: {item['from']} -> {item['to']}")
    for item in changes["evidence"]:
        lines.append(f"evidence {item['evidenceId']}: {item['change']}")
    if not changes["requirements"] and not changes["evidence"]:
        lines.append("no requirement or evidence changes")
    lines.extend(f"warning: {text}" for text in changes["warnings"])
    return "\n".join(lines)


def _load(snapshot: Sink) -> dict[str, Any]:
    manifest = read_manifest(snapshot)
    assessment = json.loads(snapshot.read("assessment.json"))
    control = json.loads(snapshot.read("control-status.json"))

    hashes = {entry["path"]: entry["sha256"] for entry in manifest["files"]}
    evidence: dict[str, dict[int, str]] = {}
    for item in manifest.get("evidence", []):
        evidence.setdefault(item["evidenceId"], {})[item["version"]] = hashes[item["path"]]

    warnings = []
    described = manifest.get("controlStatusAssessmentId")
    if described != manifest.get("assessmentId"):
        warnings.append(
            f"requirement statuses in snapshot {manifest.get('assessmentId')} were read "
            f"when the control's latest assessment was {described}"
        )
    return {
        "identity": tuple(manifest.get(name) for name in _IDENTITY),
        "percentage": assessment.get("outcomePercentage"),
        "status": assessment.get("status"),
        "requirements": {
            item["requirementId"]: item["status"] for item in control.get("requirementStatuses", [])
        },
        "evidence": evidence,
        "warnings": warnings,
    }


def _requirement_changes(before: dict[str, str], after: dict[str, str]) -> list[dict[str, str]]:
    changes = []
    for requirement in sorted(before.keys() | after.keys()):
        old, new = before.get(requirement, "absent"), after.get(requirement, "absent")
        if old != new:
            changes.append({"requirementId": requirement, "from": old, "to": new})
    return changes


def _evidence_changes(
    before: dict[str, dict[int, str]], after: dict[str, dict[int, str]]
) -> list[dict[str, str]]:
    changes = []
    for evidence_id in sorted(before.keys() | after.keys()):
        old, new = before.get(evidence_id), after.get(evidence_id)
        if old is None:
            changes.append({"evidenceId": evidence_id, "change": "added"})
        elif new is None:
            changes.append({"evidenceId": evidence_id, "change": "removed"})
        elif set(old.values()) != set(new.values()):
            versions = f"{_versions(old)} -> {_versions(new)}"
            changes.append({"evidenceId": evidence_id, "change": f"content changed ({versions})"})
    return changes


def _versions(versions: dict[int, str]) -> str:
    return ", ".join(f"v{number}" for number in sorted(versions))


def _show(value: float | None) -> str:
    return "-" if value is None else f"{value:g}%"
