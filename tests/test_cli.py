from __future__ import annotations

from pathlib import Path

import pytest

from assurance_ops import cli


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main([])
    assert stopped.value.code == 2
    assert "command" in capsys.readouterr().err


def test_connection_options_work_after_the_command() -> None:
    parser = cli._parser()
    before = parser.parse_args(["--profile", "audit", "verify", "x"])
    after = parser.parse_args(["verify", "x", "--profile", "audit", "--region", "eu-west-1"])

    assert before.profile == after.profile == "audit"
    assert (before.region, after.region) == (None, "eu-west-1")


@pytest.mark.parametrize("option", ["--lookback-days", "--reconcile"])
def test_day_counts_must_be_positive(option: str) -> None:
    with pytest.raises(SystemExit):
        cli.main(["usage", option, "0"])


def test_missing_snapshot_is_reported_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["verify", str(tmp_path / "absent")]) == 1
    assert capsys.readouterr().err.startswith("assurance-ops: ")
