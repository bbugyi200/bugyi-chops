"""Shared integration helpers for console-script tests."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest


def run_chop(
    main: Callable[[], None],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target: dict[str, Any] | None = None,
    variables: dict[str, Any] | None = None,
    set_aside: Sequence[str] | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    result_path = tmp_path / "result.json"
    context_path = tmp_path / "context.json"
    context_payload: dict[str, Any] = {
        "max_hook_runners": 1,
        "max_agent_runners": 1,
        "zombie_timeout_seconds": 60,
        "query": "",
        "lumberjack_name": "bugyi-chops-test",
        "state_dir": str(tmp_path / "state"),
        "all_changespecs_file": str(tmp_path / "all.json"),
        "filtered_changespecs_file": str(tmp_path / "filtered.json"),
        "all_patches_file": str(tmp_path / "all.json"),
        "filtered_patches_file": str(tmp_path / "filtered.json"),
        "verbose_lumberjack_diagnostics": False,
        "result_file": str(result_path),
        "target": target or {},
        "vars": variables or {},
    }
    if set_aside is not None:
        context_payload["set_aside"] = list(set_aside)
    context_path.write_text(json.dumps(context_payload), encoding="utf-8")
    argv = ["chop", "--context", str(context_path)]
    if verbose:
        argv.append("--verbose")
    monkeypatch.setattr(sys, "argv", argv)
    main()
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert isinstance(result, dict)
    return result


@pytest.fixture
def run_chop_main() -> Callable[..., dict[str, Any]]:
    return run_chop


class FindingsCapableResult:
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
    ) -> FindingsCapableResult:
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
    ) -> FindingsCapableResult:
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
