# assurance-ops

Command-line tools and two Lambda functions for [AWS Assurance](https://aws.amazon.com/assurance/). They cover three things the service does not do yet:

- It has no cost estimator. `assurance-ops usage` estimates Assurance Processing Units (APUs) per control and projects a monthly figure.
- It publishes no events. The poller reports finished assessments and controls whose status got worse, as EventBridge events.
- It keeps no history of exports, and disabling a framework deletes its assessments. The archiver copies assessment results and the evidence behind them to S3 or a local directory.

Everything here only reads from AWS Assurance. It never starts an assessment or uploads evidence, so running it does not add APU charges.

## Install

Python 3.12 or later.

```
uv tool install assurance-ops
```

`pipx install assurance-ops` works too, or `pip install assurance-ops` in a virtual environment.

The commands use your normal AWS credentials, with `--profile` and `--region` as in the AWS CLI.

## Before you start

The commands only read what AWS Assurance already has, so set it up first, as described in [Getting started](https://docs.aws.amazon.com/assurance/latest/userguide/getting-started.html). You need:

- an environment in the Region you pass with `--region`
- a project with at least one framework enabled
- at least one finished assessment

If the account has one environment and one project, you do not need to name them. With more than one, pass `--environment` and `--project`. `poll` reads every project unless you name some.

Before the first assessment finishes, `usage` estimates from the resources currently in scope and `archive` has nothing to copy. If `usage` reports 0 controls, the project has no frameworks enabled.

## Estimate usage

```
$ assurance-ops usage
CONTROL            TYPE  RESOURCES     FROM  DOC KB  APU/RUN  RUNS/MO  APU/MO  USD/MO
2.1.1    automated-scan        212  journal       -        3     30.5    91.5    9.15
1.14     automated-scan         38  journal       -        1     30.5    30.5    3.05
1.20             hybrid          4    scope       -        1     30.5    30.5    3.05

3 controls, 152.5 APU/month, about $15.25
By the pricing page formula, with no rounding: 77.5 APU/month, about $7.75
```

The figures above are made up to show the format.

AWS bills one APU for each assessment of one control across 100 resources. In the bills checked so far, a run was charged in whole APUs and never less than one, so a control with three resources in scope costs the same as one with a hundred. The API does not return usage, so the estimate comes from the number of resources the last run of each control had in scope, taken from the assessment journal. Controls that have not run yet fall back to the resources currently in scope, and the `FROM` column says which source was used.

Add `--documents` to include uploaded evidence, which AWS counts as 10 resources per kilobyte. This downloads every linked file to measure it. Add `--reconcile 14` to print the APUs Cost Explorer has billed over the last 14 days next to the estimate; each Cost Explorer request costs $0.01. Dollar figures use $0.10 per APU unless you pass `--price`.

[docs/usage.md](https://github.com/rimironenko/aws-assurance-ops/blob/main/docs/usage.md) explains the method and what it assumes.

## Watch for changes

```
$ assurance-ops poll --state state.json
{"detail-type": "Control Regressed", "detail": {..., "controlId": "2.1.1", "assessmentId": "...", "controlStatus": "NEEDS_ATTENTION", "previousControlStatus": "COMPLIANT", "outcomePercentage": 50.0, "previousOutcomePercentage": 100.0, "requirements": [...]}}
```

The first run records a baseline and prints nothing. Later runs print one JSON line per event, and `--publish` also sends them to EventBridge. There are three event types: `Assessment Finished`, `Assessment Failed` and `Control Regressed`. Events carry identifiers, statuses and percentages. They never include rationale or evidence text. See [docs/events.md](https://github.com/rimironenko/aws-assurance-ops/blob/main/docs/events.md).

## Archive assessments

```
$ assurance-ops archive --to s3://amzn-s3-demo-bucket/assurance
$ assurance-ops verify s3://amzn-s3-demo-bucket/assurance/<snapshot>
$ assurance-ops diff <older snapshot> <newer snapshot>
```

`archive` writes one snapshot for the latest assessment of every control, skipping runs that are still going or ended in an error, and snapshots already written. A snapshot holds the assessment result, the control status, and each evidence file the assessment cited, with a manifest of SHA-256 hashes. See [docs/archive.md](https://github.com/rimironenko/aws-assurance-ops/blob/main/docs/archive.md).

Snapshots contain your evidence. Treat the target bucket or directory accordingly.

## Run it in your account

`template.yaml` is an AWS SAM application that runs the poller on a schedule and archives each finished assessment.

```
sam build
sam deploy --guided
```

It creates two Lambda functions, a DynamoDB table for poller state, a queue for archive failures, and a versioned, encrypted S3 bucket that is kept if you delete the stack. [docs/deploy.md](https://github.com/rimironenko/aws-assurance-ops/blob/main/docs/deploy.md) lists the parameters and the IAM permissions each function gets.

## Permissions

`usage`, `poll` and `archive` need read access to the environment: `assurance:Get*` and `assurance:List*` on the environment ARN, and `assurance:ListEnvironments` on `*` unless you pass the ARN with `--environment`. Environments encrypted with a customer managed key also need `kms:Decrypt` on that key. `verify` and `diff` read only the snapshots.

| Command | Also needs |
|---|---|
| `usage --reconcile` | `ce:GetCostAndUsage` |
| `poll --publish` | `events:PutEvents` on the bus |
| `archive --to s3://...` | `s3:PutObject`, `s3:GetObject` and `s3:ListBucket` on the bucket |
| `verify`, `diff` on S3 | `s3:GetObject` |

## Status

Version 0.1. AWS Assurance became generally available on 1 December 2026 and parts of its behaviour are undocumented, so some of what this tool reports rests on assumptions. They are listed in [docs/usage.md](https://github.com/rimironenko/aws-assurance-ops/blob/main/docs/usage.md#assumptions).

## License

Apache-2.0
