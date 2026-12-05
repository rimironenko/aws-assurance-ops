# How the usage estimate works

AWS Assurance bills assessments in Assurance Processing Units. The [pricing page](https://aws.amazon.com/assurance/pricing/) defines one APU as one assessment of one control across 100 resources, and gives this formula:

```
monthly APUs = controls x frequency x (resources / 100)
```

A framework on a daily schedule (`SCHEDULED` in the API) counts as 30.5 runs a month. The formula charges every control against every resource. The [usage documentation](https://docs.aws.amazon.com/assurance/latest/userguide/usage-charges.html) says actual usage is recorded "based on the number of resources that it evaluated for the control", which is usually far fewer.

No API operation returns that number. `assurance-ops usage` reconstructs it per control.

## How a run is billed

By the formula, a control with 3 resources in scope would cost 0.03 APU a run. In testing, each run was charged in whole APUs, with a minimum of one:

```
APUs for a run = max(1, ceil(resources / 100))
```

A project of 62 controls, most with fewer than five resources in scope, was billed 70 APUs for one daily run: 3 APUs for each of four controls with 221 resources, and 1 APU for each of the other 58. Those 58 included document controls, controls with nothing in scope, and runs that ended as not applicable. The unrounded formula gave 10.61 for the same run.

For small accounts, cost therefore depends almost entirely on the number of controls. The `APU/RUN` and `APU/MO` columns use the billed rule. The last line of the summary prints the unrounded formula total for comparison, and `--json` has both as `apus_per_run` and `formula_apus_per_run`. Dollar amounts use $0.10 per APU; pass `--price` if your rate differs.

## Where the resource count comes from

For each control in each enabled framework, the command reads the control status to find its most recent assessment, then reads that assessment's journal. A run that scanned resources leaves an `executed_scan_plan` record, and its `totals.scopedResourceCount` field is the number of resources the control applied to in that run. That is the `journal` source.

The same record has a second number, `readCounts.read`, which counts the reads the scan made. It is higher than the resource count when several scan steps read the same resource: one run in testing had 3 resources in scope and 8 reads. The estimate uses the resource count, because AWS describes billing in terms of resources evaluated. The `--json` output includes the read count as `reads` so you can compare both against your bill.

The journal is read in full because the API cannot filter it by record type, so the command is slow on large frameworks. A framework of 62 controls took about 30 seconds.

If the control has never run, or its last run left no scan plan, the command counts the resources currently in scope for the control with `ListControlResources`. That is the `scope` source. It describes what the next run can look at, and it tends to be an upper bound: the run itself may narrow the set further.

Document controls scan nothing, so they show zero resources and the source `none`. They are still charged one APU a run.

## Documents

Uploaded evidence is billed as resources at 10 per kilobyte. Evidence metadata has no size field, so `--documents` downloads each file linked to a control and measures it. A file linked to several controls is downloaded once and counted against each of them.

## Continuous mode

Frameworks in daily mode are projected at 30.5 runs a month. A framework in continuous mode runs whenever something changes, so the command counts the runs of each control that ended in `FINISHED` or `NEEDS_ATTENTION` during the lookback window (seven days unless you pass `--lookback-days`) and scales that to a month. Runs that ended as `NOT_APPLICABLE` are counted too, because they were billed in testing. Failed runs are left out, on the assumption that AWS does not bill them.

## Checking against the bill

`--reconcile DAYS` asks Cost Explorer for daily usage of the `ComplianceAutomation-Basic-Assessments` usage type and prints it next to the estimated APUs for one run of every control. On a day with exactly one run of every control, the two numbers should be equal. Runs you start by hand are billed on top: a control with fewer than 100 resources adds one APU each time, so a day with extra runs reads higher than the estimate.

The two numbers are comparable only if the project you measured is the only Assurance activity in the account that day. Cost Explorer reports the whole account, across all environments and projects, and its data arrives up to a day late.

## Assumptions

These are not documented by AWS. Where the tool depends on one, the output is an estimate.

- Daily mode is taken to mean one run of every control each day, including document controls.
- The scoped resource count in the journal is taken as the number of resources billed for the run. The read count is the other candidate.
- AWS does not say how a partial batch of 100 resources is rounded. The whole-APU rule with a minimum of one comes from the bills for one small project over three days in December 2026. On the first day, four single-control runs cost 4 APUs. On the second, one daily run of 62 controls and six runs started by hand cost 76 APUs, which is 70 plus one for each extra run. On the third, one daily run with nothing extra cost 70 APUs. All three days matched the rule exactly, but it has not been checked on a control with thousands of resources, or in continuous mode.
- Failed runs are assumed to be free. None occurred in testing.
- A document linked to several controls is assumed to count against each one, on every run. The pricing page gives only the per-kilobyte ratio.
- Size is measured on the file as stored. AWS may measure extracted text instead.

If your bill disagrees with the estimate, the `--json` output and one day of Cost Explorer data are enough to tell which assumption is wrong. Please open an issue with what you find.
