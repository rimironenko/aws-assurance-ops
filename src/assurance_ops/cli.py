from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from assurance_ops import __version__, archiver, poller, usage
from assurance_ops import diff as snapshots
from assurance_ops.client import Assurance, EnvironmentLookupError


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.run(args) or 0)
    except (EnvironmentLookupError, archiver.ArchiveError, poller.StateError, OSError) as error:
        print(f"assurance-ops: {error}", file=sys.stderr)
    except ClientError as error:
        detail = error.response["Error"]
        print(
            f"assurance-ops: {error.operation_name} failed: {detail['Code']}: {detail['Message']}",
            file=sys.stderr,
        )
    except BotoCoreError as error:
        print(f"assurance-ops: {error}", file=sys.stderr)
    return 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="assurance-ops",
        description="Read-only tools for AWS Assurance: usage estimates, change events, archives.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    _add_connection_options(parser, None)
    # The same options are accepted after the command, as the AWS CLI does.
    shared = argparse.ArgumentParser(add_help=False)
    _add_connection_options(shared, argparse.SUPPRESS)
    commands = parser.add_subparsers(required=True, metavar="command", parser_class=_subparser(shared))

    cmd = commands.add_parser("usage", help="estimate APU usage per control")
    cmd.add_argument("--project", help="project name (needed only if there are several)")
    cmd.add_argument("--documents", action="store_true", help="download linked evidence to count its size")
    cmd.add_argument(
        "--lookback-days", type=_positive, default=7, help="window for counting continuous-mode runs"
    )
    cmd.add_argument("--price", type=float, default=0.10, help="USD per APU (default: 0.10)")
    cmd.add_argument(
        "--reconcile", type=_positive, metavar="DAYS", help="also show billed APUs for the last DAYS days"
    )
    cmd.add_argument("--json", action="store_true", help="print JSON")
    cmd.set_defaults(run=_usage)

    cmd = commands.add_parser("poll", help="report finished assessments and regressed controls")
    cmd.add_argument("--project", action="append", help="project to poll; repeat for several (default: all)")
    cmd.add_argument("--state", type=Path, default=Path("assurance-ops-state.json"), help="state file")
    cmd.add_argument("--publish", action="store_true", help="send the events to EventBridge")
    cmd.add_argument("--bus", default="default", help="event bus name for --publish")
    cmd.set_defaults(run=_poll)

    cmd = commands.add_parser("archive", help="archive the latest assessment of every control")
    cmd.add_argument("--project", help="project name (needed only if there are several)")
    cmd.add_argument("--to", required=True, metavar="TARGET", help="s3://bucket/prefix or a directory")
    cmd.add_argument("--journal", action="store_true", help="include the assessment journal")
    cmd.set_defaults(run=_archive)

    cmd = commands.add_parser("verify", help="check a snapshot against its manifest")
    cmd.add_argument("snapshot", help="s3://bucket/prefix or directory of one snapshot")
    cmd.set_defaults(run=_verify)

    cmd = commands.add_parser("diff", help="compare two snapshots of the same control")
    cmd.add_argument("older", help="s3://bucket/prefix or directory of the older snapshot")
    cmd.add_argument("newer", help="s3://bucket/prefix or directory of the newer snapshot")
    cmd.add_argument("--json", action="store_true", help="print JSON")
    cmd.set_defaults(run=_diff)
    return parser


def _add_connection_options(parser: argparse.ArgumentParser, default: Any) -> None:
    parser.add_argument("--profile", default=default, help="AWS profile to use")
    parser.add_argument("--region", default=default, help="AWS Region of the environment")
    parser.add_argument(
        "--environment",
        default=default,
        help="environment ARN, ID or name (needed only if there are several)",
    )


def _subparser(shared: argparse.ArgumentParser) -> Any:
    def build(**options: Any) -> argparse.ArgumentParser:
        return argparse.ArgumentParser(parents=[shared], **options)

    return build


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _report(errors: list[str]) -> int:
    for line in errors:
        print(f"assurance-ops: {line}", file=sys.stderr)
    return 1 if errors else 0


def _session(args: argparse.Namespace) -> boto3.Session:
    return boto3.Session(profile_name=args.profile, region_name=args.region)


def _project(assurance: Assurance, wanted: str | None) -> str:
    if wanted:
        return wanted
    projects = assurance.projects()
    if len(projects) == 1:
        return projects[0]
    if not projects:
        raise EnvironmentLookupError("the environment has no projects")
    raise EnvironmentLookupError(f"several projects found ({', '.join(sorted(projects))}); pass --project")


def _usage(args: argparse.Namespace) -> int:
    session = _session(args)
    assurance = Assurance.connect(session, args.environment)
    project = _project(assurance, args.project)
    report = usage.collect(assurance, project, documents=args.documents, lookback_days=args.lookback_days)
    rows = report.rows

    billed = None
    if args.reconcile:
        today = datetime.now(UTC).date()
        # Cost Explorer is served from us-east-1 whatever Region the usage is in.
        ce = session.client("ce", region_name="us-east-1")
        start = today - timedelta(days=args.reconcile - 1)  # the last DAYS days, today included
        billed = usage.billed_apus(ce, start, today + timedelta(days=1))

    if args.json:
        document: dict[str, Any] = {"project": project, "controls": [row.as_dict() for row in rows]}
        if billed is not None:
            document["billed"] = billed
        print(json.dumps(document, indent=2))
        return _report(report.errors)

    print(usage.render(rows, args.price))
    if billed is not None:
        per_run = sum(row.apus_per_run for row in rows)
        print(f"\nEstimated APUs for one run of every control in {project}: {per_run}")
        print("Billed APUs per day (all environments and projects in the account):")
        if not billed:
            print("  none recorded in Cost Explorer for this period")
        for day in sorted(billed):
            for usage_type, amount in sorted(billed[day].items()):
                print(f"  {day}  {amount:10.2f}  {usage_type}")
    return _report(report.errors)


def _poll(args: argparse.Namespace) -> int:
    session = _session(args)
    assurance = Assurance.connect(session, args.environment)
    store = poller.FileStore(args.state)
    result = poller.poll(assurance, args.project or assurance.projects(), store)
    for event in result.events:
        print(json.dumps({"detail-type": event.detail_type, "detail": event.detail}))
    if args.publish:
        rejected = poller.publish(session.client("events"), result.events, args.bus)
        if rejected:
            print(
                f"assurance-ops: EventBridge rejected {rejected} event(s); state not saved", file=sys.stderr
            )
            return 1
    result.commit(store)
    store.flush()
    return _report(result.errors)


def _archive(args: argparse.Namespace) -> int:
    session = _session(args)
    assurance = Assurance.connect(session, args.environment)
    project = _project(assurance, args.project)
    sink = archiver.open_sink(args.to, session.client("s3") if args.to.startswith("s3://") else None)
    run = archiver.archive_latest(assurance, sink, project, journal=args.journal)
    for prefix in run.written:
        print(prefix)
    print(f"{len(run.written)} snapshot(s) written", file=sys.stderr)
    return _report(run.errors)


def _open_snapshot(args: argparse.Namespace, location: str) -> archiver.Sink:
    s3 = _session(args).client("s3") if location.startswith("s3://") else None
    return archiver.open_sink(location, s3)


def _verify(args: argparse.Namespace) -> int:
    problems = archiver.verify(_open_snapshot(args, args.snapshot))
    for problem, path in problems:
        print(f"{problem}: {path}")
    if not problems:
        print("snapshot matches its manifest")
    return 1 if problems else 0


def _diff(args: argparse.Namespace) -> int:
    changes = snapshots.diff(_open_snapshot(args, args.older), _open_snapshot(args, args.newer))
    print(json.dumps(changes, indent=2) if args.json else snapshots.render(changes))
    return 0


if __name__ == "__main__":
    sys.exit(main())
