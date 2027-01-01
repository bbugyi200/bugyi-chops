"""Notice when a repository's scheduled release train stops landing releases."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sase.chops import ChopInvocation, ChopResultBuilder

from bugyi_chops._common import (
    context_vars,
    proposal_workspace,
    propose_supports_item,
    result_with_summary,
    run_chop,
    supports_findings,
    target_label,
    target_workspace_dir,
)
from bugyi_chops._report import start_report
from bugyi_chops.ci_watch import github_command_env, run_command

CHOP_NAME = "release_watch"
#: The train plans at most one release per calendar day of this zone.
TRAIN_ZONE = ZoneInfo("America/New_York")
FAILED_CONCLUSIONS = frozenset({"failure", "cancelled", "timed_out", "startup_failure"})
#: More than one day: a single bad day still has the next morning to recover.
MIN_FAILED_DAYS = 2
MAX_ATTEMPTS = 100
MAX_NAMED_JOBS = 3
DETAIL_LIMIT_CHARS = 300

RECIPE = """\
{project}'s daily release has stopped landing. Find the cause and repair it on \
{branch}, so that the next scheduled train publishes.

1. Read the memory `decisions:bob-cli-releases-ride-a-daily-train` and \
`docs/develop/releases/recover-a-failed-release.md`. Follow both.
2. Read the logs of the newest failed attempts. A cancelled job often hides the job \
that really failed, so look at several attempts.
3. Look for a bead about this failure before you change anything. If there is one, do \
its work, and close it with your evidence. Don't file a second one. If its repair \
landed after the newest attempt, change nothing and say so.
4. Repair the cause. Don't skip or weaken a test to get a green run.

Let the train publish. Never edit a version or CHANGELOG.md, never create or move a \
tag, never publish by hand, and leave RELEASES_PAUSED alone."""


class ReleaseWatchError(RuntimeError):
    """The state of the train is unknown."""


@dataclass(frozen=True)
class Attempt:
    """One completed scheduled run of the release workflow."""

    run_id: int
    started_at: datetime
    conclusion: str
    url: str

    @property
    def failed(self) -> bool:
        return self.conclusion in FAILED_CONCLUSIONS

    @property
    def day(self) -> str:
        return self.started_at.astimezone(TRAIN_ZONE).date().isoformat()


@dataclass(frozen=True)
class Release:
    tag: str
    published_at: datetime


@dataclass(frozen=True)
class Settings:
    repo: str
    workflow: str
    branch: str
    paused_variable: str
    standing_key: str
    gh_bin: str
    sase_bin: str

    @classmethod
    def from_invocation(cls, invocation: ChopInvocation) -> Settings:
        variables = context_vars(invocation)

        def text(name: str, default: str | None = None) -> str:
            value = variables.get(name, default)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"vars.{name} must be a non-blank string")
            return value.strip()

        repo = text("repo")
        if repo.count("/") != 1 or any(char.isspace() for char in repo):
            raise ValueError(f"vars.repo must be owner/name, not {repo!r}")
        return cls(
            repo=repo,
            workflow=text("workflow", "release.yml"),
            branch=text("branch", "master"),
            paused_variable=text("paused_variable", "RELEASES_PAUSED"),
            standing_key=text("standing_key", "release"),
            gh_bin=text("gh_bin", "gh"),
            sase_bin=text("sase_bin", "sase"),
        )


# --- The rule ----------------------------------------------------------------------


def failing_streak(attempts: Sequence[Attempt], release: Release) -> list[Attempt]:
    """Return the failed attempts since *release*, oldest first.

    A later attempt that succeeded ends the streak, also if it had nothing to
    publish. An attempt that ended in any other way says nothing.
    """
    streak: list[Attempt] = []
    for attempt in sorted(attempts, key=lambda item: item.started_at):
        if attempt.started_at <= release.published_at:
            continue
        if attempt.failed:
            streak.append(attempt)
        elif attempt.conclusion == "success":
            streak = []
    return streak


def is_stalled(streak: Sequence[Attempt]) -> bool:
    """Return whether the train failed on more than one New York day."""
    return len({attempt.day for attempt in streak}) >= MIN_FAILED_DAYS


def untried_repair(beads: Sequence[Mapping[str, Any]], newest: Attempt) -> str | None:
    """Return the finished repair that no completed attempt could include yet.

    A good repair must not count as a miss only because the next train has not
    left yet.
    """
    for bead in beads:
        closed_at = bead.get("closed_at")
        if bead.get("resolution") != "done" or not isinstance(closed_at, str):
            continue
        if _moment(closed_at) >= newest.started_at:
            return str(bead.get("id"))
    return None


def item_of(release: Release) -> str:
    """Name the finding. The next release starts a new one, without old misses."""
    return f"release after {release.tag}"


def evidence_of(
    release: Release, streak: Sequence[Attempt], jobs: Sequence[str], waiting: int
) -> str:
    newest = streak[-1]
    named = ", ".join(jobs[:MAX_NAMED_JOBS]) or f"no job reported ({newest.conclusion})"
    if len(jobs) > MAX_NAMED_JOBS:
        named += f" and {len(jobs) - MAX_NAMED_JOBS} more"
    count = f"{len(streak)}+" if len(streak) >= MAX_ATTEMPTS else str(len(streak))
    commits = "1 commit waits" if waiting == 1 else f"{waiting} commits wait"
    return (
        f"{named}; {count} attempts failed or were cancelled since {streak[0].day}; "
        f"{commits} since {release.tag}; newest attempt {newest.url}"
    )


# --- What GitHub and SASE say ------------------------------------------------------


def _moment(value: object) -> datetime:
    if not isinstance(value, str):
        raise ReleaseWatchError(f"not a time: {value!r}")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as error:
        raise ReleaseWatchError(f"not a time: {value!r}") from error
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _failure(what: str, detail: str) -> ReleaseWatchError:
    compact = " ".join(detail.split())[:DETAIL_LIMIT_CHARS]
    return ReleaseWatchError(f"cannot read {what}: {compact or 'no output'}")


def _parse_object(what: str, raw: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _failure(what, f"invalid JSON: {error}") from error
    if not isinstance(data, dict):
        raise _failure(what, "not a JSON object")
    return data


def _rows(what: str, data: Mapping[str, Any], key: str) -> list[dict[str, Any]]:
    rows = data.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _failure(what, f"no list of {key}")
    return rows


class Reader:
    """Read-only access to the train. Whatever cannot be read raises."""

    def __init__(self, settings: Settings, checkout: Path | None) -> None:
        self.settings = settings
        self.checkout = checkout

    def _get(self, what: str, path: str, *fields: str) -> dict[str, Any]:
        answer = self._call(path, *fields)
        if answer.returncode != 0:
            raise _failure(what, answer.stderr or answer.stdout)
        return _parse_object(what, answer.stdout)

    def _call(self, path: str, *fields: str) -> Any:
        settings = self.settings
        argv = [settings.gh_bin, "api", "--method", "GET", f"repos/{settings.repo}/{path}"]
        for field in fields:
            argv += ["-f", field]
        return run_command(argv, env=github_command_env())

    def release(self) -> Release:
        data = self._get("the last release", "releases/latest")
        tag = data.get("tag_name")
        if not isinstance(tag, str) or not tag:
            raise _failure("the last release", "it has no tag")
        return Release(tag, _moment(data.get("published_at")))

    def is_paused(self) -> bool:
        """The train runs only while the variable is exactly ``false``."""
        name = self.settings.paused_variable
        answer = self._call(f"actions/variables/{name}")
        if answer.returncode != 0:
            if "HTTP 404" in answer.stderr:
                return True
            raise _failure(name, answer.stderr or answer.stdout)
        return bool(_parse_object(name, answer.stdout).get("value") != "false")

    def attempts(self, release: Release) -> list[Attempt]:
        what = f"the runs of {self.settings.workflow}"
        since = release.published_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = self._get(
            what,
            f"actions/workflows/{self.settings.workflow}/runs",
            "event=schedule",
            "status=completed",
            f"branch={self.settings.branch}",
            f"per_page={MAX_ATTEMPTS}",
            f"created=>={since}",
        )
        return [
            Attempt(
                run_id=int(row["id"]),
                started_at=_moment(row.get("created_at")),
                conclusion=str(row.get("conclusion") or ""),
                url=str(row.get("html_url") or ""),
            )
            for row in _rows(what, data, "workflow_runs")
        ]

    def waiting_commits(self, release: Release) -> int:
        what = f"the commits since {release.tag}"
        data = self._get(what, f"compare/{release.tag}...{self.settings.branch}", "per_page=1")
        ahead = data.get("ahead_by")
        if not isinstance(ahead, int):
            raise _failure(what, "no count")
        return ahead

    def failed_jobs(self, attempt: Attempt) -> list[str]:
        """Return the jobs that kept *attempt* from publishing, failures first."""
        what = f"the jobs of run {attempt.run_id}"
        data = self._get(what, f"actions/runs/{attempt.run_id}/jobs", "per_page=100")
        found = [
            (str(job.get("conclusion")), str(job.get("name")))
            for job in _rows(what, data, "jobs")
            if job.get("conclusion") in FAILED_CONCLUSIONS
        ]
        found.sort(key=lambda job: job[0] == "cancelled")
        return [f"{name} {conclusion}" for conclusion, name in found]

    def repairs(self) -> list[dict[str, Any]]:
        """Return the reviewed runs of the standing task, open or not."""
        standing = [
            bead
            for bead in self._beads("standing")
            if bead.get("external_ref") == f"standing:{self.settings.standing_key}"
        ]
        if not standing:
            return []
        task = standing[0].get("id")
        return [
            bead
            for bead in self._beads()
            if isinstance(works_on := bead.get("works_on"), dict)
            and works_on.get("bead_id") == task
        ]

    def _beads(self, task_type: str | None = None) -> list[dict[str, Any]]:
        what = "the project's beads"
        if self.checkout is None:
            raise _failure(what, "the job has no project checkout")
        argv = [self.settings.sase_bin, "bead", "list", "-t", "task"]
        if task_type is not None:
            argv += ["-T", task_type]
        argv += ["-s", "all", "-n", "0", "-f", "json"]
        answer = run_command(argv, cwd=str(self.checkout))
        if answer.returncode != 0:
            raise _failure(what, answer.stderr or answer.stdout)
        return _rows(what, _parse_object(what, answer.stdout), "results")


# --- The job -----------------------------------------------------------------------


def _set_aside(invocation: ChopInvocation) -> AbstractSet[str]:
    raw = getattr(invocation.context, "set_aside", None)
    return frozenset(raw) if isinstance(raw, list | tuple | set | frozenset) else frozenset()


def _nothing(invocation: ChopInvocation, reason: str, detail: str) -> ChopResultBuilder:
    result = result_with_summary(
        invocation,
        CHOP_NAME,
        {"findings": 0, "proposals": 0},
        status="no_op",
        reason=reason,
        report=start_report("release watch").headline(detail, tone="ok"),
    )
    if supports_findings(result):
        result.findings = []
    return result


def _untried(invocation: ChopInvocation, repair: str) -> ChopResultBuilder:
    """Say that only the next train can judge *repair*.

    The result has no findings: an empty list would claim that the train is fine.
    """
    if not getattr(invocation, "can_report_undecided", False):
        # An older SASE has no better word for it.
        raise ReleaseWatchError(f"cannot tell yet: no release attempt has tried {repair}")
    undecided: Any = "undecided"  # not in the status type of an older SASE
    told = f"no release attempt has tried {repair} yet"
    result = result_with_summary(
        invocation,
        CHOP_NAME,
        {"proposals": 0},
        status=undecided,
        reason="repair_untried",
        report=start_report("release watch").headline(told, tone="info"),
    )
    # The summary line takes only a single word, and people read this sentence.
    result.reason = told
    return result


def build_result(invocation: ChopInvocation) -> ChopResultBuilder:
    settings = Settings.from_invocation(invocation)
    reader = Reader(settings, target_workspace_dir(invocation))
    release = reader.release()
    if reader.is_paused():
        return _nothing(invocation, "train_paused", f"{settings.repo} releases are paused")
    streak = failing_streak(reader.attempts(release), release)
    if not is_stalled(streak):
        return _nothing(invocation, "train_healthy", f"{release.tag} is the last release")
    waiting = reader.waiting_commits(release)
    if waiting == 0:
        return _nothing(invocation, "nothing_to_release", f"{release.tag} has every commit")
    if repair := untried_repair(reader.repairs(), streak[-1]):
        return _untried(invocation, repair)

    item = item_of(release)
    evidence = evidence_of(release, streak, reader.failed_jobs(streak[-1]), waiting)
    is_set_aside = item in _set_aside(invocation)
    result = result_with_summary(
        invocation,
        CHOP_NAME,
        {
            "findings": 1,
            "proposals": 0 if is_set_aside else 1,
            "attempts": len(streak),
            "waiting_commits": waiting,
        },
        status="no_op" if is_set_aside else "ok",
        reason="all_findings_set_aside" if is_set_aside else None,
        report=start_report("release watch").headline(evidence, tone="error"),
    )
    if not propose_supports_item(result):
        raise ReleaseWatchError("this SASE cannot take findings; update it")
    project = target_label(invocation, default=settings.repo)
    title = f"Repair {project}'s daily release"
    result.add_finding(item, evidence, title=title)
    if not is_set_aside:
        result.propose(
            RECIPE.format(project=project, branch=settings.branch),
            proposal_workspace(invocation),
            proposal_id="repair-release",
            item=item,
        )
    return result


def main() -> None:
    run_chop(
        CHOP_NAME,
        "Report a daily release train that has stopped landing releases",
        build_result,
    )


if __name__ == "__main__":
    main()
