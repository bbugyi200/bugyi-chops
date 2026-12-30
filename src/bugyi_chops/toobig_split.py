"""Scan oversized Python files and emit one worst-first split proposal per scan."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import sase.chops
from rich.text import Text
from sase.chops import ChopInvocation, ChopReport, ChopResultBuilder, Tone

from bugyi_chops._common import (
    context_target,
    context_vars,
    first_nonblank,
    normalize_workspace,
    result_with_summary,
    run_chop,
    safe_fragment,
    target_label,
)
from bugyi_chops._report import (
    add_facts_footer,
    elide_path,
    severity_tone,
    start_report,
)

CHOP_NAME = "toobig_split"
CLAN_TEMPLATE = "toobig-@"
PROPOSAL_MODEL = "@medium"
DEFAULT_TREES = ("src", "tests")
DEFAULT_LIMITS = (1000, 850, 700)
DEFAULT_MAX_PROPOSALS = 1
DEFAULT_MAX_ATTEMPTS_PER_WINDOW = 2
DEFAULT_COOLDOWN_HOURS = 24.0
DETAIL_LIMIT_CHARS = 500
ENV_PREFIX = "SASE_TOOBIG_SPLIT_"
LEDGER_VERSION = 1
MAX_PROPOSALS_ERROR = (
    "max_proposals must be 1: a bare %wait in a chop proposal still resolves to a "
    "runner-level named wait, so serializing multiple files would park a successor "
    "on a failed predecessor"
)
CLAN_SUMMARY_WIDTH = 76
CLAN_SUMMARY_MAX_ROWS = 10
CLAN_SUMMARY_HEADER_STYLE = "bold #D75FFF"
CLAN_SUMMARY_SECTION_STYLE = "bold #87D7FF"
CLAN_SUMMARY_MISSION_STYLE = "dim #D7D7FF"
CLAN_SUMMARY_FACTS_STYLE = "dim #A8A8A8"
CLAN_SUMMARY_VIOLATION_STYLE = "bold #FF5F87"
CLAN_SUMMARY_WARNING_STYLE = "bold #FFAF5F"
CLAN_SUMMARY_FYI_STYLE = "#87D7FF"
CLAN_SUMMARY_NEUTRAL_STYLE = "dim #A8A8A8"
CLAN_SUMMARY_VIOLATION_GLYPH = "▲"
CLAN_SUMMARY_WARNING_GLYPH = "◆"
CLAN_SUMMARY_FYI_GLYPH = "•"
CLAN_SUMMARY_NEUTRAL_GLYPH = "·"
_SEVERITY_RANK = {
    "violation": 0,
    "warning": 1,
    "fyi": 2,
    "unknown": 3,
    "neutral": 3,
}


@dataclass(frozen=True)
class ScanTarget:
    repo_root: Path
    workspace: str


@dataclass(frozen=True)
class FileEntry:
    path: str
    line_count: int | None
    tree: str = ""
    digest: str | None = None
    cooled: bool = False


@dataclass(frozen=True)
class TargetRow:
    path: str
    line_count: int | None
    severity: str
    tone: Tone
    glyph: str
    cooled: bool = False


def _env(name: str) -> str | None:
    return first_nonblank(os.getenv(f"{ENV_PREFIX}{name}"))


_DRY_RUN_FALSY = {"0", "false", "no", "off"}


def _is_dry_run(invocation: ChopInvocation) -> bool:
    try:
        if getattr(invocation.context, "dry_run", False):
            return True
    except Exception:
        pass
    for env_name in ("SASE_JOB_DRY_RUN", "SASE_CHOP_DRY_RUN"):
        value = os.getenv(env_name)
        if value is None:
            continue
        if value.strip().lower() in _DRY_RUN_FALSY:
            continue
        return True
    return False


def _compact_detail(detail: str) -> str:
    compacted = " ".join(detail.strip().split())
    if len(compacted) <= DETAIL_LIMIT_CHARS:
        return compacted
    return compacted[: DETAIL_LIMIT_CHARS - 3].rstrip() + "..."


def _run_command(args: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise RuntimeError(f"failed to execute {args[0]}: {error}") from error


def _project_data(project: str) -> dict[str, Any]:
    result = _run_command(["sase", "project", "show", project, "--json"])
    if result.returncode != 0:
        detail = _compact_detail(result.stderr or result.stdout)
        raise RuntimeError(
            f"project resolution failed: project={project!r} "
            f"exit_code={result.returncode} detail={detail or '-'}"
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeError(
            f"project resolution returned invalid JSON for {project!r}: {error}"
        ) from error
    if not isinstance(data, dict):
        raise RuntimeError(f"project resolution returned non-object JSON for {project!r}")
    return data


def _required_project_string(data: dict[str, Any], key: str, project: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"project {project!r} is missing {key!r}")
    return value.strip()


def _resolve_target(invocation: ChopInvocation) -> ScanTarget:
    target = context_target(invocation)
    variables = context_vars(invocation)
    project = first_nonblank(
        variables.get("project"),
        _env("PROJECT"),
        target.get("project"),
        target.get("name"),
    )
    repo_root_value = first_nonblank(
        variables.get("repo_root"),
        variables.get("workspace_dir"),
        _env("REPO_ROOT"),
        target.get("workspace_dir"),
    )
    workspace_value = first_nonblank(
        variables.get("workspace"),
        variables.get("launch_ref"),
        _env("LAUNCH_REF"),
        target.get("workspace"),
    )

    project_data: dict[str, Any] | None = None
    if (repo_root_value is None or workspace_value is None) and project is not None:
        project_data = _project_data(project)
    if repo_root_value is None and project_data is not None:
        repo_root_value = _required_project_string(project_data, "workspace_dir", project or "-")
    if workspace_value is None and project_data is not None:
        vcs_kind = _required_project_string(project_data, "vcs_kind", project or "-")
        effective_name = _required_project_string(
            project_data, "effective_project_name", project or "-"
        )
        workspace_value = f"{vcs_kind}:{effective_name}"

    if repo_root_value is None:
        raise RuntimeError(
            "a repository root is required in target.workspace_dir, vars.repo_root, "
            f"or {ENV_PREFIX}REPO_ROOT"
        )
    try:
        repo_root = Path(repo_root_value).expanduser().resolve(strict=True)
    except OSError as error:
        raise RuntimeError(
            f"failed to resolve repository root {repo_root_value!r}: {error}"
        ) from error
    if not repo_root.is_dir():
        raise RuntimeError(f"repository root is not a directory: {repo_root}")
    if workspace_value is None:
        raise RuntimeError(
            "a launch workspace is required in target.workspace, vars.workspace, "
            f"or {ENV_PREFIX}LAUNCH_REF"
        )
    return ScanTarget(repo_root=repo_root, workspace=normalize_workspace(workspace_value))


def _ledger_project(invocation: ChopInvocation) -> str:
    target = context_target(invocation)
    variables = context_vars(invocation)
    return first_nonblank(
        variables.get("project"),
        _env("PROJECT"),
        target.get("project"),
        target.get("name"),
    ) or target_label(invocation)


def _words(value: object, *, name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if value is None:
        return default
    if isinstance(value, str):
        try:
            items = tuple(shlex.split(value))
        except ValueError as error:
            raise ValueError(f"{name} is invalid: {error}") from error
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = tuple(item.strip() for item in value)
    else:
        raise ValueError(f"{name} must be a string or list of strings")
    if not items or any(not item for item in items):
        raise ValueError(f"{name} must contain at least one non-blank value")
    return items


def _trees(invocation: ChopInvocation) -> tuple[str, ...]:
    variables = context_vars(invocation)
    value = variables.get("trees")
    if value is None:
        value = _env("TREES")
    return _words(value, name="trees", default=DEFAULT_TREES)


def _limits(invocation: ChopInvocation) -> tuple[int, int, int]:
    variables = context_vars(invocation)
    value: object = variables.get("limits")
    if value is None:
        value = _env("LIMITS")
    words = _words(
        value,
        name="limits",
        default=tuple(str(limit) for limit in DEFAULT_LIMITS),
    )
    if len(words) != 3:
        raise ValueError("limits must contain exactly three integers")
    try:
        limits = tuple(int(word) for word in words)
    except ValueError as error:
        raise ValueError("limits must contain only integers") from error
    if any(limit <= 0 for limit in limits):
        raise ValueError("limits values must be positive")
    return limits[0], limits[1], limits[2]


def _var_or_env(invocation: ChopInvocation, name: str, env_name: str) -> object:
    value = context_vars(invocation).get(name)
    if value is None:
        value = _env(env_name)
    return value


def _positive_int(value: object, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise ValueError(f"{name} must be a positive integer")
    if isinstance(value, str):
        stripped = value.strip()
        try:
            number = int(stripped)
        except ValueError as error:
            raise ValueError(f"{name} must be a positive integer") from error
    else:
        number = value
    if number <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return number


def _non_negative_number(value: object, *, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError(f"{name} must be a non-negative number")
    if isinstance(value, str):
        stripped = value.strip()
        try:
            number = float(stripped)
        except ValueError as error:
            raise ValueError(f"{name} must be a non-negative number") from error
    else:
        number = float(value)
    if number < 0:
        raise ValueError(f"{name} must be a non-negative number")
    return number


def _bare_wait_injects_runner_named_wait() -> bool:
    """Return whether current sase turns a bare %wait into a named runner wait."""

    try:
        from sase.macro.directives import extract_prompt_directives
    except ImportError:  # older sase without the macro rename
        from sase.xprompt.directives import extract_prompt_directives
    try:
        from sase.macro._exceptions import DirectiveError
    except ImportError:
        try:
            from sase.xprompt._exceptions import DirectiveError
        except ImportError:
            DirectiveError = Exception
    try:
        _cleaned, directives = extract_prompt_directives("%wait\nwork")
    except DirectiveError:
        return True
    except Exception:
        return True
    return bool(getattr(directives, "wait", None))


def _max_proposals(invocation: ChopInvocation) -> int:
    value = _positive_int(
        _var_or_env(invocation, "max_proposals", "MAX_PROPOSALS"),
        name="max_proposals",
        default=DEFAULT_MAX_PROPOSALS,
    )
    if value > 1 and _bare_wait_injects_runner_named_wait():
        raise ValueError(MAX_PROPOSALS_ERROR)
    return value


def _min_floor(invocation: ChopInvocation, limits: tuple[int, int, int]) -> int:
    return _positive_int(
        _var_or_env(invocation, "min_floor", "MIN_FLOOR"),
        name="min_floor",
        default=min(limits),
    )


def _max_attempts_per_window(invocation: ChopInvocation) -> int:
    return _positive_int(
        _var_or_env(invocation, "max_attempts_per_window", "MAX_ATTEMPTS_PER_WINDOW"),
        name="max_attempts_per_window",
        default=DEFAULT_MAX_ATTEMPTS_PER_WINDOW,
    )


def _cooldown_hours(invocation: ChopInvocation) -> float:
    return _non_negative_number(
        _var_or_env(invocation, "cooldown_hours", "COOLDOWN_HOURS"),
        name="cooldown_hours",
        default=DEFAULT_COOLDOWN_HOURS,
    )


def _find_toobig(invocation: ChopInvocation, repo_root: Path) -> Path:
    variables = context_vars(invocation)
    override_value = first_nonblank(variables.get("toobig"), _env("TOOBIG"))
    candidates: list[Path] = []
    if override_value is not None:
        candidates.append(Path(override_value).expanduser())
    candidates.extend(
        [
            repo_root / ".venv" / "bin" / "toobig",
            repo_root / ".venv" / "Scripts" / "toobig.exe",
        ]
    )
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate.resolve()

    executable = shutil.which("toobig")
    if executable:
        return Path(executable).resolve()
    if override_value is not None:
        raise RuntimeError(f"toobig executable is unavailable: {override_value}")
    raise RuntimeError(f"toobig executable is unavailable for repository {repo_root}")


def _normalize_scanned_path(raw_path: str, repo_root: Path) -> str:
    path = Path(raw_path)
    if path.is_absolute():
        try:
            path = path.resolve().relative_to(repo_root)
        except ValueError as error:
            raise RuntimeError(
                f"scanner returned a path outside the repository: {raw_path}"
            ) from error
    else:
        path = Path(os.path.normpath(raw_path))
        if path == Path("..") or ".." in path.parts:
            raise RuntimeError(f"scanner returned a path outside the repository: {raw_path}")
    normalized = path.as_posix()
    if not normalized or normalized == "." or any(char.isspace() for char in normalized):
        raise RuntimeError(f"scanner returned an unsupported path: {raw_path!r}")
    return normalized


def _files_only_payload(stdout: str) -> list[str]:
    return [line.strip() for line in stdout.splitlines() if line.strip()]


def _healthy_files_only_result(returncode: int, payload_lines: Sequence[str]) -> bool:
    """Return whether a files-only toobig run completed with a usable listing.

    Exit 0 is always a completed scan. Exit 1 is a completed scan only when
    stdout lists at least one path (hard-limit findings). Empty exit-1 and any
    other nonzero code are scanner failures.
    """

    return returncode == 0 or (returncode == 1 and bool(payload_lines))


def _scan_files(
    executable: Path,
    repo_root: Path,
    trees: tuple[str, ...],
    limits: tuple[int, int, int],
    invocation: ChopInvocation,
) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    seen: set[str] = set()
    for tree in trees:
        command = [str(executable), "--files-only", tree, *(str(limit) for limit in limits)]
        invocation.logger.debug(f"running in {repo_root}: {shlex.join(command)}")
        result = _run_command(command, cwd=repo_root)
        payload_lines = _files_only_payload(result.stdout)
        if not _healthy_files_only_result(result.returncode, payload_lines):
            detail = _compact_detail(result.stderr or result.stdout)
            raise RuntimeError(
                f"scanner failed: tree={tree!r} exit_code={result.returncode} "
                f"detail={detail or '-'}"
            )
        for raw_path in payload_lines:
            path = _normalize_scanned_path(raw_path, repo_root)
            if path not in seen:
                seen.add(path)
                files.append((tree, path))
    return files


def _path_digest(path: str) -> str:
    return hashlib.sha256(path.encode()).hexdigest()[:12]


def _file_digest(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _agent_name(path: str) -> str:
    slug = safe_fragment(Path(path).stem, fallback="file")
    return f"{slug}.{{@{_path_digest(path)}}}"


def _admission_prompt(path: str, floor: int) -> str:
    quoted_path = shlex.quote(path)
    return (
        "%if::\n"
        "```bash\n"
        f"path={quoted_path}\n"
        'if [ ! -f "$path" ]; then\n'
        "    exit 1\n"
        "fi\n"
        'line_count=$(wc -l < "$path") || exit 2\n'
        "line_count=${line_count//[[:space:]]/}\n"
        'case "$line_count" in\n'
        "    ''|*[!0-9]*) exit 2 ;;\n"
        "esac\n"
        f"if (( line_count > {floor} )); then\n"
        "    exit 0\n"
        "fi\n"
        "exit 1\n"
        "```\n"
        f"%auto #split_file:{path}"
    )


def _with_coder_weight(prompt: str) -> str:
    helper = getattr(sase.chops, "with_coder_weight", None)
    if callable(helper):
        return str(helper(prompt))
    return prompt


def _proposal_prompt(path: str, floor: int, *, wait_prefix: bool) -> str:
    prompt = _with_coder_weight(_admission_prompt(path, floor))
    if wait_prefix:
        return f"%wait\n{prompt}"
    return prompt


def _line_count(path: Path) -> int | None:
    try:
        return path.read_bytes().count(b"\n")
    except OSError:
        return None


def _classify(line_count: int | None, limits: tuple[int, int, int]) -> str:
    if line_count is None:
        return "unknown"
    if line_count > limits[0]:
        return "violation"
    if line_count > limits[1]:
        return "warning"
    if line_count > limits[2]:
        return "fyi"
    return "neutral"


def _tree_rank(tree: str, trees: Sequence[str]) -> int:
    try:
        return list(trees).index(tree)
    except ValueError:
        return len(trees)


def _priority_key(
    entry: FileEntry,
    limits: tuple[int, int, int],
    trees: Sequence[str],
) -> tuple[int, int, bool, int, str]:
    severity = _classify(entry.line_count, limits)
    line_key = 0 if entry.line_count is None else -entry.line_count
    return (
        _SEVERITY_RANK.get(severity, 3),
        _tree_rank(entry.tree, trees),
        entry.line_count is None,
        line_key,
        entry.path,
    )


def _above_floor(entry: FileEntry, floor: int) -> bool:
    return entry.line_count is None or entry.line_count > floor


def _elide_path(path: str, max_cells: int) -> str:
    """Compatibility wrapper for the package-wide path elision helper."""

    return elide_path(path, max_cells)


def _severity_display(severity: str) -> tuple[str, str]:
    if severity == "violation":
        return CLAN_SUMMARY_VIOLATION_GLYPH, CLAN_SUMMARY_VIOLATION_STYLE
    if severity == "warning":
        return CLAN_SUMMARY_WARNING_GLYPH, CLAN_SUMMARY_WARNING_STYLE
    if severity == "fyi":
        return CLAN_SUMMARY_FYI_GLYPH, CLAN_SUMMARY_FYI_STYLE
    return CLAN_SUMMARY_NEUTRAL_GLYPH, CLAN_SUMMARY_NEUTRAL_STYLE


def _target_rows(
    entries: Sequence[FileEntry],
    limits: tuple[int, int, int],
    trees: Sequence[str] = DEFAULT_TREES,
    *,
    max_rows: int = CLAN_SUMMARY_MAX_ROWS,
) -> tuple[list[TargetRow], int]:
    """Compute the ordered target ledger shared by both report projections."""

    sorted_entries = sorted(entries, key=lambda entry: _priority_key(entry, limits, trees))
    displayed_entries = sorted_entries[: max(0, max_rows)]
    rows: list[TargetRow] = []
    for entry in displayed_entries:
        severity = _classify(entry.line_count, limits)
        glyph, _ = _severity_display(severity)
        rows.append(
            TargetRow(
                path=entry.path,
                line_count=entry.line_count,
                severity=severity,
                tone=severity_tone(severity),
                glyph=glyph,
                cooled=entry.cooled,
            )
        )
    return rows, len(entries) - len(displayed_entries)


def _facts(
    tree_count: int,
    limits: tuple[int, int, int],
    *,
    selected: int,
    backlog: int,
    floor: int,
) -> dict[str, str]:
    return {
        "scan roots": str(tree_count),
        "limits": " / ".join(f"{limit:,}" for limit in limits),
        "floor": f"{floor:,}",
        "queue mode": "worst-first",
        "selected": f"{selected} of {backlog}",
    }


def _display_path(row: TargetRow, max_cells: int) -> str:
    suffix = " cooled" if row.cooled else ""
    budget = max(0, max_cells - len(suffix))
    return _elide_path(row.path, budget) + suffix


def _build_report(
    rows: Sequence[TargetRow],
    overflow: int,
    tree_count: int,
    limits: tuple[int, int, int],
    *,
    selected: int,
    backlog: int,
    floor: int,
) -> ChopReport:
    report = start_report("TOOBIG SPLIT")
    has_violation = any(row.severity == "violation" for row in rows)
    report.headline(
        f"{selected} of {backlog} files queued",
        tone="error" if has_violation else "warn",
    ).heading("TARGETS")
    table = report.rows(columns=("LINES", "FILE"))
    for row in rows:
        table.row(
            (
                str(row.line_count) if row.line_count is not None else "?",
                _display_path(row, CLAN_SUMMARY_WIDTH - 12),
            ),
            tone=row.tone,
            glyph=row.glyph,
        )
    if overflow:
        report.text(f"…and {overflow} more", tone="muted")
    if rows and rows[0].line_count is not None:
        report.gauge(
            _elide_path(rows[0].path, CLAN_SUMMARY_WIDTH - 12),
            rows[0].line_count,
            limits[0],
            tone=rows[0].tone,
        )
    return add_facts_footer(
        report,
        _facts(tree_count, limits, selected=selected, backlog=backlog, floor=floor),
    )


def _build_noop_report(
    tree_count: int,
    limits: tuple[int, int, int],
    *,
    floor: int,
) -> ChopReport:
    report = start_report("TOOBIG SPLIT").headline(
        "Every scanned file is within limits",
        tone="ok",
    )
    return add_facts_footer(
        report,
        _facts(tree_count, limits, selected=0, backlog=0, floor=floor),
    )


def _file_label(count: int) -> str:
    return "FILE" if count == 1 else "FILES"


def _render_clan_summary(
    entries: Sequence[FileEntry],
    tree_count: int,
    limits: tuple[int, int, int],
    *,
    selected: int = 0,
    trees: Sequence[str] = DEFAULT_TREES,
    max_rows: int = CLAN_SUMMARY_MAX_ROWS,
    floor: int | None = None,
) -> str:
    file_count = len(entries)
    file_label = _file_label(file_count)
    limit_text = " / ".join(f"{limit:,}" for limit in limits)
    resolved_floor = min(limits) if floor is None else floor
    lines = [
        Text(
            f"◆ TOOBIG SPLIT · {selected} OF {file_count} {file_label}",
            style=CLAN_SUMMARY_HEADER_STYLE,
        ),
        Text("MISSION", style=CLAN_SUMMARY_SECTION_STYLE),
        Text(
            "Decompose oversized Python modules into focused, reviewable units",
            style=CLAN_SUMMARY_MISSION_STYLE,
        ),
        Text("without changing behavior.", style=CLAN_SUMMARY_MISSION_STYLE),
        Text(""),
        Text("TARGETS", style=CLAN_SUMMARY_SECTION_STYLE),
    ]

    rows, overflow = _target_rows(entries, limits, trees, max_rows=max_rows)
    count_strings = [f"{row.line_count:,}" if row.line_count is not None else "?" for row in rows]
    count_width = max((len(count) for count in count_strings), default=1)
    path_cells = CLAN_SUMMARY_WIDTH - (2 + count_width + 2)
    for row, count_string in zip(rows, count_strings, strict=True):
        _, style = _severity_display(row.severity)
        path = _display_path(row, path_cells)
        lines.append(Text(f"{row.glyph} {count_string:>{count_width}}  {path}", style=style))

    if overflow:
        lines.append(Text(f"…and {overflow} more", style=CLAN_SUMMARY_FACTS_STYLE))
    lines.extend(
        [
            Text(""),
            Text(
                (
                    f"{tree_count} scan roots · limits {limit_text} · "
                    f"floor {resolved_floor:,} · worst-first"
                ),
                style=CLAN_SUMMARY_FACTS_STYLE,
            ),
        ]
    )
    return "\n".join(line.markup for line in lines)


def _state_root() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME")
    if isinstance(xdg, str) and xdg.strip():
        return Path(xdg).expanduser()
    return Path.home() / ".local" / "state"


def _ledger_path(project: str) -> Path:
    return _state_root() / "bugyi-chops" / "toobig_split" / f"{safe_fragment(project)}.json"


def _parse_timestamp(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def _pruned_stamps(stamps: Sequence[str], cutoff: datetime) -> list[str]:
    kept: list[str] = []
    for stamp in stamps:
        parsed = _parse_timestamp(stamp)
        if parsed is not None and parsed >= cutoff:
            kept.append(stamp)
    return kept


def _load_ledger(project: str) -> dict[str, dict[str, list[str]]]:
    path = _ledger_path(project)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    files = raw.get("files")
    if not isinstance(files, dict):
        return {}
    parsed: dict[str, dict[str, list[str]]] = {}
    for path_key, hashes in files.items():
        if not isinstance(path_key, str) or not isinstance(hashes, dict):
            continue
        kept_hashes: dict[str, list[str]] = {}
        for digest, stamps in hashes.items():
            if not isinstance(digest, str) or not isinstance(stamps, list):
                continue
            times = [stamp for stamp in stamps if isinstance(stamp, str)]
            if times:
                kept_hashes[digest] = times
        if kept_hashes:
            parsed[path_key] = kept_hashes
    return parsed


def _is_cooling(
    entry: FileEntry,
    ledger: Mapping[str, Mapping[str, Sequence[str]]],
    *,
    now: datetime,
    cooldown_hours: float,
    max_attempts: int,
) -> bool:
    if not entry.digest or cooldown_hours <= 0:
        return False
    cutoff = now - timedelta(hours=cooldown_hours)
    stamps = _pruned_stamps(ledger.get(entry.path, {}).get(entry.digest, ()), cutoff)
    return len(stamps) >= max_attempts


def _set_aside(invocation: ChopInvocation) -> frozenset[str]:
    raw = getattr(invocation.context, "set_aside", None)
    if not isinstance(raw, Sequence | AbstractSet) or isinstance(raw, str | bytes):
        return frozenset()
    return frozenset(item.strip() for item in raw if isinstance(item, str) and item.strip())


def _finding_evidence(entry: FileEntry) -> str:
    if entry.line_count is None:
        return "unknown line count"
    unit = "line" if entry.line_count == 1 else "lines"
    return f"{entry.line_count} {unit}"


def _supports_findings(result: ChopResultBuilder) -> bool:
    return callable(getattr(result, "add_finding", None)) and hasattr(result, "findings")


def _propose_supports_item(result: ChopResultBuilder) -> bool:
    if not _supports_findings(result):
        return False
    try:
        parameters = inspect.signature(result.propose).parameters
    except (TypeError, ValueError):
        return False
    return "item" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


def _record_findings(result: ChopResultBuilder, entries: Sequence[FileEntry]) -> None:
    if not _supports_findings(result):
        return
    result.findings = []
    for entry in entries:
        result.add_finding(entry.path, _finding_evidence(entry))


def _select_entries(
    entries: Sequence[FileEntry],
    *,
    limits: tuple[int, int, int],
    trees: Sequence[str],
    floor: int,
    max_proposals: int,
    set_aside: AbstractSet[str] = frozenset(),
) -> list[FileEntry]:
    candidates = [
        entry for entry in entries if _above_floor(entry, floor) and entry.path not in set_aside
    ]
    ordered = sorted(candidates, key=lambda entry: _priority_key(entry, limits, trees))
    active = [entry for entry in ordered if not entry.cooled]
    pool = active if active else ordered
    return pool[:max_proposals]


def _record_proposals(
    ledger: dict[str, dict[str, list[str]]],
    selected: Sequence[FileEntry],
    *,
    now: datetime,
    cooldown_hours: float,
) -> dict[str, dict[str, list[str]]]:
    cutoff = now - timedelta(hours=cooldown_hours)
    stamp = now.isoformat()
    for entry in selected:
        if not entry.digest:
            continue
        by_hash = ledger.setdefault(entry.path, {})
        stamps = _pruned_stamps(by_hash.get(entry.digest, []), cutoff)
        stamps.append(stamp)
        by_hash[entry.digest] = stamps
    pruned: dict[str, dict[str, list[str]]] = {}
    for path, hashes in ledger.items():
        kept_hashes: dict[str, list[str]] = {}
        for digest, stamps in hashes.items():
            kept = _pruned_stamps(stamps, cutoff)
            if kept:
                kept_hashes[digest] = kept
        if kept_hashes:
            pruned[path] = kept_hashes
    return pruned


def _write_ledger(project: str, ledger: Mapping[str, Mapping[str, Sequence[str]]]) -> None:
    destination = _ledger_path(project)
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": LEDGER_VERSION, "files": ledger}
    fd, temporary = tempfile.mkstemp(prefix=".toobig-split-", dir=destination.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def build_result(invocation: ChopInvocation) -> ChopResultBuilder:
    target = _resolve_target(invocation)
    trees = _trees(invocation)
    limits = _limits(invocation)
    floor = _min_floor(invocation, limits)
    max_proposals = _max_proposals(invocation)
    cooldown_hours = _cooldown_hours(invocation)
    max_attempts = _max_attempts_per_window(invocation)
    executable = _find_toobig(invocation, target.repo_root)
    files = _scan_files(executable, target.repo_root, trees, limits, invocation)
    if not files:
        result = result_with_summary(
            invocation,
            CHOP_NAME,
            {"trees": len(trees), "files": 0, "proposals": 0},
            status="no_op",
            reason="no_files_over_limits",
            report=_build_noop_report(len(trees), limits, floor=floor),
        )
        _record_findings(result, ())
        return result

    now = datetime.now(UTC)
    project = _ledger_project(invocation)
    ledger = _load_ledger(project) if cooldown_hours > 0 else {}
    set_aside = _set_aside(invocation)
    entries = [
        FileEntry(
            path=path,
            line_count=_line_count(target.repo_root / path),
            tree=tree,
            digest=_file_digest(target.repo_root / path),
        )
        for tree, path in files
    ]
    marked = tuple(
        replace(
            entry,
            cooled=_is_cooling(
                entry,
                ledger,
                now=now,
                cooldown_hours=cooldown_hours,
                max_attempts=max_attempts,
            ),
        )
        for entry in entries
    )
    over_limit = sorted(
        (entry for entry in marked if _above_floor(entry, floor)),
        key=lambda entry: _priority_key(entry, limits, trees),
    )
    selected = _select_entries(
        marked,
        limits=limits,
        trees=trees,
        floor=floor,
        max_proposals=max_proposals,
        set_aside=set_aside,
    )
    rows, overflow = _target_rows(marked, limits, trees)
    all_set_aside = bool(over_limit) and not selected and bool(set_aside)
    result = result_with_summary(
        invocation,
        CHOP_NAME,
        {"trees": len(trees), "files": len(files), "proposals": len(selected)},
        status="no_op" if all_set_aside else "ok",
        reason="all_findings_set_aside" if all_set_aside else None,
        report=_build_report(
            rows,
            overflow,
            len(trees),
            limits,
            selected=len(selected),
            backlog=len(files),
            floor=floor,
        ),
    )
    _record_findings(result, over_limit)
    if selected:
        clan_summary = _render_clan_summary(
            marked,
            len(trees),
            limits,
            selected=len(selected),
            trees=trees,
            floor=floor,
        )
        propose_item = _propose_supports_item(result)
        for index, entry in enumerate(selected):
            if propose_item:
                result.propose(
                    _proposal_prompt(entry.path, floor, wait_prefix=index > 0),
                    target.workspace,
                    proposal_id=f"split-{_path_digest(entry.path)}",
                    agent_name=_agent_name(entry.path),
                    clan=CLAN_TEMPLATE,
                    clan_summary=clan_summary,
                    model=PROPOSAL_MODEL,
                    wait_on=None,
                    item=entry.path,
                )
            else:
                result.propose(
                    _proposal_prompt(entry.path, floor, wait_prefix=index > 0),
                    target.workspace,
                    proposal_id=f"split-{_path_digest(entry.path)}",
                    agent_name=_agent_name(entry.path),
                    clan=CLAN_TEMPLATE,
                    clan_summary=clan_summary,
                    model=PROPOSAL_MODEL,
                    wait_on=None,
                )
    if cooldown_hours > 0 and selected and not _is_dry_run(invocation):
        updated = _record_proposals(
            ledger,
            selected,
            now=now,
            cooldown_hours=cooldown_hours,
        )
        try:
            _write_ledger(project, updated)
        except OSError as error:
            invocation.logger.debug(f"cooldown ledger write failed: {error}")
    return result


def main() -> None:
    run_chop(
        CHOP_NAME,
        "Propose one worst-first split-file agent per scan for oversized Python files",
        build_result,
    )


if __name__ == "__main__":
    main()
