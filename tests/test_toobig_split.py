from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shlex
import subprocess
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sase.chops
from rich.cells import cell_len
from rich.style import Style
from rich.text import Text
from sase.agent.names import iter_agent_name_key_markers
from sase.axe.chop_proposal_launch import launch_chop_proposals
from sase.axe.chop_proposals import plan_chop_proposals, prepare_chop_proposals
from sase.axe.chop_script_context import ChopScriptContext
from sase.chops import ChopLogger, ChopResultBuilder
from sase.core.axe_chop_facade import validate_chop_result
from sase.feature_flags import override_flags

try:
    from sase.macro.directives import extract_prompt_directives
except ImportError:  # older sase without the macro rename
    from sase.xprompt.directives import extract_prompt_directives

from bugyi_chops._common import safe_fragment
from bugyi_chops.toobig_split import (
    CLAN_SUMMARY_FACTS_STYLE,
    CLAN_SUMMARY_FYI_STYLE,
    CLAN_SUMMARY_HEADER_STYLE,
    CLAN_SUMMARY_MAX_ROWS,
    CLAN_SUMMARY_MISSION_STYLE,
    CLAN_SUMMARY_NEUTRAL_STYLE,
    CLAN_SUMMARY_SECTION_STYLE,
    CLAN_SUMMARY_VIOLATION_STYLE,
    CLAN_SUMMARY_WARNING_STYLE,
    CLAN_SUMMARY_WIDTH,
    MAX_PROPOSALS_ERROR,
    PROPOSAL_MODEL,
    FileEntry,
    _admission_prompt,
    _agent_name,
    _elide_path,
    _file_digest,
    _finding_evidence,
    _ledger_path,
    _line_count,
    _path_digest,
    _priority_key,
    _proposal_prompt,
    _render_clan_summary,
    _select_entries,
    build_result,
    main,
)

MODEL_DIRECTIVE = f"%model:{PROPOSAL_MODEL}"

MISSION_LINES = [
    "MISSION",
    "Decompose oversized Python modules into focused, reviewable units",
    "without changing behavior.",
]


def _parse_condition_prompt(prompt: str, path: str, floor: int) -> tuple[str, str]:
    assert prompt.count("%if::") == 1
    assert prompt.count("```bash") == 1
    assert prompt.endswith(f"%auto #split_file:{path}")
    with override_flags(typed_launch_units=True):
        cleaned, directives = extract_prompt_directives(prompt)
    assert directives.if_code is not None
    assert directives.if_code.language == "bash"
    assert directives.wait_priority is None
    assert directives.wait_runners is None
    body = directives.if_code.source
    assert f"path={shlex.quote(path)}" in body
    assert f"line_count > {floor}" in body
    assert "%if" not in cleaned
    assert "line_count" not in cleaned
    assert "%queue(" not in cleaned
    assert f"#split_file:{path}" in cleaned
    return cleaned, body


def _condition_body(path: str, floor: int) -> str:
    return _parse_condition_prompt(_admission_prompt(path, floor), path, floor)[1]


def _run_condition(repo: Path, body: str) -> int:
    return subprocess.run(
        ["bash", "-c", body],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
    ).returncode


def _write_lines(path: Path, count: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n" * count, encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_toobig_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    monkeypatch.setenv("SASE_HOME", str(tmp_path / "sase-home"))


def _known_project_resolver(repo: Path, project_file: Path) -> SimpleNamespace:
    return SimpleNamespace(
        workflow_type="git",
        ref="demo",
        workspace_dir=str(repo),
        project_file=str(project_file),
    )


def _fake_toobig(tmp_path: Path) -> Path:
    script = tmp_path / "fake-toobig"
    script.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$*" >> "$BUGYI_TEST_TOOBIG_CALLS"
if [ "${BUGYI_TEST_TOOBIG_FAIL_TREE:-}" = "$2" ]; then
    printf '%s\\n' "${BUGYI_TEST_TOOBIG_FAIL_DETAIL:-scanner exploded for $2}" >&2
    exit 23
fi
case "$2" in
    src) printf '%b' "${BUGYI_TEST_TOOBIG_SRC:-}" ;;
    tests) printf '%b' "${BUGYI_TEST_TOOBIG_TESTS:-}" ;;
    lib) printf '%b' "${BUGYI_TEST_TOOBIG_LIB:-}" ;;
    *) printf 'unexpected tree: %s\\n' "$2" >&2; exit 24 ;;
esac
exit "${BUGYI_TEST_TOOBIG_EXIT:-0}"
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _fake_sase(tmp_path: Path, repo: Path) -> Path:
    fake_bin = tmp_path / "sase-bin"
    fake_bin.mkdir(exist_ok=True)
    script = fake_bin / "sase"
    project_json = json.dumps(
        {
            "workspace_dir": str(repo),
            "vcs_kind": "gh",
            "effective_project_name": "demo",
        },
        separators=(",", ":"),
    )
    script.write_text(
        f"""#!/bin/sh
set -eu
case "${{BUGYI_TEST_PROJECT_MODE:-ok}}" in
    ok)
        printf '%s\\n' '{project_json}'
        ;;
    fail) printf 'project unavailable\\n' >&2; exit 17 ;;
    invalid) printf '{{not-json\\n' ;;
    array) printf '[]\\n' ;;
    missing) printf '{{"workspace_dir":"{repo}"}}\\n' ;;
esac
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return fake_bin


def _target(repo: Path) -> dict[str, str]:
    return {
        "name": "demo",
        "workspace": "gh:example/demo",
        "workspace_dir": str(repo),
    }


def _assert_raw_proposals_use_medium_model(proposals: list[dict[str, Any]]) -> None:
    assert proposals
    assert all(proposal["model"] == PROPOSAL_MODEL for proposal in proposals)


def _assert_planned_prompts_use_medium_model(prompts: list[str]) -> None:
    assert prompts
    assert all(prompt.count(MODEL_DIRECTIVE) == 1 for prompt in prompts)
    assert all(prompt.count("%model:") == 1 for prompt in prompts)
    parsed = [extract_prompt_directives(prompt)[1] for prompt in prompts]
    assert all(directives.model == "medium" for directives in parsed)
    assert all(getattr(directives, "model_alias", "medium") == "medium" for directives in parsed)


def _assert_planned_prompts_use_lumberjack_wait_runners(prompts: list[str]) -> None:
    assert prompts
    parsed = [extract_prompt_directives(prompt)[1] for prompt in prompts]
    assert all(directives.wait_runners == 3 for directives in parsed)
    assert all(directives.wait_priority is None for directives in parsed)
    for prompt in prompts:
        assert "priority=" not in prompt
        if "%queue(" in prompt:
            assert "%queue(capacity=3)" in prompt or "%queue(runners=3)" in prompt


def _keyed_markers(value: str) -> list[str]:
    return [
        marker.id
        for marker in iter_agent_name_key_markers(value)
        if marker.braced and marker.id is not None
    ]


def _assert_keyed_basename_template(agent_name: str, path: str) -> None:
    assert agent_name == _agent_name(path)
    assert _keyed_markers(agent_name) == [_path_digest(path)]
    slug = safe_fragment(Path(path).stem, fallback="file")
    assert agent_name == f"{slug}.{{@{_path_digest(path)}}}"
    assert "split_file." not in agent_name
    assert "/" not in agent_name
    assert "\\" not in agent_name


def _require_typed_chop_launch() -> None:
    module = pytest.importorskip("sase_core_rs")
    if not hasattr(module, "validate_task_dispatch"):
        pytest.skip("installed sase_core_rs is missing validate_task_dispatch")


def _freeze_agent_name_allocation(monkeypatch: pytest.MonkeyPatch) -> None:
    import sase.agent.names as agent_names

    monkeypatch.setattr(agent_names, "get_reserved_agent_names", set)
    monkeypatch.setattr(agent_names, "get_reserved_clan_names", set)
    monkeypatch.setattr(agent_names, "agent_name_allocation_lock", nullcontext)
    for name in (
        "get_reserved_family_names",
        "get_reserved_agent_session_names",
        "get_reserved_agent_session_names_for_display",
    ):
        if hasattr(agent_names, name):
            monkeypatch.setattr(agent_names, name, set)


def _capturing_launcher(
    dispatched: list[str],
    tmp_path: Path,
    repo: Path,
) -> Callable[..., list[SimpleNamespace]]:
    def _launch(
        prompt: str,
        *,
        extra_env: dict[str, str],
        **_kwargs: object,
    ) -> list[SimpleNamespace]:
        dispatched.append(prompt)
        assert extra_env["SASE_CHOP_NAME"] == "toobig_split"
        directives = extract_prompt_directives(prompt)[1]
        name = directives.name or f"captured-{len(dispatched)}"
        return [
            SimpleNamespace(
                pid=500 + len(dispatched),
                agent_name=name,
                workspace_num=2,
                workspace_dir=str(repo),
                project_name="demo",
                workflow_name="ace(run)-260823_120000",
                cl_name="demo",
                timestamp="260823_120000",
                artifacts_dir=str(tmp_path / "artifacts" / "20260823120000"),
            )
        ]

    return _launch


def _seed_tree(base: Path) -> None:
    (base / "src/pkg").mkdir(parents=True)
    (base / "tests").mkdir()
    (base / "src/pkg/large.py").write_text("x = 1\n", encoding="utf-8")
    (base / "src/pkg/shared.py").write_text("y = 2\n", encoding="utf-8")
    (base / "tests/large.py").write_text("z = 3\n", encoding="utf-8")


def _prepare_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _seed_tree(repo)
    return repo


def _run_git(args: list[str], cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def _init_git(path: Path) -> None:
    _run_git(["init", "-q"], path)
    _run_git(["config", "user.email", "test@test.com"], path)
    _run_git(["config", "user.name", "Test"], path)


def _git_commit_all(repo: Path, message: str) -> None:
    _run_git(["add", "-A"], repo)
    _run_git(["commit", "-q", "-m", message], repo)


def _git_push_main(repo: Path) -> None:
    _run_git(["push", "-q", "origin", "main"], repo)


def _init_bare_upstream(tmp_path: Path) -> Path:
    upstream = tmp_path / "upstream.git"
    _run_git(["init", "-q", "--bare", str(upstream)], tmp_path)
    _run_git(["symbolic-ref", "HEAD", "refs/heads/main"], upstream)
    return upstream


def _write_project_file(path: Path, *, primary: Path) -> Path:
    path.write_text(
        "\n".join(
            [
                f"WORKSPACE_DIR: {primary}",
                "",
                "NAME: demo",
                "DESCRIPTION:",
                "  toobig_split condition-workspace lease fixture",
                "STATUS: Ready",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return path


def _leaseable_repo(tmp_path: Path) -> Path:
    """A real git checkout that a condition-workspace lease can clone."""
    upstream = _init_bare_upstream(tmp_path)
    repo = _prepare_repo(tmp_path)
    _init_git(repo)
    _git_commit_all(repo, "initial")
    _run_git(["branch", "-M", "main"], repo)
    _run_git(["remote", "add", "origin", str(upstream)], repo)
    _git_push_main(repo)
    return repo


def _stale_repo_behind_upstream(tmp_path: Path, paths: list[str]) -> Path:
    """Build the incident topology from the epic plan's evidence.

    A separate ``writer`` checkout pushes the already-split files straight to
    the configured upstream while ``repo`` -- the chop/source checkout that
    scans and proposes -- never pulls that push, so it stays stale.
    """
    upstream = _init_bare_upstream(tmp_path)
    writer = tmp_path / "writer"
    _seed_tree(writer)
    _init_git(writer)
    for path in paths:
        _write_lines(writer / path, 701)
    _git_commit_all(writer, "oversized")
    _run_git(["branch", "-M", "main"], writer)
    _run_git(["remote", "add", "origin", str(upstream)], writer)
    _git_push_main(writer)

    repo = tmp_path / "repo"
    _run_git(["clone", "-q", str(upstream), str(repo)], tmp_path)

    for path in paths:
        _write_lines(writer / path, 699)
    _git_commit_all(writer, "split")
    _git_push_main(writer)

    return repo


def _scan_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
    repo: Path,
    listed: dict[str, str],
    *,
    variables: dict[str, Any] | None = None,
    set_aside: Sequence[str] | None = None,
) -> dict[str, Any]:
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    for tree, payload in listed.items():
        monkeypatch.setenv(f"BUGYI_TEST_TOOBIG_{tree.upper()}", payload)
    extra = {"toobig": str(scanner), **(variables or {})}
    return run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables=extra,
        set_aside=set_aside,
    )


def test_clan_summary_has_canonical_text_styles_and_width() -> None:
    summary = _render_clan_summary(
        [
            FileEntry("sase/ace/tui/app.py", 1_214, tree="src"),
            FileEntry("sase/axe/run_agent_runner.py", 902, tree="src"),
            FileEntry("tests/deep/path/test_foo.py", 731, tree="tests"),
        ],
        2,
        (1000, 850, 700),
        selected=1,
    )
    rendered = Text.from_markup(summary)

    assert rendered.plain.splitlines() == [
        "◆ TOOBIG SPLIT · 1 OF 3 FILES",
        *MISSION_LINES,
        "",
        "TARGETS",
        "▲ 1,214  sase/ace/tui/app.py",
        "◆   902  sase/axe/run_agent_runner.py",
        "•   731  tests/deep/path/test_foo.py",
        "",
        "2 scan roots · limits 1,000 / 850 / 700 · floor 700 · worst-first",
    ]
    lines = rendered.split("\n")
    styled_lines = [line for line in lines if line.plain]
    assert [Style.parse(str(line.spans[0].style)) for line in styled_lines] == [
        Style.parse(CLAN_SUMMARY_HEADER_STYLE),
        Style.parse(CLAN_SUMMARY_SECTION_STYLE),
        Style.parse(CLAN_SUMMARY_MISSION_STYLE),
        Style.parse(CLAN_SUMMARY_MISSION_STYLE),
        Style.parse(CLAN_SUMMARY_SECTION_STYLE),
        Style.parse(CLAN_SUMMARY_VIOLATION_STYLE),
        Style.parse(CLAN_SUMMARY_WARNING_STYLE),
        Style.parse(CLAN_SUMMARY_FYI_STYLE),
        Style.parse(CLAN_SUMMARY_FACTS_STYLE),
    ]
    assert all(
        len(line.spans) == 1 and line.spans[0].start == 0 and line.spans[0].end == len(line)
        for line in styled_lines
    )
    assert max(line.cell_len for line in lines) <= CLAN_SUMMARY_WIDTH
    assert "]]" not in summary


def test_clan_summary_handles_one_file_and_formats_custom_limits() -> None:
    summary = _render_clan_summary(
        [FileEntry("src/only.py", 1_002, tree="src")],
        3,
        (12_000, 3_456, 1_001),
        selected=1,
    )
    rendered = Text.from_markup(summary)

    assert rendered.plain.splitlines() == [
        "◆ TOOBIG SPLIT · 1 OF 1 FILE",
        *MISSION_LINES,
        "",
        "TARGETS",
        "• 1,002  src/only.py",
        "",
        "3 scan roots · limits 12,000 / 3,456 / 1,001 · floor 1,001 · worst-first",
    ]
    assert max(line.cell_len for line in rendered.split("\n")) <= CLAN_SUMMARY_WIDTH


def test_clan_summary_renders_mixed_severities_with_redundant_glyphs() -> None:
    summary = _render_clan_summary(
        [
            FileEntry("src/neutral.py", 700),
            FileEntry("src/fyi.py", 701),
            FileEntry("src/warning.py", 851),
            FileEntry("src/violation.py", 1_001),
        ],
        1,
        (1000, 850, 700),
    )
    lines = Text.from_markup(summary).split("\n")
    target_rows = lines[6:10]

    assert [line.plain for line in target_rows] == [
        "▲ 1,001  src/violation.py",
        "◆   851  src/warning.py",
        "•   701  src/fyi.py",
        "·   700  src/neutral.py",
    ]
    assert [Style.parse(str(line.spans[0].style)) for line in target_rows] == [
        Style.parse(CLAN_SUMMARY_VIOLATION_STYLE),
        Style.parse(CLAN_SUMMARY_WARNING_STYLE),
        Style.parse(CLAN_SUMMARY_FYI_STYLE),
        Style.parse(CLAN_SUMMARY_NEUTRAL_STYLE),
    ]


def test_clan_summary_elides_a_long_path_from_the_left() -> None:
    long_path = "src/" + "/".join(["deeply_nested_package"] * 6) + "/test_foo.py"
    summary = _render_clan_summary(
        [FileEntry(long_path, 1_234)],
        1,
        (1000, 850, 700),
    )
    target_row = Text.from_markup(summary).split("\n")[6]
    rendered_path = target_row.plain.split("  ", 1)[1]

    assert rendered_path.startswith("…/")
    assert rendered_path.endswith("/test_foo.py")
    assert long_path not in target_row.plain
    assert target_row.cell_len <= CLAN_SUMMARY_WIDTH
    assert _elide_path("src/short.py", 20) == "src/short.py"
    assert cell_len(_elide_path(long_path, 20)) <= 20


def test_clan_summary_sorts_unknown_counts_last_and_aligns_count_column() -> None:
    summary = _render_clan_summary(
        [
            FileEntry("src/missing.py", None),
            FileEntry("src/small.py", 9),
            FileEntry("src/largest.py", 12_345),
        ],
        1,
        (1000, 850, 700),
    )
    target_rows = Text.from_markup(summary).split("\n")[6:9]

    assert [line.plain for line in target_rows] == [
        "▲ 12,345  src/largest.py",
        "·      9  src/small.py",
        "·      ?  src/missing.py",
    ]
    assert Style.parse(str(target_rows[-1].spans[0].style)) == Style.parse(
        CLAN_SUMMARY_NEUTRAL_STYLE
    )
    assert len({line.plain.index("src/") for line in target_rows}) == 1


def test_clan_summary_caps_target_rows_and_reports_overflow() -> None:
    entries = [
        FileEntry(f"src/file_{index:02}.py", 2_000 - index)
        for index in range(CLAN_SUMMARY_MAX_ROWS + 2)
    ]
    summary = _render_clan_summary(entries, 2, (1000, 850, 700), selected=1)
    lines = Text.from_markup(summary).split("\n")
    target_block = lines[6:-2]

    assert lines[0].plain == f"◆ TOOBIG SPLIT · 1 OF {len(entries)} FILES"
    assert len(target_block) == CLAN_SUMMARY_MAX_ROWS + 1
    assert target_block[-1].plain == "…and 2 more"
    assert Style.parse(str(target_block[-1].spans[0].style)) == Style.parse(
        CLAN_SUMMARY_FACTS_STYLE
    )
    assert max(line.cell_len for line in lines) <= CLAN_SUMMARY_WIDTH


def test_line_count_uses_newline_semantics_and_handles_missing_files(tmp_path: Path) -> None:
    source = tmp_path / "source.py"
    source.write_bytes(b"first\nsecond\nunterminated")

    assert _line_count(source) == 2
    assert _line_count(tmp_path / "missing.py") is None


def test_scan_deduplicates_files_and_emits_one_worst_first_proposal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    paths = ["src/pkg/large.py", "src/pkg/shared.py", "tests/large.py"]
    for path in paths:
        _write_lines(repo / path, 701)
    scanner = _fake_toobig(tmp_path)
    calls = tmp_path / "calls"
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(calls))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\nsrc/pkg/shared.py\\n")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_TESTS", "src/pkg/shared.py\\ntests/large.py\\n")

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
        verbose=True,
    )

    assert result["status"] == "ok"
    assert result["counters"] == {"files": 3, "proposals": 1, "trees": 2}
    proposals = result["proposed_launches"]
    _assert_raw_proposals_use_medium_model(proposals)
    assert len(proposals) == 1
    _parse_condition_prompt(proposals[0]["prompt"], "src/pkg/large.py", 700)
    assert not proposals[0].get("dedupe_key")
    assert proposals[0].get("wait_on") is None
    _assert_keyed_basename_template(proposals[0]["agent_name"], "src/pkg/large.py")
    assert proposals[0]["agent_name"].startswith("large.{@")
    assert proposals[0]["clan"] == "toobig-@"
    summary_plain = Text.from_markup(proposals[0]["clan_summary"]).plain
    assert "◆ TOOBIG SPLIT · 1 OF 3 FILES" in summary_plain
    assert "worst-first" in summary_plain
    assert "src/pkg/large.py" in summary_plain
    assert "src/pkg/shared.py" in summary_plain
    assert "tests/large.py" in summary_plain
    assert proposals[0]["workspace"] == "gh:example/demo"
    report_rows = next(block for block in result["report"]["blocks"] if block["kind"] == "rows")[
        "rows"
    ]
    assert {row["cells"][1] for row in report_rows} == {
        "src/pkg/large.py",
        "src/pkg/shared.py",
        "tests/large.py",
    }
    assert all(row["tone"] == "info" and row["glyph"] == "•" for row in report_rows)
    validate_chop_result(result)
    assert calls.read_text(encoding="utf-8").splitlines() == [
        "--files-only src 1000 850 700",
        "--files-only tests 1000 850 700",
    ]


def test_scan_agent_name_uses_keyed_basename_not_parent_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    long_path = "src/pkg/section_abcdefghijklmnopqrstuvwxyz0123456789/trailing_module.py"
    (repo / long_path).parent.mkdir(parents=True, exist_ok=True)
    _write_lines(repo / long_path, 701)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", f"{long_path}\n")

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )

    assert result["status"] == "ok"
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    name = result["proposed_launches"][0]["agent_name"]
    _assert_keyed_basename_template(name, long_path)
    assert name.startswith("trailing_module.{@")
    assert "section_abcdefghijklmnopqrstuvwxyz0123456789" not in name


def test_sase_planning_emits_one_summary_for_the_selected_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    for path in ("src/pkg/large.py", "src/pkg/shared.py", "tests/large.py"):
        _write_lines(repo / path, 701)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\nsrc/pkg/shared.py\\n")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_TESTS", "tests/large.py\\n")
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )
    authored_summary = result["proposed_launches"][0]["clan_summary"]
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    assert len(result["proposed_launches"]) == 1
    assert result["proposed_launches"][0].get("wait_on") is None
    prepared = prepare_chop_proposals("toobig_split", result, lumberjack_wait_runners=3)
    assert {proposal.clan_summary for proposal in prepared} == {authored_summary}
    assert all(proposal.model == PROPOSAL_MODEL for proposal in prepared)
    assert all(proposal.wait_runners == 3 for proposal in prepared)

    _freeze_agent_name_allocation(monkeypatch)

    with override_flags(typed_launch_units=True):
        plans = plan_chop_proposals(prepared)
        assert [plan.clan for plan in plans] == ["toobig-0"]
        assert [plan.agent_name for plan in plans] == ["toobig-0.large.0"]
        assert [plan.declares_clan for plan in plans] == [True]
        assert [plan.clan_summary for plan in plans] == [authored_summary]
        assert sum(plan.prompt.count("%clan(") for plan in plans) == 1
        assert sum(plan.prompt.count("summary=[[") for plan in plans) == 1
        assert f"%clan(toobig-0, tribe=chop, summary=[[{authored_summary}]])" in plans[0].prompt
        _assert_planned_prompts_use_medium_model([plan.prompt for plan in plans])
        _assert_planned_prompts_use_lumberjack_wait_runners([plan.prompt for plan in plans])

        parsed = extract_prompt_directives(plans[0].prompt)[1]
        assert parsed.clan_declared
        assert parsed.clan == "toobig-0"
        assert parsed.clan_tribe == "chop"
        assert parsed.clan_summary == authored_summary


def test_custom_tree_limits_and_legacy_env_target_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    (repo / "lib").mkdir()
    _write_lines(repo / "lib/large.py", 71)
    scanner = _fake_toobig(tmp_path)
    calls = tmp_path / "calls"
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(calls))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_LIB", "lib/large.py\\n")
    monkeypatch.setenv("SASE_TOOBIG_SPLIT_REPO_ROOT", str(repo))
    monkeypatch.setenv("SASE_TOOBIG_SPLIT_LAUNCH_REF", "#git:demo")
    monkeypatch.setenv("SASE_TOOBIG_SPLIT_TREES", "lib")
    monkeypatch.setenv("SASE_TOOBIG_SPLIT_LIMITS", "90 80 70")
    monkeypatch.setenv("SASE_TOOBIG_SPLIT_TOOBIG", str(scanner))

    result = run_chop_main(main, tmp_path, monkeypatch)

    proposal = result["proposed_launches"][0]
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    assert proposal["workspace"] == "git:demo"
    _parse_condition_prompt(proposal["prompt"], "lib/large.py", 70)
    assert not proposal.get("dedupe_key")
    assert calls.read_text(encoding="utf-8").strip() == "--files-only lib 90 80 70"


def test_project_resolution_supplies_repo_and_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    fake_bin = _fake_sase(tmp_path, repo)
    _write_lines(repo / "src/pkg/large.py", 701)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\n")

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target={"name": "demo"},
        variables={"toobig": str(scanner)},
    )

    assert result["status"] == "ok"
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    assert result["proposed_launches"][0]["workspace"] == "gh:demo"


@pytest.mark.parametrize("mode", ["fail", "invalid", "array", "missing"])
def test_project_resolution_failures_are_typed_check_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
    mode: str,
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    fake_bin = _fake_sase(tmp_path, repo)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BUGYI_TEST_PROJECT_MODE", mode)

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target={"name": "demo"},
        variables={"toobig": str(scanner)},
    )

    assert result["status"] == "check_error"
    assert result["proposed_launches"] == []


def test_toobig_is_discovered_on_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    path_scanner = tmp_path / "toobig"
    scanner.rename(path_scanner)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))

    result = run_chop_main(main, tmp_path, monkeypatch, target=_target(repo))

    assert result["status"] == "no_op"


def test_no_oversized_files_is_a_typed_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )

    assert result["status"] == "no_op"
    assert result["reason"] == "no_files_over_limits"
    assert result["proposed_launches"] == []
    assert result["report"]["title"] == "TOOBIG SPLIT"
    assert result["report"]["blocks"][0] == {
        "kind": "headline",
        "text": "Every scanned file is within limits",
        "tone": "ok",
    }
    validate_chop_result(result)


def test_hard_limit_exit_1_emits_actionable_violation_proposal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    oversized = repo / "src/pkg/large.py"
    oversized.write_text("x\n" * 1001, encoding="utf-8")
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\n")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_EXIT", "1")

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner), "trees": ["src"]},
    )

    assert result["status"] == "ok"
    assert result["counters"] == {"files": 1, "proposals": 1, "trees": 1}
    proposal = result["proposed_launches"][0]
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    _parse_condition_prompt(proposal["prompt"], "src/pkg/large.py", 700)
    assert not proposal.get("dedupe_key")
    _assert_keyed_basename_template(proposal["agent_name"], "src/pkg/large.py")
    assert proposal["clan"] == "toobig-@"
    summary_plain = Text.from_markup(proposal["clan_summary"]).plain
    assert "◆ TOOBIG SPLIT · 1 OF 1 FILE" in summary_plain
    assert "▲ 1,001  src/pkg/large.py" in summary_plain
    assert "worst-first" in summary_plain
    assert result["report"]["blocks"][0] == {
        "kind": "headline",
        "text": "1 of 1 files queued",
        "tone": "error",
    }
    report_rows = next(block for block in result["report"]["blocks"] if block["kind"] == "rows")[
        "rows"
    ]
    assert report_rows == [
        {
            "cells": ["1001", "src/pkg/large.py"],
            "tone": "error",
            "glyph": "▲",
        }
    ]
    validate_chop_result(result)


@pytest.mark.parametrize(
    ("output", "exit_code"),
    [
        ("", "1"),
        ("\\n", "1"),
        ("src/pkg/large.py\\n", "2"),
    ],
)
def test_empty_exit_1_and_other_scanner_failures_are_check_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
    output: str,
    exit_code: str,
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", output)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_EXIT", exit_code)

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner), "trees": ["src"]},
    )

    assert result["status"] == "check_error"
    assert result["reason"] == "check_failed"
    assert result["proposed_launches"] == []
    assert result["counters"] == {"proposals": 0}
    headline = result["report"]["blocks"][0]
    assert headline["tone"] == "error"
    assert f"exit_code={exit_code}" in headline["text"]
    assert "scanner failed" in headline["text"]
    validate_chop_result(result)


@pytest.mark.parametrize(
    ("variables", "output"),
    [
        ({"limits": [1, 2]}, ""),
        ({"limits": [1, 0, 3]}, ""),
        ({"limits": [1, "two", 3]}, ""),
        ({"trees": []}, ""),
        ({"trees": 42}, ""),
        ({"trees": "'unterminated"}, ""),
        ({"max_proposals": 0}, ""),
        ({"min_floor": 0}, ""),
        ({"cooldown_hours": -1}, ""),
        ({}, "../outside.py\\n"),
        ({}, "white space.py\\n"),
    ],
)
def test_invalid_config_or_scanner_paths_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
    variables: dict[str, Any],
    output: str,
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", output)
    configured = {"toobig": str(scanner), **variables}

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables=configured,
    )

    assert result["status"] == "check_error"
    assert result["reason"] == "check_failed"
    assert result["proposed_launches"] == []


def test_scanner_failure_is_visible_as_check_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_FAIL_TREE", "src")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_FAIL_DETAIL", "x" * 600)

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )
    assert result["status"] == "check_error"
    assert result["counters"] == {"proposals": 0}
    assert result["report"]["blocks"][0]["tone"] == "error"
    validate_chop_result(result)


def test_absolute_scanner_paths_are_normalized_and_missing_files_are_condition_gated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 701)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv(
        "BUGYI_TEST_TOOBIG_SRC",
        f"{repo / 'src/pkg/large.py'}\\n{repo / 'src/pkg/missing.py'}\\n",
    )

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )

    proposals = result["proposed_launches"]
    _assert_raw_proposals_use_medium_model(proposals)
    assert len(proposals) == 1
    _parse_condition_prompt(proposals[0]["prompt"], "src/pkg/large.py", 700)
    assert proposals[0].get("wait_on") is None
    assert _run_condition(repo, _condition_body("src/pkg/missing.py", 700)) == 1
    assert not proposals[0].get("dedupe_key")
    summary_plain = Text.from_markup(proposals[0]["clan_summary"]).plain
    assert "src/pkg/missing.py" in summary_plain
    assert "?" in summary_plain
    assert "◆ TOOBIG SPLIT · 1 OF 2 FILES" in summary_plain


@pytest.mark.parametrize(
    "target",
    [
        {"workspace": "gh:example/demo"},
        {"workspace": "gh:example/demo", "workspace_dir": "/does/not/exist"},
    ],
)
def test_missing_repository_targets_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
    target: dict[str, str],
) -> None:
    result = run_chop_main(main, tmp_path, monkeypatch, target=target)
    assert result["status"] == "check_error"


def test_missing_launch_workspace_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        variables={"repo_root": str(repo)},
    )
    assert result["status"] == "check_error"


def test_toobig_never_calls_sase_or_creates_lock_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_sase = fake_bin / "sase"
    fake_sase.write_text("#!/bin/sh\nexit 99\n", encoding="utf-8")
    fake_sase.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\n")
    _write_lines(repo / "src/pkg/large.py", 701)

    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner)},
    )

    assert result["status"] == "ok"
    _assert_raw_proposals_use_medium_model(result["proposed_launches"])
    assert list((tmp_path / "state").glob("*.lock")) == []


@pytest.mark.parametrize(
    ("line_count", "exit_code"),
    [
        (699, 1),
        (700, 1),
        (701, 0),
    ],
)
def test_condition_body_gates_at_configured_floor(
    tmp_path: Path,
    line_count: int,
    exit_code: int,
) -> None:
    repo = tmp_path / "repo"
    path = "src/pkg/large.py"
    _write_lines(repo / path, line_count)

    assert _run_condition(repo, _condition_body(path, 700)) == exit_code


def test_condition_body_skips_deleted_target(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = "src/pkg/large.py"
    source = repo / path
    _write_lines(source, 700)
    body = _condition_body(path, 700)
    source.unlink()

    assert _run_condition(repo, body) == 1


def test_condition_body_surfaces_read_failures(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root can read chmod-000 files")
    repo = tmp_path / "repo"
    path = "src/pkg/unreadable.py"
    source = repo / path
    _write_lines(source, 700)
    source.chmod(0)
    try:
        assert _run_condition(repo, _condition_body(path, 700)) not in {0, 1}
    finally:
        source.chmod(0o600)


def test_condition_body_quotes_metacharacter_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    path = "src/pkg/$(touch${IFS}INJECTED).py"
    _write_lines(repo / path, 701)

    body = _condition_body(path, 700)

    assert f"path={shlex.quote(path)}" in body
    assert _run_condition(repo, body) == 0
    assert not (repo / "INJECTED").exists()


def test_agent_name_key_is_stable_and_collision_safe_for_shared_basenames() -> None:
    first = "src/pkg/large.py"
    second = "tests/large.py"
    first_name = _agent_name(first)
    second_name = _agent_name(second)

    _assert_keyed_basename_template(first_name, first)
    _assert_keyed_basename_template(second_name, second)
    assert first_name == _agent_name(first)
    assert first_name != second_name
    assert _keyed_markers(first_name) != _keyed_markers(second_name)


def test_sase_bridge_skips_stale_queued_files_without_agent_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    _require_typed_chop_launch()
    paths = ["src/pkg/large.py", "src/pkg/shared.py"]
    repo = _stale_repo_behind_upstream(tmp_path, paths)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "".join(f"{path}\n" for path in paths))
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner), "trees": ["src"]},
    )
    monkeypatch.setenv("SASE_HOME", str(tmp_path / ".sase"))
    monkeypatch.setenv("SASE_WORKSPACE_ROOT", str(tmp_path / "workspace_pool"))
    monkeypatch.setenv("SASE_PYTEST_SANDBOX_DIR", str(tmp_path))
    project_file = _write_project_file(tmp_path / "demo.sase", primary=repo)
    monkeypatch.setattr(
        "sase.agent.launch_cwd_common.resolve_known_project_vcs_launch_ref",
        lambda _prompt: _known_project_resolver(repo, project_file),
    )

    def _unexpected_launch(*_args: object, **_kwargs: object) -> list[object]:
        raise AssertionError("stale toobig_split proposal allocated an agent")

    with override_flags(typed_launch_units=True):
        prepared = prepare_chop_proposals(
            "toobig_split",
            result,
            lumberjack_wait_runners=3,
        )
        plans = plan_chop_proposals(prepared)
        _assert_planned_prompts_use_lumberjack_wait_runners([plan.prompt for plan in plans])
        launches = launch_chop_proposals(
            lumberjack_name="maintenance",
            chop_name="toobig_split",
            run_id="run-stale",
            proposals=prepared,
            launch_agent_from_cwd_fn=_unexpected_launch,
            launch_agents_from_cwd_fn=_unexpected_launch,
        )

    summary = launches.admission_result.summary
    assert list(launches) == []
    assert launches.typed_admission is not None
    assert launches.admission_result.admission_complete
    assert summary is not None
    assert summary.total == 1
    assert summary.launched == 0
    assert summary.skipped == 1
    assert summary.condition_errors == 0
    assert summary.launch_errors == 0

    # The leased checkout synchronized the newer upstream split even though
    # the chop's own primary checkout (`repo`) never pulled it.
    leased_large_files = sorted((tmp_path / "workspace_pool").rglob("large.py"))
    assert leased_large_files
    assert _line_count(leased_large_files[0]) == 699
    assert _line_count(repo / "src/pkg/large.py") == 701


def test_sase_bridge_launches_eligible_file_after_admission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    _require_typed_chop_launch()
    repo = _leaseable_repo(tmp_path)
    path = "src/pkg/large.py"
    _write_lines(repo / path, 701)
    _git_commit_all(repo, "large enough")
    _git_push_main(repo)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", f"{path}\n")
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner), "trees": ["src"]},
    )
    monkeypatch.setenv("SASE_HOME", str(tmp_path / ".sase"))
    monkeypatch.setenv("SASE_WORKSPACE_ROOT", str(tmp_path / "workspace_pool"))
    monkeypatch.setenv("SASE_PYTEST_SANDBOX_DIR", str(tmp_path))
    project_file = _write_project_file(tmp_path / "demo.sase", primary=repo)
    monkeypatch.setattr(
        "sase.agent.launch_cwd_common.resolve_known_project_vcs_launch_ref",
        lambda _prompt: _known_project_resolver(repo, project_file),
    )
    dispatched: list[str] = []
    authored_summary = result["proposed_launches"][0]["clan_summary"]
    _freeze_agent_name_allocation(monkeypatch)

    with override_flags(typed_launch_units=True):
        prepared = prepare_chop_proposals(
            "toobig_split",
            result,
            lumberjack_wait_runners=3,
        )
        plans = plan_chop_proposals(prepared)
        planned = extract_prompt_directives(plans[0].prompt)[1]
        assert plans[0].agent_name == "toobig-0.large.0"
        assert planned.clan == "toobig-0"
        assert planned.clan_declared is True
        assert planned.clan_tribe == "chop"
        assert planned.clan_summary == authored_summary
        assert planned.wait_runners == 3
        assert planned.wait_priority is None
        _assert_planned_prompts_use_lumberjack_wait_runners([plan.prompt for plan in plans])

        launches = launch_chop_proposals(
            lumberjack_name="maintenance",
            chop_name="toobig_split",
            run_id="run-eligible",
            proposals=prepared,
            launch_plans=plans,
            launch_agent_from_cwd_fn=lambda *_args, **_kwargs: None,
            launch_agents_from_cwd_fn=_capturing_launcher(dispatched, tmp_path, repo),
        )

        summary = launches.admission_result.summary
        assert len(launches) == 1
        assert launches.typed_admission is not None
        assert launches.admission_result.admission_complete
        assert summary is not None
        assert summary.launched == 1
        assert summary.skipped == 0
        assert summary.condition_errors == 0
        assert summary.launch_errors == 0
        assert len(dispatched) == 1
        assert "%if" not in dispatched[0]
        assert "line_count" not in dispatched[0]
        directives = extract_prompt_directives(dispatched[0])[1]
        assert directives.name == "toobig-0.large.0"
        assert directives.wait_runners == 3
        assert directives.wait_priority is None
        assert "split_file" not in (directives.name or "")
        assert launches[0]["clan"] == "toobig-0"
        assert launches[0]["member_id"] == "large.0"
        assert launches[0]["agent_name"] == directives.name


def test_sase_bridge_skips_selected_file_without_promoting_unselected_backlog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    _require_typed_chop_launch()
    repo = _leaseable_repo(tmp_path)
    paths = ["src/pkg/large.py", "src/pkg/shared.py"]
    for path in paths:
        _write_lines(repo / path, 701)
    _git_commit_all(repo, "oversized")
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "".join(f"{path}\n" for path in paths))
    result = run_chop_main(
        main,
        tmp_path,
        monkeypatch,
        target=_target(repo),
        variables={"toobig": str(scanner), "trees": ["src"]},
    )
    assert len(result["proposed_launches"]) == 1
    assert result["proposed_launches"][0].get("wait_on") is None
    _parse_condition_prompt(result["proposed_launches"][0]["prompt"], "src/pkg/large.py", 700)
    _write_lines(repo / paths[0], 699)
    _git_commit_all(repo, "split large")
    _git_push_main(repo)
    monkeypatch.setenv("SASE_HOME", str(tmp_path / ".sase"))
    monkeypatch.setenv("SASE_WORKSPACE_ROOT", str(tmp_path / "workspace_pool"))
    monkeypatch.setenv("SASE_PYTEST_SANDBOX_DIR", str(tmp_path))
    project_file = _write_project_file(tmp_path / "demo.sase", primary=repo)
    monkeypatch.setattr(
        "sase.agent.launch_cwd_common.resolve_known_project_vcs_launch_ref",
        lambda _prompt: _known_project_resolver(repo, project_file),
    )
    dispatched: list[str] = []
    _freeze_agent_name_allocation(monkeypatch)

    with override_flags(typed_launch_units=True):
        prepared = prepare_chop_proposals(
            "toobig_split",
            result,
            lumberjack_wait_runners=3,
        )
        plans = plan_chop_proposals(prepared)
        assert [plan.agent_name for plan in plans] == ["toobig-0.large.0"]
        assert [plan.declares_clan for plan in plans] == [True]
        _assert_planned_prompts_use_lumberjack_wait_runners([plan.prompt for plan in plans])

        launches = launch_chop_proposals(
            lumberjack_name="maintenance",
            chop_name="toobig_split",
            run_id="run-promote",
            proposals=prepared,
            launch_plans=plans,
            launch_agent_from_cwd_fn=lambda *_args, **_kwargs: None,
            launch_agents_from_cwd_fn=_capturing_launcher(dispatched, tmp_path, repo),
        )

        summary = launches.admission_result.summary
        assert list(launches) == []
        assert launches.typed_admission is not None
        assert launches.admission_result.admission_complete
        assert summary is not None
        assert summary.total == 1
        assert summary.launched == 0
        assert summary.skipped == 1
        assert summary.condition_errors == 0
        assert summary.launch_errors == 0
        assert dispatched == []


def _split_file_paths(result: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for proposal in result["proposed_launches"]:
        prompt = proposal["prompt"]
        marker = "#split_file:"
        assert marker in prompt
        paths.append(prompt.rsplit(marker, 1)[1].splitlines()[0])
    return paths


def test_clan_summary_marks_cooled_files() -> None:
    summary = _render_clan_summary(
        [
            FileEntry("src/stuck.py", 2_000, tree="src", cooled=True),
            FileEntry("src/hot.py", 1_200, tree="src"),
        ],
        1,
        (1000, 850, 700),
        selected=1,
    )
    plain = Text.from_markup(summary).plain
    assert "src/stuck.py cooled" in plain
    assert "src/hot.py" in plain
    assert "src/hot.py cooled" not in plain


def test_priority_key_orders_worst_first_across_bands_and_trees() -> None:
    limits = (1000, 850, 700)
    trees = ("src", "tests")
    entries = [
        FileEntry("tests/small.py", 750, tree="tests"),
        FileEntry("src/missing.py", None, tree="src"),
        FileEntry("src/mid.py", 900, tree="src"),
        FileEntry("src/tiny.py", 800, tree="src"),
        FileEntry("tests/huge.py", 2_000, tree="tests"),
    ]
    ordered = sorted(entries, key=lambda entry: _priority_key(entry, limits, trees))
    assert [entry.path for entry in ordered] == [
        "tests/huge.py",
        "src/mid.py",
        "src/tiny.py",
        "tests/small.py",
        "src/missing.py",
    ]


def test_select_entries_drops_floor_skips_cooled_then_falls_back() -> None:
    limits = (1000, 850, 700)
    trees = ("src", "tests")
    floor_file = FileEntry("src/floor.py", 700, tree="src")
    hot = FileEntry("src/hot.py", 900, tree="src")
    worse_cooled = FileEntry("src/stuck.py", 2_000, tree="src", cooled=True)
    unknown = FileEntry("src/missing.py", None, tree="src")

    selected = _select_entries(
        [floor_file, hot, worse_cooled],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
    )
    assert [entry.path for entry in selected] == ["src/hot.py"]

    fallback = _select_entries(
        [worse_cooled],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
    )
    assert [entry.path for entry in fallback] == ["src/stuck.py"]

    missing = _select_entries(
        [floor_file, unknown],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
    )
    assert [entry.path for entry in missing] == ["src/missing.py"]


def test_scan_emits_the_worst_file_across_bands_and_trees(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "tests/huge.py", 2_000)
    _write_lines(repo / "src/pkg/large.py", 900)
    _write_lines(repo / "src/pkg/shared.py", 800)
    _write_lines(repo / "tests/large.py", 750)
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {
            "src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n",
            "tests": "tests/huge.py\\ntests/large.py\\n",
        },
    )
    proposals = result["proposed_launches"]
    assert result["status"] == "ok"
    assert result["counters"] == {"files": 4, "proposals": 1, "trees": 2}
    assert len(proposals) == 1
    assert proposals[0].get("wait_on") is None
    _parse_condition_prompt(proposals[0]["prompt"], "tests/huge.py", 700)
    assert _split_file_paths(result) == ["tests/huge.py"]


def test_scan_does_not_propose_a_file_at_the_floor_even_if_listed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 700)
    _write_lines(repo / "src/pkg/shared.py", 701)
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"},
        variables={"trees": ["src"]},
    )
    assert result["counters"] == {"files": 2, "proposals": 1, "trees": 1}
    assert _split_file_paths(result) == ["src/pkg/shared.py"]
    assert result["proposed_launches"][0].get("wait_on") is None


def test_min_floor_override_skips_the_fyi_band(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 701)
    _write_lines(repo / "src/pkg/shared.py", 851)
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"},
        variables={"trees": ["src"], "min_floor": 850},
    )
    assert _split_file_paths(result) == ["src/pkg/shared.py"]
    _parse_condition_prompt(result["proposed_launches"][0]["prompt"], "src/pkg/shared.py", 850)


def test_max_proposals_above_one_is_rejected_when_bare_wait_names_a_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        "bugyi_chops.toobig_split._bare_wait_injects_runner_named_wait",
        lambda: True,
    )
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 701)
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\n"},
        variables={"trees": ["src"], "max_proposals": 2},
    )
    assert result["status"] == "check_error"
    assert result["proposed_launches"] == []
    assert MAX_PROPOSALS_ERROR in result["report"]["blocks"][0]["text"]


def test_max_proposals_above_one_prefixes_bare_wait_when_admission_order_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        "bugyi_chops.toobig_split._bare_wait_injects_runner_named_wait",
        lambda: False,
    )
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"},
        variables={"trees": ["src"], "max_proposals": 2},
    )
    proposals = result["proposed_launches"]
    assert result["status"] == "ok"
    assert len(proposals) == 2
    assert all(proposal.get("wait_on") is None for proposal in proposals)
    assert _split_file_paths(result) == ["src/pkg/large.py", "src/pkg/shared.py"]
    assert not proposals[0]["prompt"].startswith("%wait\n")
    assert proposals[1]["prompt"].startswith("%wait\n")
    _parse_condition_prompt(proposals[0]["prompt"], "src/pkg/large.py", 700)
    assert "%if::" in proposals[1]["prompt"]
    assert "#split_file:src/pkg/shared.py" in proposals[1]["prompt"]


def test_cooldown_skips_a_repeated_hash_then_selects_the_next_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    listed = {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"}
    variables = {"trees": ["src"], "max_attempts_per_window": 2}
    first = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    second = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    third = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(first) == ["src/pkg/large.py"]
    assert _split_file_paths(second) == ["src/pkg/large.py"]
    assert _split_file_paths(third) == ["src/pkg/shared.py"]
    assert all(
        result["proposed_launches"][0].get("wait_on") is None for result in (first, second, third)
    )
    summary = Text.from_markup(third["proposed_launches"][0]["clan_summary"]).plain
    assert "src/pkg/large.py cooled" in summary
    digest = _file_digest(repo / "src/pkg/large.py")
    assert digest is not None
    ledger = json.loads(_ledger_path("demo").read_text(encoding="utf-8"))
    assert ledger["version"] == 1
    assert len(ledger["files"]["src/pkg/large.py"][digest]) == 2


def test_all_cooled_candidates_fall_back_to_plain_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    listed = {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"}
    variables = {"trees": ["src"], "max_attempts_per_window": 1}
    first = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    second = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    third = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(first) == ["src/pkg/large.py"]
    assert _split_file_paths(second) == ["src/pkg/shared.py"]
    assert _split_file_paths(third) == ["src/pkg/large.py"]
    summary = Text.from_markup(third["proposed_launches"][0]["clan_summary"]).plain
    assert "src/pkg/large.py cooled" in summary
    assert "src/pkg/shared.py cooled" in summary


def test_zero_cooldown_hours_disables_the_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    listed = {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"}
    variables = {"trees": ["src"], "cooldown_hours": 0, "max_attempts_per_window": 1}
    first = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    second = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(first) == ["src/pkg/large.py"]
    assert _split_file_paths(second) == ["src/pkg/large.py"]
    assert not _ledger_path("demo").exists()


def test_corrupt_cooldown_ledger_degrades_without_failing_the_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 701)
    ledger_path = _ledger_path("demo")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text("{not-json", encoding="utf-8")
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\n"},
        variables={"trees": ["src"]},
    )
    assert result["status"] == "ok"
    assert _split_file_paths(result) == ["src/pkg/large.py"]
    written = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert written["version"] == 1
    digest = _file_digest(repo / "src/pkg/large.py")
    assert digest is not None
    assert digest in written["files"]["src/pkg/large.py"]


def test_cooldown_resets_when_file_bytes_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    listed = {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"}
    variables = {"trees": ["src"], "max_attempts_per_window": 1}
    first = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(first) == ["src/pkg/large.py"]
    first_digest = _file_digest(repo / "src/pkg/large.py")
    _write_lines(repo / "src/pkg/large.py", 1_300)
    second = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(second) == ["src/pkg/large.py"]
    second_digest = _file_digest(repo / "src/pkg/large.py")
    assert first_digest != second_digest
    assert hashlib.sha256((repo / "src/pkg/large.py").read_bytes()).hexdigest() == second_digest


def test_cooldown_prunes_timestamps_outside_the_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    path = "src/pkg/large.py"
    _write_lines(repo / path, 1_200)
    digest = _file_digest(repo / path)
    assert digest is not None
    now = datetime.now(UTC)
    ledger_path = _ledger_path("demo")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    path: {
                        digest: [
                            (now - timedelta(hours=25)).isoformat(),
                            (now - timedelta(hours=25)).isoformat(),
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\n"},
        variables={"trees": ["src"], "max_attempts_per_window": 2},
    )
    assert _split_file_paths(result) == [path]
    written = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert len(written["files"][path][digest]) == 1


def test_dry_runs_never_record_proposals(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    listed = {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"}
    variables = {"trees": ["src"], "max_attempts_per_window": 2}
    monkeypatch.setenv("SASE_JOB_DRY_RUN", "1")
    first = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    second = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(first) == ["src/pkg/large.py"]
    assert _split_file_paths(second) == ["src/pkg/large.py"]
    assert not _ledger_path("demo").exists()
    monkeypatch.delenv("SASE_JOB_DRY_RUN")
    third = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, listed, variables=variables)
    assert _split_file_paths(third) == ["src/pkg/large.py"]


def test_dry_run_still_marks_cooled_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    repo = _prepare_repo(tmp_path)
    path = "src/pkg/large.py"
    _write_lines(repo / path, 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    digest = _file_digest(repo / path)
    assert digest is not None
    now = datetime.now(UTC)
    ledger_path = _ledger_path("demo")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    before = json.dumps(
        {
            "version": 1,
            "files": {path: {digest: [now.isoformat(), now.isoformat()]}},
        }
    )
    ledger_path.write_text(before, encoding="utf-8")
    monkeypatch.setenv("SASE_CHOP_DRY_RUN", "1")
    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n"},
        variables={"trees": ["src"], "max_attempts_per_window": 2},
    )
    assert _split_file_paths(result) == ["src/pkg/shared.py"]
    assert ledger_path.read_text(encoding="utf-8") == before


class _FindingsCapableResult:
    """Minimal ChopResultBuilder double supporting findings and proposal items."""

    def __init__(self, **kwargs: Any) -> None:
        self.status = kwargs.get("status", "ok")
        self.summary = kwargs.get("summary")
        self.reason = kwargs.get("reason")
        self.counters = dict(kwargs.get("counters") or {})
        self.report = kwargs.get("report")
        self.findings: list[dict[str, str]] | None = None
        self.proposed_launches: list[dict[str, Any]] = []

    def add_finding(
        self, item: str, evidence: str, *, title: str | None = None
    ) -> _FindingsCapableResult:
        finding = {"item": item, "evidence": evidence}
        if title is not None:
            finding["title"] = title
        self.findings = [*(self.findings or []), finding]
        return self

    def propose(
        self,
        prompt: str,
        workspace: str,
        *,
        proposal_id: str | None = None,
        agent_name: str | None = None,
        clan: str | None = None,
        clan_summary: str | None = None,
        model: str | None = None,
        wait_on: int | str | None = None,
        item: str | None = None,
    ) -> _FindingsCapableResult:
        proposal: dict[str, Any] = {
            "prompt": prompt,
            "workspace": workspace,
            "id": proposal_id,
            "agent_name": agent_name,
            "clan": clan,
            "clan_summary": clan_summary,
            "model": model,
            "wait_on": wait_on,
        }
        if item is not None:
            proposal["item"] = item
        self.proposed_launches.append(proposal)
        return self


class _LegacyResult:
    """Minimal ChopResultBuilder double without findings or proposal items."""

    def __init__(self, **kwargs: Any) -> None:
        self.status = kwargs.get("status", "ok")
        self.summary = kwargs.get("summary")
        self.reason = kwargs.get("reason")
        self.counters = dict(kwargs.get("counters") or {})
        self.report = kwargs.get("report")
        self.proposed_launches: list[dict[str, Any]] = []

    def propose(
        self,
        prompt: str,
        workspace: str,
        *,
        proposal_id: str | None = None,
        agent_name: str | None = None,
        clan: str | None = None,
        clan_summary: str | None = None,
        model: str | None = None,
        wait_on: int | str | None = None,
    ) -> _LegacyResult:
        self.proposed_launches.append(
            {
                "prompt": prompt,
                "workspace": workspace,
                "id": proposal_id,
                "agent_name": agent_name,
                "clan": clan,
                "clan_summary": clan_summary,
                "model": model,
                "wait_on": wait_on,
            }
        )
        return self


def _direct_invocation(
    repo: Path,
    scanner: Path,
    *,
    variables: dict[str, Any] | None = None,
    set_aside: object = None,
    include_set_aside: bool = True,
) -> Any:
    ctx_kwargs: dict[str, Any] = {
        "target": _target(repo),
        "vars": {"toobig": str(scanner), **(variables or {})},
        "dry_run": False,
    }
    if include_set_aside:
        ctx_kwargs["set_aside"] = set_aside
    return SimpleNamespace(context=SimpleNamespace(**ctx_kwargs), logger=ChopLogger())


def test_finding_evidence_formats_line_counts_and_unknown() -> None:
    assert _finding_evidence(FileEntry("a.py", 900)) == "900 lines"
    assert _finding_evidence(FileEntry("b.py", 1)) == "1 line"
    assert _finding_evidence(FileEntry("c.py", None)) == "unknown line count"


def test_select_entries_skips_set_aside_and_falls_back_to_cooled_next() -> None:
    limits = (1000, 850, 700)
    trees = ("src", "tests")
    worst = FileEntry("src/worst.py", 1_500, tree="src")
    cooled_next = FileEntry("src/cooled.py", 1_100, tree="src", cooled=True)
    active_third = FileEntry("src/active.py", 800, tree="src")

    selected = _select_entries(
        [worst, cooled_next, active_third],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
        set_aside={"src/worst.py"},
    )
    assert [entry.path for entry in selected] == ["src/active.py"]

    cooled_fallback = _select_entries(
        [worst, cooled_next],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
        set_aside={"src/worst.py"},
    )
    assert [entry.path for entry in cooled_fallback] == ["src/cooled.py"]

    none_left = _select_entries(
        [worst],
        limits=limits,
        trees=trees,
        floor=700,
        max_proposals=1,
        set_aside={"src/worst.py"},
    )
    assert none_left == []


def test_findings_include_cooled_and_set_aside_files_and_name_proposal_item(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 950)
    _write_lines(repo / "src/pkg/floor.py", 700)
    _write_lines(repo / "tests/large.py", 800)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv(
        "BUGYI_TEST_TOOBIG_SRC",
        "src/pkg/large.py\\nsrc/pkg/shared.py\\nsrc/pkg/floor.py\\nsrc/pkg/missing.py\\n",
    )
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_TESTS", "tests/large.py\\n")
    monkeypatch.setattr("bugyi_chops._common.ChopResultBuilder", _FindingsCapableResult)

    # Cool src/pkg/shared.py so cooldown skips it while findings still report it.
    shared_digest = _file_digest(repo / "src/pkg/shared.py")
    assert shared_digest is not None
    now = datetime.now(UTC)
    ledger_path = _ledger_path("demo")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    ledger_path.write_text(
        json.dumps(
            {
                "version": 1,
                "files": {"src/pkg/shared.py": {shared_digest: [now.isoformat(), now.isoformat()]}},
            }
        ),
        encoding="utf-8",
    )

    result = build_result(
        _direct_invocation(
            repo,
            scanner,
            set_aside=["src/pkg/large.py"],
        )
    )

    assert result.status == "ok"
    assert result.findings == [
        {"item": "src/pkg/large.py", "evidence": "1200 lines"},
        {"item": "src/pkg/shared.py", "evidence": "950 lines"},
        {"item": "tests/large.py", "evidence": "800 lines"},
        {"item": "src/pkg/missing.py", "evidence": "unknown line count"},
    ]
    assert len(result.proposed_launches) == 1
    assert result.proposed_launches[0]["item"] == "tests/large.py"
    assert "#split_file:tests/large.py" in result.proposed_launches[0]["prompt"]
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    assert "src/pkg/large.py" not in ledger["files"]


def test_all_findings_set_aside_reports_findings_without_proposing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_050)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\n")
    monkeypatch.setattr("bugyi_chops._common.ChopResultBuilder", _FindingsCapableResult)

    result = build_result(
        _direct_invocation(
            repo,
            scanner,
            variables={"trees": ["src"]},
            set_aside=["src/pkg/large.py"],
        )
    )

    assert result.status == "no_op"
    assert result.reason == "all_findings_set_aside"
    assert result.findings == [{"item": "src/pkg/large.py", "evidence": "1050 lines"}]
    assert result.proposed_launches == []


def test_noop_scan_sets_empty_findings_list_when_sdk_supports_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _prepare_repo(tmp_path)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setattr("bugyi_chops._common.ChopResultBuilder", _FindingsCapableResult)

    result = build_result(_direct_invocation(repo, scanner, variables={"trees": ["src"]}))

    assert result.status == "no_op"
    assert result.reason == "no_files_over_limits"
    assert result.findings == []


def test_works_with_legacy_sase_sdk_that_has_no_findings_or_set_aside(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_100)
    scanner = _fake_toobig(tmp_path)
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_CALLS", str(tmp_path / "calls"))
    monkeypatch.setattr("bugyi_chops._common.ChopResultBuilder", _LegacyResult)

    noop_result = build_result(
        _direct_invocation(repo, scanner, variables={"trees": ["src"]}, include_set_aside=False)
    )
    assert noop_result.status == "no_op"
    assert not hasattr(noop_result, "findings")

    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "src/pkg/large.py\\n")
    active_result = build_result(
        _direct_invocation(repo, scanner, variables={"trees": ["src"]}, include_set_aside=False)
    )
    assert active_result.status == "ok"
    assert not hasattr(active_result, "findings")
    assert len(active_result.proposed_launches) == 1
    assert "item" not in active_result.proposed_launches[0]
    assert "#split_file:src/pkg/large.py" in active_result.proposed_launches[0]["prompt"]


def test_end_to_end_findings_and_set_aside_with_current_sase_sdk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    if not hasattr(ChopResultBuilder, "add_finding") or "set_aside" not in {
        item.name for item in dataclasses.fields(ChopScriptContext)
    }:
        pytest.skip("installed sase SDK does not support findings or set_aside")
    repo = _prepare_repo(tmp_path)
    _write_lines(repo / "src/pkg/large.py", 1_200)
    _write_lines(repo / "src/pkg/shared.py", 900)
    _write_lines(repo / "tests/large.py", 750)
    listed = {
        "src": "src/pkg/large.py\\nsrc/pkg/shared.py\\n",
        "tests": "tests/large.py\\n",
    }
    variables = {"max_attempts_per_window": 1}

    # First run cools src/pkg/shared.py (when src/pkg/large.py is set aside).
    first = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        listed,
        variables=variables,
        set_aside=["src/pkg/large.py"],
    )
    validate_chop_result(first)
    assert first["findings"] == [
        {"item": "src/pkg/large.py", "evidence": "1200 lines"},
        {"item": "src/pkg/shared.py", "evidence": "900 lines"},
        {"item": "tests/large.py", "evidence": "750 lines"},
    ]
    assert first["proposed_launches"][0]["item"] == "src/pkg/shared.py"

    # Second run skips cooled src/pkg/shared.py and set-aside src/pkg/large.py,
    # still lists all three files in findings, and proposes tests/large.py.
    second = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        listed,
        variables=variables,
        set_aside=["src/pkg/large.py"],
    )
    validate_chop_result(second)
    assert second["findings"] == [
        {"item": "src/pkg/large.py", "evidence": "1200 lines"},
        {"item": "src/pkg/shared.py", "evidence": "900 lines"},
        {"item": "tests/large.py", "evidence": "750 lines"},
    ]
    assert second["proposed_launches"][0]["item"] == "tests/large.py"

    # Clean scan writes an empty findings list.
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_SRC", "")
    monkeypatch.setenv("BUGYI_TEST_TOOBIG_TESTS", "")
    clean = _scan_listed(tmp_path, monkeypatch, run_chop_main, repo, {})
    validate_chop_result(clean)
    assert clean["status"] == "no_op"
    assert clean["findings"] == []


def test_proposal_prompt_applies_coder_weight_helper_when_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sase.chops,
        "with_coder_weight",
        lambda prompt: f"%queue(weight=4)\n{prompt}",
        raising=False,
    )
    path = "src/pkg/large.py"
    base = _admission_prompt(path, 700)

    unprefixed = _proposal_prompt(path, 700, wait_prefix=False)
    assert unprefixed == f"%queue(weight=4)\n{base}"
    assert unprefixed.startswith("%queue(weight=4)\n%if::\n")
    assert unprefixed.count("%if::") == 1
    assert unprefixed.endswith(f"%auto #split_file:{path}")

    prefixed = _proposal_prompt(path, 700, wait_prefix=True)
    assert prefixed == f"%wait\n%queue(weight=4)\n{base}"
    assert prefixed.startswith("%wait\n%queue(weight=4)\n%if::\n")
    assert prefixed.count("%if::") == 1
    assert prefixed.endswith(f"%auto #split_file:{path}")


def test_proposal_prompt_is_unchanged_without_coder_weight_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delattr(sase.chops, "with_coder_weight", raising=False)
    path = "src/pkg/large.py"
    base = _admission_prompt(path, 700)

    unprefixed = _proposal_prompt(path, 700, wait_prefix=False)
    assert unprefixed == base
    assert "%queue(" not in unprefixed
    assert unprefixed.count("%if::") == 1
    assert unprefixed.endswith(f"%auto #split_file:{path}")

    prefixed = _proposal_prompt(path, 700, wait_prefix=True)
    assert prefixed == f"%wait\n{base}"
    assert "%queue(" not in prefixed
    assert prefixed.count("%if::") == 1
    assert prefixed.endswith(f"%auto #split_file:{path}")


def test_weighted_proposal_keeps_if_fence_and_wait_runners_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_chop_main: Callable[..., dict[str, Any]],
) -> None:
    monkeypatch.setattr(
        sase.chops,
        "with_coder_weight",
        lambda prompt: f"%queue(weight=4)\n{prompt}",
        raising=False,
    )
    repo = _prepare_repo(tmp_path)
    path = "src/pkg/large.py"
    _write_lines(repo / path, 701)

    result = _scan_listed(
        tmp_path,
        monkeypatch,
        run_chop_main,
        repo,
        {"src": f"{path}\\n"},
    )
    raw_prompt = result["proposed_launches"][0]["prompt"]
    assert raw_prompt.startswith("%queue(weight=4)\n%if::\n")
    assert raw_prompt.count("%if::") == 1
    assert raw_prompt.endswith(f"%auto #split_file:{path}")

    prepared = prepare_chop_proposals("toobig_split", result, lumberjack_wait_runners=20)
    _freeze_agent_name_allocation(monkeypatch)
    with override_flags(typed_launch_units=True):
        plans = plan_chop_proposals(prepared)
        planned_prompt = plans[0].prompt
        assert planned_prompt.count("%if::") == 1
        assert planned_prompt.strip().endswith(f"%auto #split_file:{path}")
        assert "%queue(weight=4)" in planned_prompt
        assert "%queue(capacity=20)" in planned_prompt or "%queue(runners=20)" in planned_prompt
        _, directives = extract_prompt_directives(planned_prompt)
        assert directives.if_code is not None
        assert directives.wait_runners == 20
        if hasattr(directives, "queue_weight"):
            assert directives.queue_weight == 4.0
