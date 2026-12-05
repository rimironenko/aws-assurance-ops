"""Copy an assessment, its control status and its evidence out of AWS Assurance.

The service keeps no history of exports and deletes a framework's assessments
when the framework is disabled. A snapshot is a directory of plain files with
a manifest of SHA-256 hashes, written to S3 or to local disk.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from botocore.exceptions import ClientError

from assurance_ops.client import FAILED_STATUSES, TERMINAL_STATUSES, Assurance
from assurance_ops.files import write_atomic
from assurance_ops.models import ControlKey

MANIFEST = "manifest.json"


class ArchiveError(Exception):
    pass


class ChecksumMismatch(ArchiveError):
    pass


class NotFinished(ArchiveError):
    pass


class SnapshotError(ArchiveError):
    pass


class Sink(Protocol):
    def exists(self, key: str) -> bool: ...
    def read(self, key: str) -> bytes: ...
    def write(self, key: str, body: bytes, content_type: str) -> None: ...


class DirectorySink:
    def __init__(self, root: Path) -> None:
        self._root = root

    def exists(self, key: str) -> bool:
        return (self._root / key).exists()

    def read(self, key: str) -> bytes:
        return (self._root / key).read_bytes()

    def write(self, key: str, body: bytes, content_type: str) -> None:
        write_atomic(self._root / key, body)


class S3Sink:
    def __init__(self, s3_client: Any, bucket: str, prefix: str = "") -> None:
        self._s3 = s3_client
        self._bucket = bucket
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""

    def exists(self, key: str) -> bool:
        try:
            self._s3.head_object(Bucket=self._bucket, Key=self._prefix + key)
        except ClientError as error:
            if error.response["Error"]["Code"] in ("404", "NoSuchKey", "NotFound"):
                return False
            raise
        return True

    def read(self, key: str) -> bytes:
        body: bytes = self._s3.get_object(Bucket=self._bucket, Key=self._prefix + key)["Body"].read()
        return body

    def write(self, key: str, body: bytes, content_type: str) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=self._prefix + key,
            Body=body,
            ContentType=content_type,
            ChecksumAlgorithm="SHA256",
        )


def open_sink(target: str, s3_client: Any | None = None) -> Sink:
    """A sink for `s3://bucket/prefix` or a local directory path."""
    if target.startswith("s3://"):
        bucket, _, prefix = target[5:].partition("/")
        if s3_client is None:
            raise ValueError("an S3 client is required for s3:// targets")
        return S3Sink(s3_client, bucket, prefix)
    return DirectorySink(Path(target))


def snapshot_prefix(environment_id: str, project: str, key: ControlKey, assessment_id: str) -> str:
    parts = (environment_id, project, key.framework, key.version, key.control_id, assessment_id)
    return "/".join(_safe(part) for part in parts)


def archive(
    assurance: Assurance,
    sink: Sink,
    project: str,
    key: ControlKey,
    assessment_id: str,
    *,
    journal: bool = False,
) -> str | None:
    """Write one snapshot. Returns its prefix, or None if it was already archived."""
    prefix = snapshot_prefix(assurance.environment_id, project, key, assessment_id)
    if sink.exists(f"{prefix}/{MANIFEST}"):
        return None

    assessment = assurance.assessment(project, key, assessment_id)
    if assessment.get("status") not in TERMINAL_STATUSES:
        # A snapshot is never rewritten, so one taken mid-run would stay incomplete for good.
        raise NotFinished(f"assessment {assessment_id} is {assessment.get('status')}")

    files: list[dict[str, Any]] = []

    def put(name: str, body: bytes, content_type: str) -> None:
        sink.write(f"{prefix}/{name}", body, content_type)
        files.append({"path": name, "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()})

    parsed = _parsed(assessment.get("result"))
    if parsed is not None:
        assessment["resultParsed"] = parsed
    put("assessment.json", _json(assessment), "application/json")

    status = assurance.control_status(project, key)
    put("control-status.json", _json(status), "application/json")

    annotations = assurance.annotations(project, key, assessment_id)
    put("annotations.json", _json(annotations), "application/json")
    if journal:
        put("journal.json", _json(assurance.journal(project, key, assessment_id)), "application/json")

    evidence = []
    for evidence_id, version in sorted({(a["evidenceId"], a["evidenceVersion"]) for a in annotations}):
        metadata = assurance.evidence(project, evidence_id, version)
        content, content_type = assurance.evidence_content(project, evidence_id, version)
        folder = f"evidence/{_safe(evidence_id)}/v{version}"
        put(f"{folder}/metadata.json", _json(metadata), "application/json")
        put(f"{folder}/content", content, content_type)
        evidence.append(
            {
                "evidenceId": evidence_id,
                "version": version,
                "path": f"{folder}/content",
                "checksumVerified": _checksum_matches(evidence_id, version, metadata, content),
            }
        )

    manifest = {
        "environmentId": assurance.environment_id,
        "project": project,
        **key.params(),
        "assessmentId": assessment_id,
        # GetControlStatus describes the control's latest assessment, which is a
        # later one if this snapshot was taken after the control ran again.
        "controlStatusAssessmentId": status.get("lastAssessmentId"),
        "evidence": evidence,
        "files": files,
    }
    # Written last, so a snapshot with a manifest is a complete one.
    sink.write(f"{prefix}/{MANIFEST}", _json(manifest), "application/json")
    return prefix


def _checksum_matches(evidence_id: str, version: int, metadata: dict[str, Any], content: bytes) -> bool:
    """True if the content matches the service's SHA-256, False if there was none to compare."""
    expected = _sha256_digest(metadata.get("checksum", ""))
    if expected is None:
        return False
    actual = hashlib.sha256(content).digest()
    if actual != expected:
        raise ChecksumMismatch(
            f"evidence {evidence_id} v{version}: service reports {expected.hex()}, "
            f"content hashes to {actual.hex()}"
        )
    return True


def _sha256_digest(checksum: str) -> bytes | None:
    """The digest in a checksum the service reports, or None if it is not a SHA-256.

    The service returns base64. Hex is accepted too. Evidence from GitHub
    carries a SHA-1, which cannot be compared.
    """
    for decode in (bytes.fromhex, lambda text: base64.b64decode(text, validate=True)):
        try:
            digest = decode(checksum)
        except (ValueError, binascii.Error):
            continue
        if len(digest) == 32:
            return digest
    return None


@dataclass
class ArchiveRun:
    written: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def archive_latest(assurance: Assurance, sink: Sink, project: str, *, journal: bool = False) -> ArchiveRun:
    """Archive the latest assessment of every control, unless it is running or failed.

    A control that fails is listed in `errors`; the rest are still archived.
    """
    run = ArchiveRun()
    for framework in assurance.enabled_frameworks(project):
        for control in assurance.controls(framework):
            key = control.key
            try:
                state = assurance.control_state(project, key)
                status = state.assessment_status
                if not state.assessment_id or status not in TERMINAL_STATUSES or status in FAILED_STATUSES:
                    continue
                prefix = archive(assurance, sink, project, key, state.assessment_id, journal=journal)
            except NotFinished:
                continue
            except ClientError as error:
                run.errors.append(f"{key.control_id}: {error.response['Error']['Code']}")
                continue
            except ChecksumMismatch as error:
                run.errors.append(f"{key.control_id}: {error}")
                continue
            if prefix:
                run.written.append(prefix)
    return run


def read_manifest(snapshot: Sink) -> dict[str, Any]:
    """The manifest of the snapshot `snapshot` is rooted at."""
    try:
        manifest = json.loads(snapshot.read(MANIFEST))
        if not isinstance(manifest.get("files"), list):
            raise SnapshotError("manifest.json has no file list")
    except ValueError as error:
        raise SnapshotError("manifest.json is not valid JSON") from error
    return dict(manifest)


def verify(snapshot: Sink) -> list[tuple[str, str]]:
    """Files that no longer match the manifest, as ("changed" or "missing", path) pairs.

    `snapshot` is rooted at one snapshot.
    """
    problems = []
    for entry in read_manifest(snapshot)["files"]:
        path = entry["path"]
        if not snapshot.exists(path):
            problems.append(("missing", path))
        elif hashlib.sha256(snapshot.read(path)).hexdigest() != entry["sha256"]:
            problems.append(("changed", path))
    return problems


def _parsed(result: str | None) -> Any:
    """The assessment result is usually a JSON document in a string."""
    if result is None:
        return None
    try:
        return json.loads(result)
    except ValueError:
        return None


def _json(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, default=str) + "\n").encode()


def _safe(part: str) -> str:
    """Percent-encode a path part, so distinct names stay distinct and none can leave the target."""
    encoded = quote(part, safe="()")
    return encoded.replace(".", "%2E") if encoded in (".", "..") else encoded
