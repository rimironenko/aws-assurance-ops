# Archive

AWS Assurance keeps a report export for about 12 hours and has no list of past exports. Disabling a framework deletes its assessments, tasks and comments. The archiver copies what an audit needs later into storage you control.

## Layout

One snapshot per assessment:

```
<environment id>/<project>/<framework>/<version>/<control id>/<assessment id>/
  assessment.json        GetAssessment, plus resultParsed when the result is JSON
  control-status.json    GetControlStatus at the time of archiving
  annotations.json       the evidence the assessment cited
  journal.json           only with --journal
  evidence/<evidence id>/v<version>/metadata.json
  evidence/<evidence id>/v<version>/content
  manifest.json
```

Path parts are percent-encoded, so the framework `AWS:CIS-AWS-Benchmark` is stored as `AWS%3ACIS-AWS-Benchmark`.

`manifest.json` lists every file with its size and SHA-256 hash. It is written last. A snapshot without a manifest is incomplete and will be written again on the next run; one with a manifest is never rewritten.

Only assessments that have ended are archived. One that is still running is skipped and picked up on a later run. `archive` also skips runs that ended in `ERROR` or `USER_ERROR`, since they have no result to keep.

`control-status.json` is what `GetControlStatus` returned when the snapshot was taken. That operation describes the control's latest assessment, so if the control ran again before the snapshot was written, the requirement statuses belong to the later run. The manifest records which assessment they describe in `controlStatusAssessmentId`, and `diff` prints a warning when it differs.

## Evidence

The snapshot includes each evidence version the assessment cited, which is the set returned by `ListAssessmentAnnotations`. Evidence linked to the control but not cited by this assessment is left out.

When the service reports a SHA-256 checksum for an evidence file (it returns them base64-encoded), the archiver compares it with the downloaded content and reports an error for that control if they differ. Evidence that came from GitHub carries a SHA-1 checksum, which is not compared. The manifest's `evidence` list says for each file whether the checksum was verified.

## Commands

```
assurance-ops archive --to TARGET [--project NAME] [--journal]
assurance-ops verify SNAPSHOT
assurance-ops diff OLDER NEWER [--json]
```

`TARGET` is `s3://bucket/prefix` or a directory. `archive` prints the path of each snapshot it wrote, relative to the target. A control that fails is reported on standard error, the rest are still archived, and the exit status is 1.

`verify` rehashes every file in a snapshot and lists any that changed or are missing. It exits with status 1 if it finds either. It does not notice extra files that the manifest does not list.

`diff` compares two snapshots of the same control: the score, each requirement whose status changed, and evidence that was added, removed or replaced. `--json` prints the same as JSON.

## Bucket settings

The archiver does not configure the bucket. For audit evidence you will usually want versioning, default encryption, public access blocked and, if retention is a requirement, S3 Object Lock. The SAM template creates a bucket with the first three.

`control-status.json` and `assessment.json` include rationale that can quote your evidence. Give the bucket the same access controls as the evidence itself.
