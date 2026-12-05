from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import cast

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from assurance_ops import archiver, diff
from assurance_ops.client import Assurance
from assurance_ops.models import ControlState

from .fakes import FakeAssurance, control_key

POLICY = b"%PDF-1.7 access control policy"


def _fake(content: bytes = POLICY, checksum: str | None = None) -> FakeAssurance:
    fake = FakeAssurance()
    fake.add("1.1", ControlState("COMPLIANT", 100.0, "a-1", "FINISHED", {"r1": "met"}))
    fake.annotated["a-1"] = [{"evidenceId": "ev-1", "evidenceVersion": 2}]
    fake.metadata[("ev-1", 2)] = {
        "evidenceId": "ev-1",
        "version": 2,
        "title": "Access policy",
        "checksum": checksum or hashlib.sha256(content).hexdigest(),
    }
    fake.content[("ev-1", 2)] = content
    return fake


def _archive(fake: FakeAssurance, root: Path, assessment_id: str = "a-1") -> str | None:
    sink = archiver.DirectorySink(root)
    return archiver.archive(cast(Assurance, fake), sink, "payments", control_key("1.1"), assessment_id)


def test_snapshot_layout_and_manifest(tmp_path: Path) -> None:
    prefix = _archive(_fake(), tmp_path)

    assert prefix == "env-1234/payments/AWS%3ACIS-AWS-Benchmark/3.0/1.1/a-1"
    snapshot = tmp_path / prefix
    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert [entry["path"] for entry in manifest["files"]] == [
        "assessment.json",
        "control-status.json",
        "annotations.json",
        "evidence/ev-1/v2/metadata.json",
        "evidence/ev-1/v2/content",
    ]
    assert (snapshot / "evidence/ev-1/v2/content").read_bytes() == POLICY
    assert manifest["files"][-1]["sha256"] == hashlib.sha256(POLICY).hexdigest()
    assessment = json.loads((snapshot / "assessment.json").read_text())
    assert assessment["resultParsed"]["summary"] == "ok"
    assert json.loads(assessment["result"]) == assessment["resultParsed"]
    assert manifest["evidence"] == [
        {"evidenceId": "ev-1", "version": 2, "path": "evidence/ev-1/v2/content", "checksumVerified": True}
    ]


def test_existing_snapshot_is_left_alone(tmp_path: Path) -> None:
    fake = _fake()
    assert _archive(fake, tmp_path) is not None
    assert _archive(fake, tmp_path) is None
    assert fake.downloads == 1


def test_checksum_mismatch_stops_before_the_manifest(tmp_path: Path) -> None:
    fake = _fake(checksum="0" * 64)

    with pytest.raises(archiver.ChecksumMismatch, match="ev-1 v2"):
        _archive(fake, tmp_path)

    assert not list(tmp_path.rglob("manifest.json"))


def test_base64_checksum_is_verified(tmp_path: Path) -> None:
    encoded = base64.b64encode(hashlib.sha256(POLICY).digest()).decode()
    prefix = _archive(_fake(checksum=encoded), tmp_path)
    assert prefix is not None
    manifest = json.loads((tmp_path / prefix / "manifest.json").read_text())
    assert manifest["evidence"][0]["checksumVerified"] is True

    wrong = base64.b64encode(hashlib.sha256(b"other").digest()).decode()
    with pytest.raises(archiver.ChecksumMismatch):
        _archive(_fake(checksum=wrong), tmp_path / "second")


def test_sha1_checksums_are_recorded_as_unverified(tmp_path: Path) -> None:
    prefix = _archive(_fake(checksum="a" * 40), tmp_path)
    assert prefix is not None
    manifest = json.loads((tmp_path / prefix / "manifest.json").read_text())
    assert manifest["evidence"][0]["checksumVerified"] is False


def test_running_assessment_is_not_archived(tmp_path: Path) -> None:
    fake = _fake()
    fake.states["1.1"].assessment_status = "IN_PROGRESS"

    with pytest.raises(archiver.NotFinished):
        _archive(fake, tmp_path)
    run = archiver.archive_latest(cast(Assurance, fake), archiver.DirectorySink(tmp_path), "payments")

    assert run.written == [] and run.errors == []
    assert not list(tmp_path.rglob("manifest.json"))


def test_interrupted_snapshot_is_written_again(tmp_path: Path) -> None:
    fake = _fake(checksum="0" * 64)
    with pytest.raises(archiver.ChecksumMismatch):
        _archive(fake, tmp_path)

    fake.metadata[("ev-1", 2)]["checksum"] = hashlib.sha256(POLICY).hexdigest()
    prefix = _archive(fake, tmp_path)

    assert prefix is not None
    assert archiver.verify(archiver.DirectorySink(tmp_path / prefix)) == []


def test_one_failing_control_does_not_stop_the_rest(tmp_path: Path) -> None:
    fake = _fake()
    fake.add("0.9", ControlState("COMPLIANT", 100.0, "a-0", "FINISHED"))
    fake.listed.reverse()
    fake.broken = {"0.9"}

    run = archiver.archive_latest(cast(Assurance, fake), archiver.DirectorySink(tmp_path), "payments")

    assert len(run.written) == 1
    assert run.errors == ["0.9: ConflictException"]


def test_journal_is_stored_on_request(tmp_path: Path) -> None:
    fake = _fake()
    fake.journals["a-1"] = [{"recordId": "1", "recordType": "narrative", "content": "x"}]
    sink = archiver.DirectorySink(tmp_path)

    prefix = archiver.archive(
        cast(Assurance, fake), sink, "payments", control_key("1.1"), "a-1", journal=True
    )

    assert prefix is not None
    assert json.loads((tmp_path / prefix / "journal.json").read_text())[0]["recordId"] == "1"


def test_truncated_manifest_is_reported(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text('{"files": [')
    with pytest.raises(archiver.SnapshotError):
        archiver.verify(archiver.DirectorySink(tmp_path))


def test_s3_sink_tells_missing_from_forbidden() -> None:
    client = boto3.client(
        "s3", region_name="us-east-1", aws_access_key_id="testing", aws_secret_access_key="testing"
    )
    sink = archiver.S3Sink(client, "bucket", "/audit/")
    with Stubber(client) as stubber:
        where = {"Bucket": "bucket", "Key": "audit/a/manifest.json"}
        stubber.add_client_error("head_object", "404", http_status_code=404, expected_params=where)
        stubber.add_client_error("head_object", "403", http_status_code=403, expected_params=where)

        assert sink.exists("a/manifest.json") is False
        with pytest.raises(ClientError):
            sink.exists("a/manifest.json")


def test_archive_latest_skips_controls_without_a_run(tmp_path: Path) -> None:
    fake = _fake()
    fake.add("1.2", ControlState("NOT_ASSESSED"))

    written = archiver.archive_latest(cast(Assurance, fake), archiver.DirectorySink(tmp_path), "payments")

    assert len(written.written) == 1


def test_verify_reports_changed_files(tmp_path: Path) -> None:
    prefix = _archive(_fake(), tmp_path)
    assert prefix is not None
    snapshot = archiver.DirectorySink(tmp_path / prefix)
    assert archiver.verify(snapshot) == []

    (tmp_path / prefix / "evidence/ev-1/v2/content").write_bytes(b"edited")

    assert archiver.verify(snapshot) == [("changed", "evidence/ev-1/v2/content")]


def test_verify_reports_missing_files(tmp_path: Path) -> None:
    prefix = _archive(_fake(), tmp_path)
    assert prefix is not None
    (tmp_path / prefix / "annotations.json").unlink()

    assert archiver.verify(archiver.DirectorySink(tmp_path / prefix)) == [("missing", "annotations.json")]


def test_archive_latest_skips_failed_runs(tmp_path: Path) -> None:
    fake = _fake()
    fake.add("1.2", ControlState("NEEDS_ATTENTION", 0.0, "a-2", "ERROR"))

    written = archiver.archive_latest(cast(Assurance, fake), archiver.DirectorySink(tmp_path), "payments")

    assert [prefix.rsplit("/", 1)[-1] for prefix in written.written] == ["a-1"]


def test_path_parts_cannot_escape_the_target() -> None:
    prefix = archiver.snapshot_prefix("env", "..", control_key("a/b"), "x")
    assert prefix == "env/%2E%2E/AWS%3ACIS-AWS-Benchmark/3.0/a%2Fb/x"
    assert archiver.snapshot_prefix("env", "p", control_key("a_b"), "x") != prefix


def test_open_sink_needs_a_client_for_s3() -> None:
    with pytest.raises(ValueError):
        archiver.open_sink("s3://bucket/prefix")


def test_diff_between_two_snapshots(tmp_path: Path) -> None:
    fake = _fake()
    older = _archive(fake, tmp_path)

    changed = POLICY + b" v2"
    fake.states["1.1"] = ControlState(
        "NEEDS_ATTENTION", 50.0, "a-2", "NEEDS_ATTENTION", {"r1": "partial", "r2": "not_met"}
    )
    fake.annotated["a-2"] = [{"evidenceId": "ev-1", "evidenceVersion": 3}]
    fake.metadata[("ev-1", 3)] = {"evidenceId": "ev-1", "version": 3, "title": "Access policy"}
    fake.content[("ev-1", 3)] = changed
    newer = _archive(fake, tmp_path, "a-2")
    assert older and newer

    changes = diff.diff(archiver.DirectorySink(tmp_path / older), archiver.DirectorySink(tmp_path / newer))

    assert changes["outcomePercentage"] == {"from": 100.0, "to": 50.0}
    assert changes["requirements"] == [
        {"requirementId": "r1", "from": "met", "to": "partial"},
        {"requirementId": "r2", "from": "absent", "to": "not_met"},
    ]
    assert changes["evidence"] == [{"evidenceId": "ev-1", "change": "content changed (v2 -> v3)"}]
    assert changes["warnings"] == []
    assert "outcome: 100% -> 50%" in diff.render(changes)


def test_diff_warns_when_status_was_read_after_a_later_run(tmp_path: Path) -> None:
    fake = _fake()
    older = _archive(fake, tmp_path)
    fake.states["1.1"] = ControlState("COMPLIANT", 100.0, "a-3", "FINISHED", {"r1": "met"})
    fake.annotated["a-2"] = []
    late = _archive(fake, tmp_path, "a-2")
    assert older and late

    changes = diff.diff(archiver.DirectorySink(tmp_path / older), archiver.DirectorySink(tmp_path / late))

    assert len(changes["warnings"]) == 1
    assert "a-3" in changes["warnings"][0]


def test_diff_refuses_snapshots_of_different_controls(tmp_path: Path) -> None:
    fake = _fake()
    fake.add("1.2", ControlState("COMPLIANT", 100.0, "a-9", "FINISHED"))
    first = _archive(fake, tmp_path)
    sink = archiver.DirectorySink(tmp_path)
    second = archiver.archive(cast(Assurance, fake), sink, "payments", control_key("1.2"), "a-9")
    assert first and second

    with pytest.raises(archiver.SnapshotError):
        diff.diff(archiver.DirectorySink(tmp_path / first), archiver.DirectorySink(tmp_path / second))
