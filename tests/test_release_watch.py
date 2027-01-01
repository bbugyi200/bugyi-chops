from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import FindingsCapableResult

from bugyi_chops import _common, release_watch
from bugyi_chops.ci_watch import CommandResult
from bugyi_chops.release_watch import Release, failing_streak, is_stalled, main

RunChop = Callable[..., dict[str, Any]]

#: Every scheduled attempt of bob-cli's train from December 15 to 30, 2026.
ATTEMPTS = """\
2026-12-15T08:00:02Z success
2026-12-16T03:43:27Z success
2026-12-16T04:52:09Z success
2026-12-16T18:56:18Z failure
2026-12-16T20:03:27Z success
2026-12-17T15:04:19Z failure
2026-12-17T16:57:26Z failure
2026-12-18T14:59:49Z cancelled
2026-12-18T16:29:58Z failure
2026-12-19T14:09:15Z failure
2026-12-19T15:36:47Z failure
2026-12-20T14:31:48Z failure
2026-12-20T15:52:18Z cancelled
2026-12-21T17:54:26Z failure
2026-12-21T19:57:38Z failure
2026-12-22T15:52:02Z failure
2026-12-22T17:42:39Z failure
2026-12-23T15:46:56Z failure
2026-12-23T17:36:17Z failure
2026-12-24T15:41:51Z failure
2026-12-24T17:27:32Z failure
2026-12-25T15:42:54Z failure
2026-12-25T17:24:13Z failure
2026-12-26T14:53:44Z failure
2026-12-26T16:40:25Z failure
2026-12-27T15:20:09Z failure
2026-12-27T17:07:35Z failure
2026-12-28T18:59:45Z failure
2026-12-28T21:11:00Z failure
2026-12-29T16:31:22Z failure
2026-12-29T18:18:24Z failure
2026-12-30T16:04:34Z failure
2026-12-30T18:07:02Z failure
"""
V0_9_1 = ("v0.9.1", "2026-12-15T06:16:24Z")
V0_10_0 = ("v0.10.0", "2026-12-16T21:54:26Z")
ITEM = "release after v0.10.0"


def _runs(until: str = "2027") -> list[dict[str, Any]]:
    """Return the attempts before *until* as GitHub lists them, newest first."""
    rows = [line.split() for line in ATTEMPTS.splitlines()]
    return [
        {
            "id": index,
            "created_at": moment,
            "conclusion": conclusion,
            "html_url": f"https://example.test/{index}",
        }
        for index, (moment, conclusion) in enumerate(rows)
        if moment < until
    ][::-1]


class FakeTrain:
    """Answers for ``gh`` and ``sase``."""

    def __init__(self) -> None:
        self.release: tuple[str, str | None] = V0_10_0
        self.paused: CommandResult = self.json({"value": "false"})
        self.runs: list[dict[str, Any]] = _runs()
        self.waiting: object = 391
        self.jobs: list[dict[str, str]] = [
            {"name": "macos / integration", "conclusion": "cancelled"},
            {"name": "ci / lint", "conclusion": "success"},
            {"name": "macos / unit", "conclusion": "failure"},
        ]
        self.beads: list[dict[str, Any]] = [
            {"id": "bob-cli-s1", "task_type": "standing", "external_ref": "standing:release"},
            {"id": "bob-cli-s2", "task_type": "standing", "external_ref": "standing:docs"},
        ]
        self.broken: dict[str, CommandResult] = {}
        self.calls: list[list[str]] = []

    @staticmethod
    def json(data: object) -> CommandResult:
        return CommandResult(0, json.dumps(data), "")

    def repair(self, closed_at: str | None, resolution: str | None = "done") -> None:
        self.beads.append(
            {
                "id": "bob-cli-r1",
                "task_type": "bob",
                "closed_at": closed_at,
                "resolution": resolution,
                "works_on": {"bead_id": "bob-cli-s1", "close": "never"},
            }
        )

    def __call__(self, argv: Sequence[str], **_: Any) -> CommandResult:
        call = list(argv)
        self.calls.append(call)
        line = " ".join(call)
        for part, answer in self.broken.items():
            if part in line:
                return answer
        if call[0] == "sase":
            beads = self.beads
            if "-T" in call:
                kind = call[call.index("-T") + 1]
                beads = [bead for bead in beads if bead["task_type"] == kind]
            return self.json({"results": beads})
        if "releases/latest" in line:
            tag, published_at = self.release
            return self.json({"tag_name": tag, "published_at": published_at})
        if "actions/variables" in line:
            return self.paused
        if "workflows/release.yml/runs" in line:
            return self.json({"workflow_runs": self.runs})
        if "compare/" in line:
            return self.json({"ahead_by": self.waiting})
        assert "/jobs" in line, line
        return self.json({"jobs": self.jobs})


@pytest.fixture
def train(monkeypatch: pytest.MonkeyPatch) -> FakeTrain:
    fake = FakeTrain()
    monkeypatch.setattr(release_watch, "run_command", fake)
    return fake


@pytest.fixture
def check(
    train: FakeTrain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., FindingsCapableResult]:
    """Run the job body with a result builder that takes findings."""
    monkeypatch.setattr(_common, "ChopResultBuilder", FindingsCapableResult)

    def run(*, can_report_undecided: bool = False, **context: Any) -> FindingsCapableResult:
        from types import SimpleNamespace

        from sase.chops import ChopLogger

        values: dict[str, Any] = {
            "target": {
                "name": "bob-cli",
                "workspace": "gh:bobs-org/bob-cli",
                "workspace_dir": str(tmp_path),
            },
            "vars": {"repo": "bobs-org/bob-cli"},
            "set_aside": [],
            **context,
        }
        invocation: Any = SimpleNamespace(
            context=SimpleNamespace(**values),
            logger=ChopLogger(),
            can_report_undecided=can_report_undecided,
        )
        result: Any = release_watch.build_result(invocation)
        assert isinstance(result, FindingsCapableResult)
        return result

    return run


Check = Callable[..., FindingsCapableResult]


def test_the_attempts_since_december_16_are_one_finding(train: FakeTrain, check: Check) -> None:
    result = check()

    assert result.findings == [
        {
            "item": ITEM,
            "title": "Repair bob-cli's daily release",
            "evidence": (
                "macos / unit failure, macos / integration cancelled; "
                "28 attempts failed or were cancelled since 2026-12-17; "
                "391 commits wait since v0.10.0; newest attempt https://example.test/32"
            ),
        }
    ]
    [proposal] = result.proposed_launches
    assert proposal["item"] == ITEM
    assert proposal["workspace"] == "gh:bobs-org/bob-cli"
    assert "decisions:bob-cli-releases-ride-a-daily-train" in proposal["prompt"]
    # Bob puts the prompt into a sase block, where macros and directives would act.
    assert not {"#", "%"} & set(proposal["prompt"])


def test_a_day_with_a_good_release_is_no_finding(train: FakeTrain, check: Check) -> None:
    """The first slot of December 16 failed, and the second one released 0.10.0."""
    train.runs = _runs(until="2026-12-17T05")
    for release in (V0_9_1, V0_10_0):
        train.release = release
        result = check()
        assert (result.status, result.reason) == ("no_op", "train_healthy")
        assert result.findings == [] and result.proposed_launches == []


def test_the_second_bad_new_york_day_is_the_first_finding(check: Check, train: FakeTrain) -> None:
    train.runs = _runs(until="2026-12-18T14")
    assert check().findings == []
    train.runs = _runs(until="2026-12-18T15")
    assert len(check().findings or []) == 1


def test_days_are_counted_in_new_york(train: FakeTrain, check: Check) -> None:
    train.runs = [
        {"id": 1, "created_at": "2026-12-17T15:00:00Z", "conclusion": "failure"},
        {"id": 2, "created_at": "2026-12-18T04:59:00Z", "conclusion": "failure"},
    ]
    assert check().findings == []


def test_a_later_success_ends_the_streak_and_a_skipped_run_does_not() -> None:
    def attempt(day: int, conclusion: str) -> release_watch.Attempt:
        moment = release_watch._moment(f"2026-12-{day}T15:00:00Z")
        return release_watch.Attempt(day, moment, conclusion, "")

    release = Release("v1", release_watch._moment("2026-12-16T21:00:00Z"))
    failed = [attempt(17, "failure"), attempt(18, "timed_out")]
    assert is_stalled(failing_streak([*failed, attempt(19, "skipped")], release))
    assert failing_streak([*failed, attempt(19, "success")], release) == []


@pytest.mark.parametrize("value", ["true", "", "False"])
def test_a_paused_train_starts_nothing(train: FakeTrain, check: Check, value: str) -> None:
    train.paused = train.json({"value": value})
    result = check()
    assert result.reason == "train_paused"
    assert result.findings == [] and result.proposed_launches == []


def test_a_missing_pause_variable_means_paused(train: FakeTrain, check: Check) -> None:
    train.paused = CommandResult(1, "", "gh: Not Found (HTTP 404)")
    assert check().reason == "train_paused"


def test_nothing_waits_for_a_release(train: FakeTrain, check: Check) -> None:
    train.waiting = 0
    result = check()
    assert result.reason == "nothing_to_release" and result.findings == []


def test_an_item_that_is_set_aside_is_still_found(check: Check) -> None:
    result = check(set_aside=[ITEM])
    assert len(result.findings or []) == 1
    assert (result.reason, result.proposed_launches) == ("all_findings_set_aside", [])


def test_a_repair_that_no_attempt_tried_is_not_judged(train: FakeTrain, check: Check) -> None:
    train.repair("2026-12-30T18:30:00Z")
    result = check(can_report_undecided=True)
    told = "no release attempt has tried bob-cli-r1 yet"
    assert (result.status, result.reason) == ("undecided", told)
    assert result.summary == "release_watch: proposals=0 reason=repair_untried"
    assert result.report is not None
    [headline] = result.report.to_dict()["blocks"]
    assert (headline["text"], headline["tone"]) == (told, "info")
    # An empty list would claim that the repair works.
    assert result.findings is None and result.proposed_launches == []


def test_an_untried_repair_is_an_error_for_an_older_sase(
    train: FakeTrain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: RunChop,
    capsys: pytest.CaptureFixture[str],
) -> None:
    train.repair("2026-12-30T18:30:00Z")
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target={"name": "bob-cli", "workspace_dir": str(tmp_path)},
        variables={"repo": "bobs-org/bob-cli"},
    )
    assert (result["status"], result["proposed_launches"]) == ("check_error", [])
    assert "no release attempt has tried bob-cli-r1" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("closed_at", "resolution"),
    [
        ("2026-12-30T17:00:00Z", "done"),  # the attempt at 18:07 tried it
        ("2026-12-30T18:30:00Z", "canceled"),
        (None, None),  # still at work or in review
    ],
)
def test_other_repairs_leave_the_finding(
    train: FakeTrain, check: Check, closed_at: str | None, resolution: str | None
) -> None:
    train.repair(closed_at, resolution)
    assert len(check().findings or []) == 1


def test_a_task_that_does_not_exist_yet_has_no_repairs(train: FakeTrain, check: Check) -> None:
    train.beads = []
    assert len(check().findings or []) == 1


def test_evidence_stays_short(train: FakeTrain, check: Check) -> None:
    train.waiting = 1
    train.jobs = [{"name": f"job {n}", "conclusion": "failure"} for n in range(5)]
    [finding] = check().findings or []
    assert "job 2 failure and 2 more;" in finding["evidence"]
    assert "1 commit waits since" in finding["evidence"]
    train.jobs = []
    [finding] = check().findings or []
    assert finding["evidence"].startswith("no job reported (failure);")


@pytest.mark.parametrize(
    ("part", "answer"),
    [
        ("releases/latest", CommandResult(1, "", "connection refused")),
        ("releases/latest", CommandResult(0, "{}", "")),
        ("actions/variables", CommandResult(1, "", "HTTP 403")),
        ("release.yml/runs", CommandResult(0, "not json", "")),
        ("release.yml/runs", CommandResult(0, "[]", "")),
        ("release.yml/runs", CommandResult(0, "{}", "")),
        ("release.yml/runs", CommandResult(0, '{"workflow_runs": [{"id": 1}]}', "")),
        ("compare/", CommandResult(0, "{}", "")),
        ("/jobs", CommandResult(1, "HTTP 502", "")),
        ("bead list", CommandResult(2, "", "locked")),
    ],
)
def test_what_cannot_be_read_is_an_error(
    train: FakeTrain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: RunChop,
    part: str,
    answer: CommandResult,
) -> None:
    train.broken[part] = answer
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target={"name": "bob-cli", "workspace_dir": str(tmp_path)},
        variables={"repo": "bobs-org/bob-cli"},
    )
    assert result["status"] == "check_error"
    assert result["proposed_launches"] == []


def test_a_bad_time_and_a_missing_checkout_are_errors(train: FakeTrain, check: Check) -> None:
    with pytest.raises(release_watch.ReleaseWatchError, match="no project checkout"):
        check(target={"name": "bob-cli", "workspace": "gh:bobs-org/bob-cli"})
    train.release = ("v0.10.0", "yesterday")
    with pytest.raises(release_watch.ReleaseWatchError, match="not a time"):
        check()


@pytest.mark.parametrize("variables", [{}, {"repo": "bob-cli"}, {"repo": "a/b", "branch": ""}])
def test_bad_settings_are_refused(check: Check, variables: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="vars"):
        check(vars=variables)


def test_a_sase_without_findings_starts_nothing(
    train: FakeTrain,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: RunChop,
) -> None:
    """Without items, a run could never be judged."""
    monkeypatch.setattr(release_watch, "propose_supports_item", lambda _result: False)
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target={"name": "bob-cli", "workspace_dir": str(tmp_path)},
        variables={"repo": "bobs-org/bob-cli"},
    )
    assert (result["status"], result["proposed_launches"]) == ("check_error", [])


def test_the_job_only_reads(train: FakeTrain, check: Check) -> None:
    check()
    for call in train.calls:
        assert call[:4] == ["gh", "api", "--method", "GET"] or call[:3] == ["sase", "bead", "list"]
