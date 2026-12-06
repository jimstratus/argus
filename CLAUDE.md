# Argus — project context for Claude

> Multi-model code review skill. Dispatches a diff to a configurable roster of
> frontier LLM reviewers (GLM-5.4, MiniMax M4, Kimi K3.1 Pro, MiMo-V2.6-Pro,
> Qwen4-Max, Grok 4.7, DeepSeek V4 Pro, Hermes 4, Gemini CLI, Codex CLI,
> Claude CLI, OpenCode CLI, GitHub Copilot CLI), runs them in parallel, filters
> by confidence with cross-reviewer corroboration, and produces one merged
> review. Includes a benchmark mode that runs a fixture suite across all
> reviewers to build a leaderboard.
>
> GLM-5.4, MiniMax M4, and DeepSeek V4 Pro are **dual-route** (direct provider
> API + OpenRouter); `defaults.route_preference` (`openrouter` default | `direct`)
> — overridable via `--route-pref` / `--prefer-direct` / `--prefer-openrouter`
> or `ARGUS_ROUTE_PREF` — decides which each tries first. CLI reviewers are
> never reordered. A hosted KB site lives under `docs/` (GitHub Pages).

**Working directory for this project:** `d:\projects\.skills\argus\`

## Layout

```
argus/
├── SKILL.md                   # Claude Code skill entry — what /argus runs
├── README.md                  # human-facing overview
├── CLAUDE.md                  # this file
├── config.yaml                # reviewer registry, profiles, host rules, CLI cmds
├── .gitignore
├── prompts/
│   ├── reviewer_prompt.md     # strict-schema JSON prompt (base)
│   └── overlays/
│       ├── security.md
│       └── deep.md
├── scripts/
│   ├── _common.py             # subprocess + JSON + config + history.db helpers
│   ├── detect_host.py         # host CLI detection (claude/codex/gemini/opencode/unknown)
│   ├── dispatch.py            # parallel reviewer fan-out → reviews/*.json
│   ├── merge.py               # confidence filter + corroboration → merged.md + metrics.json
│   ├── estimate_cost.py       # pre-flight cost gate ($0.50 warn / $2 block review; $10/$30 bench)
│   ├── verify.py              # route reachability ping with fallback try
│   ├── benchmark.py           # fixture-suite leaderboard + agreement matrix
│   ├── stats.py               # reads history.db
│   ├── install_aichat.py      # generates ~/.config/aichat/config.yaml (no keys on disk)
│   └── adapters/
│       ├── __init__.py        # ROUTE_ADAPTERS registry
│       ├── aichat.py          # universal aichat wrapper (all 8 provider routes)
│       ├── gemini_cli.py      # gemini --yolo -p ""  (prompt via stdin)
│       ├── codex_cli.py       # codex exec --skip-git-repo-check -  (stdin)
│       ├── claude_cli.py      # claude -p --output-format text --bare  (stdin, nested-from-claude blocked)
│       ├── opencode_cli.py    # opencode run -  (stdin)
│       └── copilot_cli.py     # copilot -p "<stdin ptr>" --model X  (prompt via stdin)
├── fixtures/                  # benchmark inputs (diff.patch + ground-truth.json pairs)
│   ├── sql-injection/
│   ├── race-refund/
│   ├── secrets-leak/
│   └── clean-baseline/        # false-positive control (expected: 0 findings)
├── runs/                      # per-invocation artifacts (gitignored)
├── benchmarks/                # per-benchmark leaderboards (gitignored)
└── history.db                 # SQLite — runs, reviewer_runs, findings, benchmarks (gitignored)
```

## Environment — always use these conventions

- **OS:** Windows 11. Python `py -3.12 script.py` (not `python` — Windows Store stub). Bash via Git Bash.
- **ARGUS_HOME:** always set to `d:/projects/.skills/argus` before running scripts:
  ```bash
  export ARGUS_HOME=/d/projects/.skills/argus
  export PYTHONIOENCODING=utf-8          # required on Windows for non-ASCII output
  py -3.12 "$ARGUS_HOME/scripts/<script>.py" ...
  ```
- **API keys in env (never on disk):** `ZAI_API_KEY`, `MINIMAX_API_KEY`,
  `DEEPSEEK_API_KEY` (DeepSeek V4 Pro direct — api.deepseek.com),
  `OPENROUTER_API_KEY`, `KIMI_API_KEY` (consumer — not usable for Moonshot
  dev API), `NOUSRESEARCH_API_KEY` (missing — Hermes primary uses OR fallback),
  `GEMINI_API_KEY`, `OPENAI_API_KEY`. Claude CLI uses its own auth. `_common.build_aichat_env()` forwards `$<PROVIDER>_API_KEY` → `AICHAT_<CLIENT>_API_KEY` at subprocess dispatch.
- **Route preference:** `ARGUS_ROUTE_PREF={openrouter,direct}` (or
  `--route-pref` / `--prefer-direct` / `--prefer-openrouter`) overrides
  `defaults.route_preference`. Only `glm`, `minimax`, `deepseek`
  are reordered; logic lives in `_common.resolve_routes` /
  `resolve_route_preference` (single source of truth, used by dispatch /
  verify / benchmark / estimate_cost).
- **Installed CLIs:** `aichat 0.30.0` (scoop), `gemini` / `codex` / `copilot` (npm globals as `.cmd` shims — `shutil.which` resolves them), `claude`, `opencode` (scoop).

## Commit style

Follow the trailers convention used in OMC (the user's preferred style):

```
<type>(<scope>): <subject>

Optional body.

Constraint: <constraint>
Rejected: <alt> | <why>
Confidence: high|medium|low
Scope-risk: narrow|moderate|broad
Directive: <warning for future modifiers>
Not-tested: <uncovered scenario>
```

Include trailers when the decision matters. Skip them for typos / formatting.

## Canonical workflows

### Full verify (all routes)
```bash
py -3.12 "$ARGUS_HOME/scripts/verify.py" --all
```

### End-to-end review on current diff

**Default dispatch pattern is subagent-per-reviewer with a 4-at-a-time
concurrency cap** — see `SKILL.md` step 6 for the canonical recipe.

**Subagent prompt MUST require synchronous execution** of `dispatch.py`
(no `run_in_background` inside the subagent itself). If omitted, the
subagent's session ends before dispatch.py completes and the review JSON
is never written — observed in the wild as a "completed" subagent that
reports a plan ("I'll wait for the dispatch...") instead of results.
SKILL.md §6a has the canonical subagent prompt template that includes
the synchronous-execution wording.

The single-process invocation below remains valid as the legacy / quick
path for rosters of ≤4 reviewers.

```bash
RUN_DIR="$ARGUS_HOME/runs/$(date +%Y%m%dT%H%M%S)-manual"
mkdir -p "$RUN_DIR"
git diff HEAD > "$RUN_DIR/diff.patch"
py -3.12 "$ARGUS_HOME/scripts/estimate_cost.py" --roster "glm,minimax,gemini-or,codex" --diff "$RUN_DIR/diff.patch"
py -3.12 "$ARGUS_HOME/scripts/dispatch.py" --run-dir "$RUN_DIR" --roster "glm,minimax,gemini-or,codex" --diff "$RUN_DIR/diff.patch"
py -3.12 "$ARGUS_HOME/scripts/merge.py" --run-dir "$RUN_DIR"
```

### Benchmark (fixture suite → leaderboard)
```bash
py -3.12 "$ARGUS_HOME/scripts/benchmark.py" --runs 3 --profile panel
# or: --roster "a,b,c"  --fixtures "sql-injection,secrets-leak"
```

## Important behavior

### Host-CLI awareness
`detect_host.py` inspects env + parent process tree. Returns one of
`claude | codex | gemini | opencode | unknown`. `resolve_roster` (called by
dispatch.py and benchmark.py) applies `host_rules` from config.yaml: the
matching host's reviewer is always skipped (**inside Claude Code the `claude`
reviewer is auto-skipped** — the nested-invocation policy would block it).
`--roster` names are explicit: disabled/custom_only gates are waived and
host_rules `add` does not inject extra reviewers; profile-based rosters get
the full policy (disabled, tier, privacy, custom_only, host add).

### Reviewer naming + aliases
Reviewer keys are **version-free** (`glm`, `minimax`, `kimi`, `qwen`, `mimo`,
`grok`, `deepseek`, `hermes`) as of 2026-09-22. The model version lives in the
`model:` slug and `display:` string only, so a model bump is a one-line config
edit that never invalidates a saved profile, a `--custom` roster, or a
`history.db` row keyed by reviewer name. **Do not reintroduce version-named
keys.**

Old keys keep working via `aliases:` in config.yaml, resolved by
`_common.canonicalize_roster` (applied in `resolve_roster`, `estimate_cost.py`
and `verify.py`). A registry key always beats the alias map, and an alias plus
its canonical key dedupe to one reviewer.

`grok-4.20` aliases to **`grok-longctx`**, not `grok`: the old key named the
2M-context model, and `grok` is now Grok 4.7 at 500K. `grok-longctx` is the
only 2M-ctx reviewer in the registry — that is the whole reason it survives a
"newest flagship everywhere" pass.

### Model currency
**OpenRouter-routed** model IDs / ctx / `cost_per_m` were verified against the
live catalog (`GET https://openrouter.ai/api/v1/models`) on 2026-09-22, then
re-pinned for cost/ctx drift on 2026-09-29 via `scripts/refresh.py`, then every
slot was bumped to the newest model per provider on 2026-12-05. This
does **not** cover direct-provider slugs (zai, minimax, deepseek, nous) or
CLI-provider slugs (`minimax-coding-plan/…`, `ollama-cloud/…`, copilot) —
that API cannot see them, which is why `opencode-glm`'s `ollama-cloud/glm-5.4`
and the direct slugs were confirmed by hand against provider docs. `mimo` had
been pointing at a **delisted** slug (`xiaomi/mimo-v2-pro`) and was silently
dead. Re-verify pins with `python scripts/refresh.py` (or `/argus --refresh`)
before trusting a benchmark — it diffs OpenRouter-routed model id / ctx /
`cost_per_m` against `GET /api/v1/models` and exits non-zero on delisted or
drifted pins. **`verify.py --all` does NOT do this** — it only pings routes
for reachability and cannot see the catalog, so a reviewer pings green on a
stale ctx or price. Direct/CLI-only slugs remain a manual check.

### Confidence filter + corroboration
- Drop findings with effective confidence < 80.
- Bonus: +15 points when ≥2 reviewers flag the same issue (capped at 100).
- Merge clusters findings by file + anchor-based ±3-line proximity
  (`defaults.merge_line_tolerance`, `--line-tolerance`); the reported line is
  the cluster median. Do NOT re-implement "±3 bucketing" — it already exists
  in `merge.py:_merge`.

### Cost gates
- Review: warn $0.50, hard block $2.00 — overridable with `--yes-cost`
- Benchmark: warn $10, hard block $30
- Paid-CLI reviewers (Gemini / Codex / Claude / OpenCode / Copilot) have `cost_per_m: null` and count as $0.

### JSON extraction
`_common.extract_json` handles: raw JSON, `<think>` reasoning blocks
(Qwen3 / DeepSeek-R1 style), fenced code blocks, and embedded objects by
"findings" or "ok" key. The balanced-brace scanners track string/escape
state (braces inside descriptions are safe) and the last-resort fallback is
a single O(n) pass capped at 50 parse attempts. Every aichat reviewer we
tested returns usable JSON.

## Benchmark run protocol (learned from first full bench)

- **One shell per reviewer, always.** Even for aichat-routed reviewers. A
  single shell batching 6 aichat reviewers via asyncio is faster in CPU terms
  but blocks all result visibility until the slowest reviewer in the batch
  completes. Per-reviewer shells give per-reviewer timestamps, per-reviewer
  progress logs, and independent completion notifications.
- **Max 5 shells concurrent** on this machine (CPU + RAM + network headroom).
  Queue the rest; launch next-5 when any of the first 5 completes.
- **Hard wall-cap per reviewer.** `--max-wall-sec`. Defaults: aichat=600s,
  paid-CLI=1200s (CLIs have slow cold-starts). Cap prevents silent 40-min
  stalls like the first aborted run.
- **Always use `asyncio.gather(*tasks, return_exceptions=True)`** +
  per-reviewer try/except. One broken reviewer never kills the whole run.
- **Per-reviewer incremental writes.** Every reviewer writes its own
  `benchmarks/<TS>/per_reviewer/<reviewer>.json` when it finishes — tailable.
  Use `aggregate_bench.py --ts TS` to produce the combined leaderboard.
- **Always dry-run first.** `--runs 1 --fixtures <one>` with the full
  roster catches provider-config bugs in ~30s instead of 40 min.
- **Track wall-time per reviewer in the leaderboard.** Not a ranking axis
  on its own — a cost/quality trade-off column. Fast cheap frontier wins over
  slow expensive frontier when F1 is comparable.

## v2 ideas (captured for later)
- **User-action capture.** After merged.md is shown, collect accepted/rejected
  per finding into history.db. Use this for usage-driven preference weights.
- **`--compare runA runB`** diff two merged.md outputs side-by-side.
- ~~**`--refresh` command.**~~ **Shipped** as `scripts/refresh.py` / `/argus --refresh`.
  Diffs OpenRouter-routed pins (model id, ctx, cost_per_m) against
  `GET /api/v1/models`; exit 2 on delisted, exit 1 on metadata drift. Does not
  cover direct/CLI-only slugs. Auto-edit of config.yaml is still out of scope
  — the command reports; a human (or a later PR) applies the pin updates.

## Known issues / open work

| Issue | Status | Fix |
|---|---|---|
| OpenRouter balance depleted (Ryan) | set `route_preference: direct` / `--prefer-direct` (or `ARGUS_ROUTE_PREF=direct`); skip Gemini (OR-only) — use the `direct` profile | top up OR if the public default route is wanted |
| GLM z.ai direct (observed on 5.3) → "Insufficient balance" | fallback via OR works (under `openrouter` pref OR is primary anyway) | top up z.ai account |
| MiniMax direct (observed on M3) → works (slow, ~20s for fixture) | — | — |
| DeepSeek V4 Pro direct (`DEEPSEEK_API_KEY`) | dual-route; OR fallback works | set `DEEPSEEK_API_KEY` for the direct route |
| Kimi `KIMI_API_KEY` is consumer-only | forced OR primary (`moonshotai/kimi-k3.1-pro`) | need a Moonshot Platform dev key for a direct route |
| Kimi K3.1 Pro output is $8.10/M (was K3 $15) | fallback is `kimi-k2.7-code` ($0.63/$3.50) | swap primary/fallback if panel runs trip the $2 block |
| Nous Hermes direct → `NOUSRESEARCH_API_KEY` not in env | OR fallback works | set env var if wanted |
| Gemini CLI disabled (timeout hang) | run_subprocess now tree-kills on timeout | re-test on Windows, then re-enable in config |
| OpenCode CLI slow (42+s/call) | works, barely fits 45s verify timeout | dispatch timeout already 360s |
| Fixtures only cover 4 scenarios | leaderboard is noisy at N=4 | author more fixtures (auth bypass, XSS, null-deref, async races, TOCTOU, etc.) |

## Reviewer recommendations (initial, pre-benchmark)

Ryan's preferences so far: GLM and MiniMax (has direct subs; now GLM-5.4 / MiniMax M4).
Default `standard` profile: `glm, minimax, gemini-or, codex` — balances
Chinese + Western frontier, direct subs + paid CLIs. When OR balance is
depleted, Ryan runs the `direct` profile with `route_preference: direct`
(direct subs + CLIs, Gemini skipped).

After benchmark completes we'll know agreement-matrix redundancies and which
reviewers can demote to `custom_only` or fallback.

## GitHub push plan (deferred)

Ryan intends to publish Argus to his personal GitHub. Might be a general
skills repo or standalone. Before pushing:

- Verify `.gitignore` excludes `runs/`, `benchmarks/`, `history.db`, `__pycache__/`
- Ensure no API keys anywhere on disk (they aren't; double-check)
- Strip the initial-commit git history we made for self-review
- Consider README polish + screenshots of merged.md / leaderboard output

## Interaction with other skills/plugins

- `/gsd-code-review` has a sibling workflow; Argus's `--output gsd` emits
  the REVIEW.md schema so `/gsd-code-review-fix` can consume Argus output.
- OMC's benchmark fixtures at
  `~/.claude/plugins/marketplaces/omc/benchmarks/code-reviewer/` use a
  different schema (full code files + location-by-explanation ground truth).
  Argus fixtures are diff-based. Do NOT copy OMC fixtures directly — the
  schemas differ. Can port by synthesizing diffs from their code files.
