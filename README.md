# bugyi-chops

`bugyi-chops` is Bryan Bugyi's community [SASE](https://sase.sh/) plugin for
scheduled Axe jobs that watch repository health, submit guarded release PRs, and
propose maintenance work. It supplies three console scripts:

| Script | Responsibility |
| --- | --- |
| `bugyi_chop_ci_watch` | Notify on CI failures, merge guarded release-please PRs, and dispatch stale heavy workflows |
| `bugyi_chop_release_watch` | Notice that a scheduled release train stopped landing, and propose one repair |
| `bugyi_chop_toobig_split` | One worst-first condition-gated `%auto #split_file:<path>` agent per scan for the largest oversized Python file, routed through `@medium` |

The scripts never launch agents themselves. `bugyi_chop_toobig_split` scans and
assembles prompts, then uses the public `sase.chops` SDK to atomically write a
validated result document; Axe owns guard and trigger evaluation, keyed-proposal
deduplication, workspace allocation, proposal launches, and the final action lifecycle
for those proposals.

`bugyi_chop_ci_watch` is deliberately narrower. It never creates gates, launch
requests, repair prompts, or Axe proposals. Its GitHub mutations outside its own state
and report files are a guarded `gh pr merge --merge|--squash|--rebase --match-head-commit`
(the flag follows the repository's resolved `vars.merge_method`, default `merge`) for
an eligible release-please PR when `vars.merge_enabled` is true, and a guarded
`gh workflow run` of each repo's `heavy_workflows` when
`vars.heavy_dispatch_every_hours` is a positive interval, the newest run is at least
that old, and none is in flight. Both mutations require `SASE_CHOP_DRY_RUN=0`. Missing
or true dry-run context suppresses merging, dispatching, and notifications.

## Installation

Install the published package into the same managed environment as SASE:

```bash
sase plugin install bugyi-chops
```

`-g`/`--git` forces a built VCS snapshot install from this repository instead of the
published index distribution; it is not a development install. For local development
against this repository, see [Development and releases](#development-and-releases)
below.

All scripts require Python 3.12 or newer and `sase>=0.17.0,<0.20`. SASE 0.17.0 is the
first compatible release series for repository-scoped release gates. The package also
installs the `toobig` scanner used by `bugyi_chop_toobig_split`.

## The chop result contract

Axe invokes a configured script as `<script> --context <context.json>` and supplies
`SASE_CHOP_RESULT_FILE`. A successful script writes schema-versioned JSON like:

```json
{
  "schema_version": 1,
  "status": "ok",
  "summary": "toobig_split: files=1 proposals=1 skipped=0",
  "counters": {"files": 1, "proposals": 1, "skipped": 0},
  "proposed_launches": [
    {
      "id": "split_file-src-large_py",
      "prompt": "%if::\n```bash\npath=src/large.py\n...\n```\n%auto #split_file:src/large.py",
      "workspace": "gh:sase-org/sase",
      "model": "@medium"
    }
  ]
}
```

`status` is `ok`, `no_op`, `check_error`, or, on a SASE that accepts it, `undecided`: the
check ran well, and the answer isn't known yet. Axe validates the entire result before it
launches anything, injects the workspace/name/tribe scaffold, honors `wait_on`
dependencies, filters duplicate proposals, and tracks linked agents through
`action_succeeded` or `action_failed`. The prompts here may use inline macros such
as `#pr` and `#split_file`; they never use forbidden standalone `#!workflow`
references. This proposal contract governs `bugyi_chop_toobig_split` and
`bugyi_chop_release_watch`.
`bugyi_chop_ci_watch` always returns an empty `proposed_launches` list.

## `ci_watch`

`bugyi_chop_ci_watch` sweeps the configured repository allowlist through `actstat`,
reconciles each settled commit with the current default branch through bounded GitHub
queries, and publishes a combined `CI WATCH` report. Red observations keep typed job
evidence: workflow name, job name, conclusion, direct job/run URL, failing steps,
failing SHA, and current-head SHA when a stale settled failure is still actionable
while newer HEAD checks are unsettled.

Failure notifications are incident-combination based. The state file
`ci_watch_state.json` tracks per-repository failing-job fingerprints as the delta
source, plus one active incident covering the announced failing-repo set. Concurrent
failures produce a single `sase notify create` row (`-k ci-failure/<repos> -p …`);
material fingerprint churn, recoveries, and re-failures within that set add a quiet
`sase notify +1` note; a repo the current notification does not cover going red
creates a new row and supersedes the previous one (`-S`). All-green clears the
incident with a resolution +1 so a later recurrence is announced again. Failed
deliveries remain unsent and are retried on the next live tick. If the installed
`sase` CLI does not yet understand `-k` / `notify +1`, the chop falls back to the
legacy per-repository `sase notify create` flow for that tick.

Release handling is release-please only. Configure `vars.release_repositories` as a
list of repositories from `vars.repos`; generator mappings are rejected and other
release branch families are ignored. A release PR is mergeable only when all guards
pass: exactly one release-please candidate for the repository, configured default base,
non-draft, mergeable and clean, non-empty fully green check rollup, a green current
default branch, idle release-please/publish workflow, deterministic dependency order,
`max_merges_per_tick`, explicit live mode, a final PR/default-branch reread, repository
metadata allowing the chosen merge strategy, and `--match-head-commit` race protection.
When GitHub reports the configured strategy disabled for that repository, the chop
records `merge_method_not_allowed` and does not call `gh pr merge`.

By default "a green current default branch" means the actstat sweep classified it green.
Configuring `vars.gating_workflows` (a list of workflow names, empty by default) switches
that guard to explicit HEAD evidence instead: every named workflow must have a completed,
green run at the exact current default-branch HEAD, distinguishing a workflow that never
ran (`gating_workflow_missing`), is still running (`gating_workflow_in_flight`), and ran
red (`gating_workflow_red`). This makes release eligibility independent of the broader
actstat classification, so unrelated flaky or red workflows outside the allowlist no
longer block a release. Configuring `vars.heavy_workflows` (also empty by default) adds a
freshness requirement on top: every named heavy workflow's newest completed run on the
default branch must be green and no older than `vars.heavy_max_age_hours` (default `6`),
reported as `heavy_lane_not_green` or `heavy_lane_stale` otherwise. Both allowlists are
re-checked, from a freshly fetched HEAD, during the final pre-merge reread. Leaving both
lists empty preserves the pre-existing actstat-only behavior. `vars.merge_method`
(`merge`, `squash`, or `rebase`; default `merge`) selects the `gh pr merge` flag.
`vars.heavy_dispatch_every_hours` (default `0`, which disables dispatch) starts those
same `heavy_workflows` on the default branch when the newest per-workflow run is at
least that many hours old and none is in flight. A 15-minute cooldown after a live
dispatch covers a run that is slow to appear in the list. Dispatch never changes
release eligibility, incidents, or merge decisions; a failed read or dispatch is
reported on the compact summary and the CI WATCH report.

`vars.merge_method`, `vars.gating_workflows`, `vars.heavy_workflows`,
`vars.heavy_max_age_hours`, and `vars.heavy_dispatch_every_hours` each accept either
the flat form shown above or a mapping. Mapping keys are release repository names in
`owner/repo` form plus the reserved `default` key. Resolution is explicit repository
entry, then mapping `default`, then the built-in default (`merge`, empty workflow
lists, `6` hours, and `0` dispatch hours). Unknown repositories, non-string keys,
malformed values, and invalid merge methods fail closed before the chop starts work.

Successful merge submissions are written durably with `notification_sent: false` before
any SASE notification is attempted. The release notification is marked delivered only
after `sase notify create` succeeds, so a later tick retries an unsent release notice.
Failure notifications use `sase notify create` with a dedup key (and `sase notify +1`
for later corroboration) on a current SASE, with the same retry rule.
If report publication fails, inline notifications still include the full evidence but
omit the `ViewReport` action and the chop returns `check_error` so the failure is
visible.

Minimal configuration:

```yaml
vars:
  actstat_bin: /home/bryan/.cargo/bin/actstat
  gh_bin: gh
  sase_bin: sase
  repos: [sase-org/sase, sase-org/sase-core, sase-org/sase-telegram]
  release_repositories: [sase-org/sase-telegram, sase-org/sase]
  merge_order: [sase-telegram, sase]
  max_merges_per_tick: 1
  merge_enabled: true
```

Configuration adding an explicit merge method and release gates:

```yaml
vars:
  # ... same as above ...
  merge_method: squash
  gating_workflows: [CI]
  heavy_workflows: [E2E]
  heavy_max_age_hours: 6
```

Configuration with repository-specific release settings:

```yaml
vars:
  # ... same as above ...
  merge_method:
    default: squash
    sase-org/sase: merge
  gating_workflows:
    default: []
    sase-org/sase: ["Master Gate"]
  heavy_workflows:
    default: []
    sase-org/sase: ["Full CI"]
  heavy_max_age_hours:
    default: 6
  heavy_dispatch_every_hours:
    default: 0
    sase-org/sase: 2
```

## `toobig_split`

`bugyi_chop_toobig_split` runs `toobig --files-only` for each configured tree,
normalizes and de-duplicates its paths, sorts the backlog worst-first, and emits
one proposal for the highest-priority file that is still above `min_floor`
(default `min(limits)`) and not cooling.

The scanner contract is fail-closed around two healthy outcomes. Exit `0` is a
completed scan whose stdout listing, if any, contains only informational or
warning-level paths. Exit `1` with one or more listed paths is also a completed
scan: `toobig` uses that exit code for a hard-limit hit and still writes the
matching paths to stdout, which this chop consumes as actionable findings.
Malformed invocations, missing trees, and other filesystem errors reuse exit
`1` but produce no path payload; those empty exit-`1` results, and every other
nonzero status, remain a typed `check_error`.

Each proposal has:

- the shared `toobig-@` clan template, with a keyed basename member template
  (`<basename>.{@<path-digest>}`);
- the same Rich `clan_summary` metadata, describing the mission, selected-of-backlog
  counts, configured limits, floor, and worst-first queue;
- structured `model: "@medium"`, which Axe renders as one `%model:@medium`
  directive alongside `%auto #split_file:<path>`;
- one `%if::` Bash fence followed by `%auto #split_file:<path>` as its prompt,
  prefixed with `%role:worker` via `sase.chops.with_worker_role`, so the launch uses
  the target project's `roles.worker` settings. An older SASE that only has
  `with_coder_weight` gets a `%queue(weight=...)` prefix instead, and one with
  neither gets no prefix;
- no proposal `dedupe_key`; every scheduled scan may reconsider files that remain
  oversized;
- no `wait_on` chain. Default `max_proposals` is `1`. Values greater than `1` are
  rejected while a bare `%wait` still becomes a runner-level named wait.

The `%if` fence runs immediately before typed admission. SASE briefly claims a
temporary numbered workspace to evaluate it — never a runner, agent identity, or
model request — and releases that claim once the verdict is settled, whether the
proposal is eligible or skipped. This is why a queued condition still sees a file
an earlier agent already split even when the chop's own checkout is stale: the
leased checkout synchronizes from the configured upstream before `%if` runs. The
proposal skips when the target file is gone or has dropped to or below the
configured floor (`min(limits)`, 700 lines in the default configuration) in that
freshly leased checkout. A read/count failure for an existing file is a visible
condition error. This requires SASE's `typed_launch_units` flag and a compatible
SASE 0.17+ runtime through the 0.19.x line; older SASE 0.13.x runtimes reject
these directives before model dispatch.

A `(path, sha256 of file bytes)` cooldown ledger at
`${XDG_STATE_HOME:-~/.local/state}/bugyi-chops/toobig_split/<project>.json`
records each proposal. After `max_attempts_per_window` (default `2`) attempts on
the same content within `cooldown_hours` (default `24`), that file is skipped so
the next worst file can take the slot. When every candidate is cooling, selection
falls back to plain priority order. `cooldown_hours: 0` disables the ledger. An
unreadable ledger degrades to no cooldown without failing the scan. Dry runs
never record proposals.

The structured `@medium` field is the only model source. It selects SASE's
configurable, load-balanced alias pool rather than pinning a concrete
provider/model in the prompt body, so operators retune `@medium` centrally
without a per-chop model variable.

The repeated summary metadata is deliberate: after conditional admission or any other
proposal filtering, any surviving proposal can safely become the clan declarer. Axe
allocates the concrete clan template once per actionable scan and emits the summary
exactly once on that declaration; clan joiners do not redeclare it. In ACE the default
scan reads as:

```text
◆ TOOBIG SPLIT · 1 OF 3 FILES
MISSION
Decompose oversized Python modules into focused, reviewable units
without changing behavior.
2 scan roots · limits 1,000 / 850 / 700 · floor 700 · worst-first
```

Concrete agent names look like `toobig-<token>.<basename>.<token>`, for example
`toobig-3j.test_query_profile.0`. Two files that share a basename keep the same
readable stem and allocate distinct member tokens (`.0`, `.1`) inside that clan.
All proposals from that scan belong to the same clan generation, while later scans
can allocate a new one. The plugin authors only the `toobig-@` clan template, a
keyed basename member template, and proposal metadata; it never inspects live
agents or chooses concrete tokens. Axe alone allocates the clan and member
tokens, injects declaration/join directives, and launches agents.

The script deliberately has no flock, no `sase agent list`, and no `sase run`. Those
responsibilities now belong to Axe:

```yaml
axe:
  lumberjacks:
    maintenance:
      description: |-
        Propose split-file maintenance for oversized Python files once a minute

        Runs every 60 seconds so the chop can notice when its 10-minute `run_every` window opens. Use this lane for
        low-cost maintenance proposals guarded by AXE, not for commit-threshold audits.

        The `toobig-` clan inhibit guard prevents a new split-file scan while an earlier split is still active.
      interval: 60
      chops:
        toobig_split:
          script: bugyi_chop_toobig_split
          description: |-
            Split oversized Python files in sase

            Runs `bugyi_chop_toobig_split` every 10 minutes for the `sase` target and scans the configured `src` and
            `tests` trees with the `1000`, `850`, and `700` line limits.

            Each actionable scan emits at most one worst-first `toobig-` clan proposal (`max_proposals: 1`). The
            member rechecks the configured 700-line floor through `%if` before admission, so stale files skip without
            allocating an agent while still-oversized files launch normally. A (path, content-hash) cooldown gives a
            stubborn file two tries in 24 hours, then skips it until the file changes or the window elapses. The chop
            sets the structured proposal model to `@medium`; Axe emits `%model:@medium` and SASE consumes the alias
            pool at each real invocation.
          run_every: 10m
          inhibit_if:
            agent_clan: {name_prefix: toobig-}
          for_each:
            source: projects
            names: [sase]
          vars:
            trees: [src, tests]
            limits: [1000, 850, 700]
            max_proposals: 1
```

The projects target source supplies both `target.workspace` and
`target.workspace_dir`. For a literal target, provide the same fields. Compatibility
environment variables are also accepted: `SASE_TOOBIG_SPLIT_PROJECT`,
`SASE_TOOBIG_SPLIT_REPO_ROOT`, `SASE_TOOBIG_SPLIT_LAUNCH_REF`,
`SASE_TOOBIG_SPLIT_TREES`, `SASE_TOOBIG_SPLIT_LIMITS`,
`SASE_TOOBIG_SPLIT_TOOBIG`, `SASE_TOOBIG_SPLIT_MAX_PROPOSALS`,
`SASE_TOOBIG_SPLIT_MIN_FLOOR`, `SASE_TOOBIG_SPLIT_MAX_ATTEMPTS_PER_WINDOW`, and
`SASE_TOOBIG_SPLIT_COOLDOWN_HOURS`.

## `release_watch`

`bugyi_chop_release_watch` reports one finding when bob-cli's daily release train has
stopped landing: commits wait since the last release, and the scheduled attempts since
then failed or were cancelled on at least two New York days. A later attempt that
succeeded starts the count again. The evidence names the jobs of the newest attempt that
failed, the number of attempts, and the number of waiting commits.

It only reads: `gh api` with `GET`, and `sase bead list` in the project's checkout.

- **Paused train:** no finding, and nothing starts. The train counts as paused unless
  the repository variable `RELEASES_PAUSED` is exactly `false`.
- **Unknown state:** GitHub or the bead store cannot be read. The result is
  `check_error`, so nothing starts and no run gets a verdict.
- **Untried repair:** a repair of the standing task is done, but no completed attempt
  started after that. The result is `undecided`, because only the next train can prove
  the repair. It isn't an error, and no run gets a verdict. Expect it for up to a day
  after each repair. If the installed SASE or its core doesn't know `undecided`, the
  result is `check_error` instead, and SASE reports it as an error.

The finding is named after the last release, such as `release after v0.10.0`. So misses
stop counting against it once a release lands. The job needs a SASE whose jobs can
report findings, and is meant for a standing task whose runs a
person reviews:

```yaml
release_watch:
  script: bugyi_chop_release_watch
  run_every: 3h
  standing: release
  runs:
    review: each
  for_each:
    source: projects
    names: [bob-cli]
  vars:
    repo: bobs-org/bob-cli
```

Only `vars.repo` is required. The others are `workflow` (`release.yml`), `branch`
(`master`), `paused_variable` (`RELEASES_PAUSED`), `standing_key` (`release`, the same
as the job's `standing`), `gh_bin` and `sase_bin`. The proposed prompt follows bob-cli's
own release rules, so another repository needs its own prompt first.

## Debugging

Preview configured chops without side effects:

```bash
sase axe chop run 'ci_watch' -L ci_watch --dry-run --chop-verbose
sase axe chop run 'toobig_split[sase]' -L maintenance --dry-run --chop-verbose
# Short flags:
sase axe chop run 'ci_watch' -L ci_watch -n -V
sase axe chop run 'toobig_split[sase]' -L maintenance -n -V
```

`-V` sets `SASE_CHOP_VERBOSE` and prints scanner commands and target diagnostics.
Every actual invocation also emits a compact summary line with bounded integer
counters and an explicit reason for no-op/error outcomes.

For lower-level diagnosis, reuse a context JSON written by Axe and invoke a script
directly. `ci_watch` requires `SASE_CHOP_DRY_RUN=0` before it can notify or submit a
merge; all other direct invocations render decisions only:

```bash
SASE_CHOP_RESULT_FILE=/tmp/ci-watch-result.json \
  bugyi_chop_ci_watch --context /path/to/context.json --verbose
jq . /tmp/ci-watch-result.json

SASE_CHOP_RESULT_FILE=/tmp/toobig-result.json \
  bugyi_chop_toobig_split --context /path/to/context.json --verbose
jq . /tmp/toobig-result.json
```

## Development and releases

```bash
just install
just check
```

When developing before the matching SASE release is available on PyPI, first run
`just install` in a current SASE source checkout (with its linked `sase-core`), then
reuse that environment:

```bash
BUGYI_CHOPS_VENV_BIN=/path/to/sase/.venv/bin just install
BUGYI_CHOPS_VENV_BIN=/path/to/sase/.venv/bin just check
```

`just check` runs formatting/lint/type checks, pytest with branch coverage, builds the
wheel and source distribution, and validates both artifacts with Twine. Pull requests
and pushes to `master` run the same checks on Python 3.12 and 3.13.

Releases are tag-driven. Set the package version, push the matching `v<version>` tag,
and the publish workflow rebuilds and tests the package before uploading to PyPI via
GitHub trusted publishing. No long-lived PyPI token is stored in the repository.

## License

[MIT](LICENSE)
