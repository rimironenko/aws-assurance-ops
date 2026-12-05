# Deploying with AWS SAM

The template runs the poller on a schedule and archives each assessment the poller reports as finished.

```
sam build
sam deploy --guided
```

A parameter value with a space in it needs double quotes that reach SAM, so wrap the pair in single quotes:

```
sam deploy --parameter-overrides 'PollSchedule="rate(5 minutes)"' ...
```

`sam build` runs `make`, which installs this package and its dependencies into each function with `python3 -m pip`. Run it from a shell where `python3` is 3.12 or later and has pip; a virtual environment created by uv has none. The build resolves dependencies from `pyproject.toml` and does not read `uv.lock`. The functions bundle their own boto3 because the copy in the Lambda runtime can be older than the release that added AWS Assurance (1.44.17).

## Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `EnvironmentArn` | required | The AWS Assurance environment to watch |
| `Projects` | empty | Comma-separated project names. Empty means every project. |
| `PollSchedule` | `rate(15 minutes)` | EventBridge Scheduler expression |
| `ArchiveJournal` | `false` | Store the assessment journal in each snapshot |
| `LogRetentionDays` | `30` | Retention for both log groups, in one of the values CloudWatch Logs accepts |

## What it creates

- `PollFunction`, started by an EventBridge Scheduler schedule.
- `ArchiveFunction`, started by an EventBridge rule on `Assessment Finished` events for this environment.
- An SQS queue that receives the event when archiving fails three times.
- A DynamoDB table in on-demand mode holding one item per control.
- An S3 bucket with versioning, SSE-S3 encryption, public access blocked and a policy that refuses requests without TLS. The bucket has `DeletionPolicy: Retain`, so deleting the stack leaves it and its contents in place.
- Two log groups.

## Permissions

The poller role can call `GetControlStatus`, `ListControlGroups`, `ListControls`, `ListEnabledFrameworks` and `ListProjects` on the environment, read and write items in the state table, and put events on the default bus.

The archiver role can call `GetAssessment`, `GetControlStatus`, `GetEvidence`, `GetEvidenceContent`, `ListAssessmentAnnotations` and `ListAssessmentJournalRecords` on the environment, read and write objects in the archive bucket, and send messages to the failure queue.

Neither role can start an assessment or change anything in AWS Assurance.

The archive rule listens on the default bus, and EventBridge does not reserve custom event sources, so anyone in the account allowed to call `events:PutEvents` there can send an event that looks like the poller's. The archiver ignores events for other environments and, when `Projects` is set, for other projects. Such an event can still make it archive an assessment in a watched project, which only copies data the stack would archive anyway. If that matters, limit `events:PutEvents` on the default bus.

If the environment uses a customer managed KMS key, add `kms:Decrypt` on that key to both roles. The template does not do this for you.

## What gets archived

The stack archives assessments that finish after its first poll. That first poll only records a baseline, so anything that finished earlier is not archived. To copy those, run the command against the stack's bucket, once per project (with `--project NAME` if the environment has several):

```
assurance-ops archive --to s3://<ArchiveBucketName>
```

Runs that end in `ERROR` or `USER_ERROR` produce an `Assessment Failed` event and are not archived.

## Failed runs

The poller saves its state only after EventBridge has accepted every event. If a run fails partway, the next run reports the same changes again, so a consumer can occasionally see an event twice. Each event carries the assessment ID, which is enough to ignore a repeat. When a control cannot be read, the poller handles the others and then fails, so the problem shows in the function's error metric.

Lambda tries the archiver three times. After that the event goes to the failure queue, where it is kept for 14 days. The archive command above also picks up anything that was missed, as long as it is still the control's latest assessment.

The stack creates no alarms. Add one on the poller's `Errors` metric and one on the queue's `ApproximateNumberOfMessagesVisible` if you depend on the archive.

## Cost

At the default schedule the poller runs about 2,900 times a month. Each run makes one Assurance call and one DynamoDB read per control, and writes only the controls that changed. The function has a 15-minute timeout; if your environment has enough controls to reach it, split the projects across two stacks. Keep the schedule longer than a poll takes. Two polls that overlap publish the same events, and the slower one can overwrite newer state. DynamoDB and S3 charges depend on how many controls and how much evidence you have. The functions never start an assessment, so they add no APU charges.

## Removing it

Delete the stack, then empty and delete the archive bucket if you no longer need the snapshots.

The bucket is also left behind when a first deployment fails and rolls back. Its bucket policy is removed with the rest of the stack, so delete the empty bucket before you deploy again.
