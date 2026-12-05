# Events

The poller reads the status of every control in every enabled framework and compares it with what it stored on the previous run. The first time it sees a control it stores a baseline and reports nothing.

All events have the source `assurance-ops`. Every detail object identifies the control:

```json
{
  "environmentId": "a1b2c3d4-5678-90ab-cdef-EXAMPLE11111",
  "project": "payments",
  "framework": "AWS:CIS-AWS-Benchmark",
  "frameworkVersion": "3.0",
  "controlId": "2.1.1"
}
```

## Assessment Finished

Sent when the latest assessment of a control ends in `FINISHED`, `NEEDS_ATTENTION` or `NOT_APPLICABLE` and has not been reported before.

The poller sees only the latest assessment of each control. If a control runs twice between two polls, which can happen in continuous mode, the earlier run gets no event. Poll more often if you need every run.

| Field | Meaning |
|---|---|
| `assessmentId` | The assessment that ended |
| `assessmentStatus` | Its final status |
| `controlStatus` | `COMPLIANT`, `NEEDS_ATTENTION`, `NOT_APPLICABLE` or `NOT_ASSESSED` |
| `outcomePercentage` | Score from 0 to 100, or null |
| `previousOutcomePercentage` | Score before this assessment, or null |

## Assessment Failed

Same fields. Sent when the assessment ends in `ERROR` or `USER_ERROR`. A failed run is not a compliance result, so it never counts as a regression by itself; the service keeps the previous score.

## Control Regressed

Sent when any of these happen between two polls. While an assessment is running the poller waits, so the comparison is between two settled results. The one exception is a run already in progress at the very first poll: the baseline is then whatever `GetControlStatus` returned mid-run.

- the control status goes from `COMPLIANT` to `NEEDS_ATTENTION`
- the score drops
- a requirement moves down the order `met`, `partial`, `not_met`

`unable_to_assess` ranks with `not_met`. A requirement that becomes `not_applicable` is ignored, because it left scope.

A requirement can get worse without moving. In testing, a requirement that two of three buckets met was `partial` with a score of 50%, and it was still `partial` at 50% when only one of three met it. Nothing the API returns changed, so no event was sent. The resource-level detail is in the requirement rationale and the scan evidence, which the archive keeps.

| Field | Meaning |
|---|---|
| `assessmentId` | The latest assessment of the control |
| `controlStatus`, `previousControlStatus` | Status now and at the previous poll |
| `outcomePercentage`, `previousOutcomePercentage` | Score now and at the previous poll |
| `requirements` | List of `{requirementId, from, to}` for each requirement that moved down. Can be empty when only the score dropped. |

## What events leave out

Assessment results and requirement rationale can quote your evidence. Events contain neither. To read them, call `GetAssessment` or `GetControlStatus` with the identifiers in the event, or look at the archived snapshot.

## Routing

`assurance-ops poll --publish` sends to the default event bus unless you pass `--bus`. The SAM stack always uses the default bus. From there, an EventBridge rule can route the events to any target it supports. This pattern matches regressions in one project:

```json
{
  "source": ["assurance-ops"],
  "detail-type": ["Control Regressed"],
  "detail": { "project": ["payments"] }
}
```

## Timing

AWS Assurance has no notification of its own, so an event arrives up to one polling interval after the change. Each poll walks the controls of every enabled framework and makes one `GetControlStatus` call per control, one after another. The service allows 100 of those a second.

A control that cannot be read is skipped and keeps its stored state. The command prints it to standard error and exits with status 1 after reporting the others.
