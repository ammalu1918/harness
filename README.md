# sdlc-harness

A model-agnostic, agentic SDLC build harness in Python. Give it an intent and a git repo; it
runs the change through a gated pipeline and leaves you a branch (or a merge) plus a full
audit trail.

```
intent ─► spec ─► plan ⇄ plan review ─► build (per task: agent loop → verify → commit)
                                            ▲                    │
                                            │ fix tasks          ▼
                                            └──── evaluate (tests + QA agent + skeptical judge)
                                            └──── review (code review; blocker/major ⇒ rework)
                                                                 │
                                                                 ▼
                                                 gate (risk tier ⇒ auto-merge / PR / human approval)
```

| Document | For |
|---|---|
| [docs/ADOPTION.md](docs/ADOPTION.md) | rolling it out to a project and a team |
| [docs/GATES.md](docs/GATES.md) | the enforced gates: what they require, refusal messages, overrides, CI |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | how the package and the generated pipeline fit together |
| [AGENTS.md](AGENTS.md) | rules for agents (and people) changing this repository |
| [CONTRIBUTING.md](CONTRIBUTING.md) | development setup, tests, releasing |
| [CHANGELOG.md](CHANGELOG.md) | what changed in each version |


## Default models

With no `[models]` section, the harness uses **GitHub Copilot through opencode**: sign in once with
`opencode auth login`, and no API key is needed.

| Role | Model |
|---|---|
| architect, critic, tech lead (`sdlc-lead`) | `github-copilot/claude-sonnet-5.5` |
| everyone else (PM, developers, integrator, QA, reviewers, judges, release) | `github-copilot/claude-haiku-5.5` |

- `harness init` writes these into `harness.toml` and turns on the opencode engine.
- `harness opencode init --standalone` makes Haiku the project default in `opencode.json` (without
  overwriting a `"model"` you already set) and pins Sonnet only on `sdlc-lead`, `sdlc-architect` and
  `sdlc-critic`.
- Choosing another default (`harness init --model anthropic:claude-sonnet-5-5`, or
  `[models] default = ...`) applies it to every role except the ones you set explicitly.

## Quick start

```bash
pipx install ./sdlc_harness-0.17.0-py3-none-any.whl     # or: pipx install "git+https://<your-repo>@v0.17.0"
mkdir myapp && cd myapp                                 # or cd into an existing repo
harness init --commit                                   # presets: --preset solo|team|enterprise; --openspec --opencode --ci github
opencode auth login                                     # default models: GitHub Copilot via opencode
harness doctor                                          # preflight checks
harness skills init                                     # draft project skills, review, commit
harness run "..." --pr                                  # push the branch and open a pull request
harness run "Scaffold a Python CLI 'myapp' with pytest tests"
```

Rolling this out to a team, or distributing it to other teams: see [docs/ADOPTION.md](docs/ADOPTION.md).

## Pull requests

The harness commits each verified task on a `harness/<run-id>` branch. With PRs enabled, it also
pushes that branch and opens the pull request (GitHub, via the `gh` CLI):

```bash
brew install gh && gh auth login          # once; `gh auth setup-git` lets git push with the same login
harness run "Add input validation to the share API" --pr
harness status                            # shows the PR URL
harness pr [run-id]                       # push and open (or update) a PR for a finished run
```

Or turn it on for every run in `harness.toml`:

```toml
[pr]
enabled            = true
draft_for_approval = true     # high-risk runs open as draft PRs; `harness approve <run>` marks them ready
github_auto_merge  = false    # if the gate allows auto-merge, enable GitHub auto-merge (merges after CI)
merge_method       = "squash"
labels             = ["sdlc-harness"]
reviewers          = ["acme/backend"]
remote             = "origin"
# base             = "main"   # default: the branch the run started from
```

| Gate outcome | What happens |
|---|---|
| Low risk | Push, open a ready PR. With `github_auto_merge`, GitHub merges it once checks pass. |
| Needs a human (high-risk paths, big diff) | Push, open a **draft** PR. Review it on GitHub; `harness approve <run>` pushes any final commits (such as the OpenSpec archive) and marks it ready. |
| Rework or re-run | Push again. The existing PR is updated (title, body), never duplicated. |

- **Merging happens on GitHub.** In PR mode the harness never merges locally, so branch
  protection, CI and CODEOWNERS all apply.
- **Protected branches are always merged by a human.** `[gates] protected_branches = ["main", "master"]`
  (set by `harness init`) means the harness never merges into those branches by any route: gate
  auto-merge, `harness approve --merge`, or GitHub auto-merge. It stops at a branch or PR for you to
  merge. Glob patterns like `"release/*"` work too.
- **You land back on your base branch** after a run, so the next `harness run` starts from it.
- **The PR body is the run summary:** acceptance criteria, tasks, changed files, risk, critic
  results, release notes and cost.
- **A failed push or PR never fails the run.** The reason is recorded and shown by
  `harness status`, together with a GitHub compare link to open the PR by hand. Then fix it, for
  example with `gh auth login`, and run `harness pr`.
- Pushes use `--force-with-lease` on the run's own branch only, skip pre-push hooks, and never
  prompt. `harness doctor` checks the remote and `gh auth status` when PRs are enabled.

## AGENTS.md

If your repository has an `AGENTS.md` (or a `CLAUDE.md`), the harness treats it as always-on project
rules:

- **Every agent gets it, ahead of its skills:** developers, integrator, QA, critic, PM, architect,
  reviewers and release manager.
  - With the opencode engine, opencode loads `AGENTS.md` itself, so sessions don't get a second copy.
  - Judges don't get it: they grade only against the spec.
- **`CLAUDE.md` is read too,** unless it is a copy of, symlink to, or short pointer to
  `AGENTS.md` (such as `@AGENTS.md`). Choose the files with `[project] instructions = ["AGENTS.md"]`.
- **Skills complement it.** `harness skills init` tells the drafter that `AGENTS.md` already
  reaches every agent, so skills add role-specific depth instead of repeating it, and flag any
  contradiction with `TODO(verify)`.
- **`harness init --agents-md`** adds a short, marked section (`<!-- sdlc-harness:begin/end -->`)
  explaining the harness to other tools and people. Re-running refreshes only that section; your
  own content is never touched.
- **Keep it short.** Over 12k characters it is truncated, and `harness doctor` warns.

Where things go:

| | Holds | Read by |
|---|---|---|
| `AGENTS.md` | the few rules *every* agent and tool must follow: build/test commands, golden rules, things never to do | all agents, every tool (opencode, Codex, Claude Code...) |
| `.opencode/skills/*/SKILL.md` | deeper, role-specific know-how: test patterns, architecture map, security checklist, domain terms | the roles listed in each skill |
| `harness.toml` | how the harness runs: models, budgets, gates, PRs, critic | the harness |

## Project skills

Skills are short `SKILL.md` instruction packs that teach the agents how *this* repository works:
its conventions, tests, architecture, security rules, domain terms and release process. They are
the single biggest lever on quality after the test suite. They also save tokens, because agents
stop rediscovering the codebase every session.

```bash
harness skills init              # drafts the standard set from evidence in this repo
harness skills list              # which skills exist, their roles, and TODO(verify) left
# review each .opencode/skills/<id>/SKILL.md, resolve every TODO(verify), then commit
```

| Skill | Given to |
|---|---|
| `project-conventions` | developers, integrator, critic, architect, all reviewers |
| `testing` | developers, QA, critic, tests reviewer, architect |
| `architecture` | PM, architect, developers, critic, architecture reviewer |
| `security-checklist` | developers, critic, security reviewer |
| `domain-glossary` | PM, architect, QA, critic |
| `release` | release manager |
| `openspec-authoring` | PM, architect (when OpenSpec is enabled) |

- **Drafted from evidence.** `skills init` reads build files, CI and linter config, a spread of
  real source and test files, docs, existing specs and recent commit messages. The drafter must
  cite real paths and commands. Anything it inferred is marked `TODO(verify):` for you to check,
  and `harness doctor` warns until those are resolved. Use `--template` to write outlines to fill
  in by hand with no model calls, and `--only testing,architecture` to draft some, not all.
- **One file, every engine.** Files live in `.opencode/skills/<id>/SKILL.md` with `name`,
  `description` and `metadata.sdlc-harness-roles`.
  - opencode discovers and loads them itself, and opencode sessions get a pointer telling them to
    load the relevant ones.
  - The built-in engine and the planning, review and critic steps get each role's skills inline in
    the prompt; they're part of the cached prefix, so that's cheap with prompt caching.
  - Judges never get skills: they grade only against the spec.
- **Your own skills work too.** Add a folder under `.opencode/skills/` (or `.agents/skills/`) with
  `name`, `description` and `sdlc-harness-roles: "developer critic"`, or `"*"` for every role.
- Turn them off with `[skills] enabled = false`.

## Critic (pre-PR)

With `[critic] enabled = true` (which `harness init` sets), a critic attacks the finished change
after code review and before the gate opens a PR:

```
build → evaluate → review → CRITIQUE → gate / PR
                      ▲          │ confirmed blocker/major findings + their failing tests
                      └─ rework ─┘
```

1. **Regression check first.** Failing tests from earlier critiques are re-run at the new HEAD,
   with no LLM involved. If the developers didn't keep a test, the critic's saved copy is used. Any
   test that still fails stays open.
2. **Attack in a throwaway checkout.** The critic agent (`critic` role, opencode agent
   `sdlc-critic`) hunts for real defects in a detached worktree: edge cases, error paths, spec gaps,
   regressions, concurrency and security. It can never touch the run branch.
3. **Evidence or it didn't happen.** Every finding must include a minimal test and the command
   that shows it failing. The harness re-runs each command itself and drops findings whose test
   passes or whose file is missing.
4. **Independent judge.** A separate role (`critic_judge`, which falls back to the evaluator's
   model) rejects tests that assert behaviour the spec doesn't require, or that fail because the
   test itself is broken.
5. **Rework with the proof attached.** Confirmed, valid `blocker`/`major` findings go back to the
   developers, with each failing test included in the fix task to make pass and keep as a
   regression test. `minor` findings are listed in the PR summary.

Artifacts: `critique_<cycle>.json/.md` (blocking, minor, rejected, not reproduced),
`critic_<cycle>.jsonl` (the session), `critic/c<cycle>/` (the confirmed failing tests).
Interactively in opencode, `/sdlc-critique [base]` runs the same check on your branch before you
open a PR. Cost: one agent session per cycle (`max_steps`, capped by `session_cap_usd`) plus one
judge call when something is confirmed.

```toml
[critic]
enabled      = true
max_findings = 5                      # most severe first
block_on     = ["blocker", "major"]
max_steps    = 30
validate     = true                   # independent judge
```

## Cost and token control

The defaults cut spend without loosening the quality bar. Tests, the evaluation quorum and the
review gate decide what ships, never a cheaper shortcut.

| Lever | What it does | Quality impact |
|---|---|---|
| **Prompt caching** (`prompt_cache`, on) | Anthropic requests mark the system prompt and the last two user turns with `cache_control`, so each agent step re-reads the conversation from cache at ~0.1× input price instead of paying full price. OpenAI-compatible providers cache automatically; usage reports their `cached_tokens`. | None |
| **Cache-stable context** (`compact_trigger_chars`) | The agent loop no longer trims old output every step (which invalidated the cache on every call). It trims in one batch when the context passes the threshold. | None |
| **Model ladder** (`developer_ladder`) | Coding sessions start on the first (cheapest) model and move up one rung each time verification fails. Escalated tasks and the integrator go straight to the top rung. | Same acceptance bar: tests decide, not the model |
| **Early-stopping panels** (`early_stop_panels`, on) | Judges are polled only until the vote is decided. With a 3-member majority, two agreeing votes settle it. | Plan review: identical outcome. Evaluation: stops only when every polled judge agrees fully, so there is nothing to debate |
| **Incremental re-review** (`incremental_review`, on) | Rework cycles send reviewers only the fix diff plus the findings it addresses, not the whole change again. Evaluation still sees the full change. | Reviewers must confirm each prior finding is fixed |
| **Diff filtering** (`diff_exclude`) | Lockfiles, minified, generated and binary files are left out of judge and reviewer diffs, with a note naming them. | None for review purposes |
| **Skipped calls** | No architect graph call for single-task builds or when `max_parallel = 1`; no triage without blocking findings. | None |
| **Session cap** (`session_cap_usd`) | One runaway agent session fails its attempt, and the ladder or escalation takes over; the run continues. | Bounded by retry policy |
| **Soft budget gate** (`soft_limit_usd`) | At a stage boundary past the limit, the run pauses for approval (`harness approve <run> --budget 40`) instead of quietly degrading. `max_cost_usd` remains the hard stop. | You decide |

See where the money went:

```
$ harness cost            # latest run; or: harness cost <run_id>
run 20261122-...: 84 calls, $3.1840, input 412k + cached 2.9M (hit rate 86%), output 61k
by role      calls   cost $  share ...
developer       52   1.9020    60% ...
qa_judge_0       2   0.3110    10% ...
by stage / by model / by task ...
```

A starting point that keeps quality and trims cost:

```toml
[cost]
developer_ladder  = ["anthropic:claude-haiku-5-5", "anthropic:claude-sonnet-5-5", "anthropic:claude-opus-5-5"]
session_cap_usd   = 3
soft_limit_usd    = 15        # pause and ask; [limits] max_cost_usd stays the hard stop

[models]                      # spend on judgement, save on boilerplate
default         = "anthropic:claude-sonnet-5-5"
architect       = "anthropic:claude-opus-5-5"
release_manager = "anthropic:claude-haiku-5-5"
```

Prices: set `[pricing]` per model as `[input, output]` or `[input, output, cache_write, cache_read]`
in USD per million tokens. Without cache prices, Anthropic models use write 1.25× and read 0.1×
input, and other providers use read 0.5×. Anthropic only caches prompts above its minimum size (about
1–2k tokens) and for about 5 minutes, which suits agent loops and back-to-back panel calls.

## opencode

The harness and [opencode](https://opencode.ai) share one set of role agents (tested with opencode 1.19):

**1. opencode as the engine.** With `--engine opencode` (or `[opencode] enabled = true`), every agentic
session (developers, integrator, QA, OpenSpec authors) runs as a headless
`opencode run --format json --agent sdlc-<role>` in the task's directory or worktree:

- opencode's own tools (edit, read, grep, bash, LSP) do the work, using your providers, sign-ins
  and `opencode.json`.
- Each session's JSON event stream is saved as its transcript. Per-step tokens and cost go into the
  run budget, and a session is stopped mid-run if it would exceed the budget.
- `HARNESS_NOTE:` lines in tool output reach the shared notes, as with the built-in engine.
- The role agents enforce the harness's rules through opencode permissions. Developers cannot
  commit, push, switch branches, reset, stash, merge or clean (even with `--auto`). Reviewers and
  the release manager are read-only. QA cannot edit.
- If the repo doesn't ship its own `.opencode/agents/sdlc-*.md`, the harness generates them into a
  run-local `OPENCODE_CONFIG_DIR` (`.harness/opencode/<run>/`), which adds to your global config.

Structured calls (spec, plan, task graph, judges, reviewers, triage) can also go through opencode
with the `opencode:` provider. It uses a tool-less `sdlc-oracle` agent, so a whole team can run on
opencode sign-ins with no API keys in the harness's own environment:

```toml
[models]
default   = "opencode:anthropic/claude-sonnet-5-5"
evaluator = "opencode:openai/gpt-5.6"

[opencode]
enabled = true                                   # engine for coding sessions
model   = "anthropic/claude-sonnet-5-5"          # optional; else mapped from [models]
[opencode.models]                                # optional per-role overrides (provider/model)
developer = "anthropic/claude-sonnet-5-5"
architect = "anthropic/claude-opus-5-5"
```

**2. The team inside opencode.** `harness opencode init` (or `--global`) installs the role agents and
slash commands into `.opencode/`:

| Agent | Mode | Notes |
|---|---|---|
| `sdlc-lead` | primary | tech lead; delegates to the team with the task tool and runs the `harness` CLI |
| `sdlc-pm`, `sdlc-architect` | all | author OpenSpec proposals, specs, design and tasks |
| `sdlc-developer`, `sdlc-integrator` | all | implement or integrate; git writes denied |
| `sdlc-qa` | all | hands-on verification; no edits |
| `sdlc-critic` | all | pre-PR attack; proves each defect with a failing test |
| `sdlc-reviewer-{correctness,security,tests,performance,architecture}` | subagent | read-only |
| `sdlc-release` | subagent | read-only; writes release notes |
| `sdlc-oracle` | hidden | tool-less; used by the `opencode:` provider |

Commands (run with `sdlc-lead`):
- `/sdlc-propose <request>` drafts and validates an OpenSpec change with the PM and architect, then
  asks for your approval.
- `/sdlc-build <change-id>` and `/sdlc-run <request>` start the full harness pipeline in the
  background.
- `/sdlc-status` shows runs and which gates need you.
- `/sdlc-review [base]` runs the five-reviewer panel in parallel, followed by tech-lead triage.
- `/sdlc-critique [base]` has the critic try to break your branch (failing tests as proof) before
  you open a PR.
- `/sdlc-approve <run>` approves a run waiting at a gate.

A typical loop:
1. `/sdlc-propose add rate limiting`
2. Review and approve the proposal, then commit it.
3. `/sdlc-build add-rate-limiting`
4. `/sdlc-status`
5. `harness approve <run> --merge`

Notes:
- opencode sessions run on the host, even with `--workspace docker`.
- With the opencode engine, provider API keys are visible to agent sessions, because opencode
  needs them. The built-in engine strips them.
- opencode reads stdin when it isn't a TTY; the harness always closes stdin.

## Standalone opencode pipeline (no harness at run time)

To make a repository independent of the `harness` executable, generate a self-contained
pipeline once and commit it:

```bash
harness opencode init --standalone --agents-md     # run once; the repo needs nothing from the harness afterwards
git add .opencode AGENTS.md && git commit -m "Standalone SDLC pipeline for opencode"
```

| File | Purpose |
|---|---|
| `.opencode/sdlc.md` | The only configuration: base and protected branches, build/lint/test/e2e commands, limits, review panel, critic, high-risk paths, PR labels and reviewers. Generated from the repo (Makefile targets, stack) and any existing `harness.toml`; edit it directly afterwards. |
| `.opencode/skills/sdlc-*/SKILL.md` | **The procedures.** The pipeline is skill-based: what each stage does lives in a skill, so you change how the team works by editing a SKILL.md and committing it. |
| `.opencode/skills/<third-party>/` | Curated MIT skills, vendored (see below). |
| `.opencode/agents/sdlc-*.md` | The team: thin roles holding identity, permissions and which skills they may load. `sdlc-lead` orchestrates, verifies by running the commands itself, and is the only agent allowed to commit, push `sdlc/*` branches and open PRs. |
| `.opencode/commands/sdlc-*.md` | `/sdlc-grill`, `/sdlc-propose`, `/sdlc-build`, `/sdlc-fix`, `/sdlc-patch`, `/sdlc-run`, `/sdlc-status`, `/sdlc-approve`, `/sdlc-review`, `/sdlc-critique`. Each injects the settings and loads a skill. None calls `harness`. |

### Change tracks

Every change follows one of four tracks, so small changes don't pay for big-change ceremony. The
lead proposes the track with a one-line reason and you confirm it (or name it yourself). The full
rules are in the "Change tracks" section of `.opencode/sdlc.md`, where you can edit them.

| | major feature | minor feature | bug fix | patch |
|---|---|---|---|---|
| Start with | `/sdlc-grill`, `/sdlc-propose major: ...` | `/sdlc-propose minor: ...` | `/sdlc-fix ...` | `/sdlc-patch ...`, `/sdlc-patch hotfix <tag>: ...` |
| Spec | OpenSpec + design.md + ADRs | OpenSpec | existing spec | none |
| Your approval before code | yes | yes | no | no |
| Build | test-first tasks | test-first tasks | failing regression test, then smallest fix | change + full suite |
| Reviewers / critic (lean) | 4 reviewers + critic + QA | correctness + critic (code changes); major panel on high-risk paths | correctness + critic | correctness (+ security for deps); critic only if code changes |
| PR | draft | ready | ready, with before/after evidence | ready; hotfix also cherry-picked to main |
| Version bump | minor (major if breaking) | minor | patch | patch |

- **Escalation only goes up:** a "bug" where the spec is wrong or silent becomes a minor change;
  any minor or fix on a high-risk path gets the major panel and critic; a patch that changes
  behaviour becomes a fix.
- The track is recorded as the first line of `tasks.md` (`<!-- sdlc-track: major -->`), and fix or
  patch work is on `sdlc/fix-*` or `sdlc/patch-*` branches, so `/sdlc-status` and resumed sessions know it.
- Hotfixes branch from the release tag, open a PR to the release branch you name, then cherry-pick
  (`git cherry-pick -x`) into a second PR for the base branch. The lead may cherry-pick; merging is
  still denied.
- Every track: build, lint, tests and e2e must pass, tests are never weakened, and you merge.

### Enforced gates

The rules aren't only written in prompts. The `sdlc-guard` opencode plugin
(`.opencode/plugins/sdlc-guard.js`) checks every tool call and refuses the ones that skip a gate,
and the `sdlc-gates` GitHub workflow re-checks every `sdlc/*` pull request. Both use the same rules
module (`.opencode/sdlc/gates.mjs`) and the JSON block under "Enforced settings" in `.opencode/sdlc.md`.

| The guard refuses… | until… |
|---|---|
| `git commit` on an `sdlc/*` branch | build, lint and tests have passed on exactly this working tree (recorded by the guard itself when the lead runs the configured command verbatim; a piped run doesn't count), and the diff doesn't lower the bar (new skips or suppressions, deleted tests or assertions). Commits that only touch `openspec/` or docs are exempt. |
| dispatching a developer, reviewer, critic or QA agent | there is a current plan: an unchecked `Task N.M` in `tasks.md`, or for fix/patch a `todowrite` plan with open items |
| a developer dispatch or review round past the limit | a human runs `scripts/sdlc-grant.sh attempt <task>` / `rework` |
| resuming an earlier subagent session (`task_id`), or any non-`sdlc-*` agent except `explore` | never: every round and every judgement gets a fresh session |
| review or critic dispatch while an open PR's body has drifted from the branch | the body is updated |
| `gh pr create` / `gh pr edit` | e2e has passed on HEAD, every required reviewer and (if required) QA ran on the current code, the critic's `CRITIC-VERDICT` is `pass` (or a human accepted it with `scripts/sdlc-grant.sh accept-critic`), a fix has a regression test, and the body contains the exact gate block from `sdlc-gates` and no stale `HEAD:`/`Tree:` lines, unknown SHAs, `TBD`/`TODO`/"this pass" or `<placeholders>` |
| editing the pipeline itself (agents, commands, `sdlc-*` skills, `sdlc.md`, the plugin, the scripts, the workflow, `opencode.json`, the guard's records) | never: these are for humans |

- **What a change requires is computed from its diff, not from its label (option B).** The critic
  runs on every change that touches non-test code. Docs, config and dependency-only patches skip
  it. Any file matching `high_risk` *or* the built-in `sensitive` list (auth, crypto, secrets,
  migrations, `.sql`, `.proto`, OpenAPI, Terraform, k8s/helm, Dockerfiles, workflows) gets the major
  panel and the critic whatever the track. Mislabeling a change can only add scrutiny.
- `sdlc-gates`, run inside opencode, prints the gate block for HEAD and what's still missing. The
  lead pastes the block into the PR body unchanged. CI checks the block against the PR's head
  commit and recomputes the requirements from the diff.
- **Make `sdlc-gates` a required status check** in branch protection; then the gates also hold at
  merge time, outside any agent.
- `"mode": "uniform"` in the enforced settings gives every change the full loop (major panel,
  critic, QA), like oikos's dev-workflow. `"critic": "high-risk"` goes back to the cheaper policy.
- Records live in `.git/sdlc-guard/<branch>/`, outside the history. `scripts/sdlc-grant.sh status`
  shows them. `SDLC_GUARD=off opencode` switches the guard off for a session (humans only).
- Limits of the approach: the guard sees only tool calls made through opencode, and its bash
  checks match command text, so a determined workaround is possible. The CI check is the backstop
  that doesn't depend on the agent.

### Team memory

Agents learn from earlier changes through `.opencode/memory.md`, a short file reviewed like code.

- **Format:** one line per lesson: `- [2026-11-25] (fix-e2e-port) when running make e2e: port 8443 can
  still be bound by the previous run; the Makefile's wait-for-port target fixes it`.
- **Read:** at the start of every change the lead loads the `sdlc-memory` skill, reads the file, and
  passes only the relevant lines to each subagent. The file isn't loaded into every session the way
  AGENTS.md is, so cost stays flat as it grows (100 entries is roughly 3k tokens, read once per change).
- **Write:** before the PR, the lead records at most 3 lessons: what cost an extra attempt, a rework
  round, a guard refusal or a surprise. They go in the same branch and are listed in the PR body's
  **Memory** section, so a lesson enters memory only when you merge. It also fixes or retires
  entries the change proved wrong.
- **Enforced:** the guard and CI check the format, the cap (100 entries), the per-change limit (3) and
  that no entry contains a secret (tokens, keys, private keys, credentials, URLs with passwords).
  The gate block shows `Memory: +added -removed (total/limit)`.
- `--update` and `--force` never overwrite the file. Edit or prune it by hand whenever you like;
  limits are in the Memory section and the enforced settings of `.opencode/sdlc.md`.
- A lesson every session needs belongs in AGENTS.md; the lead proposes the move in the PR instead
  of adding it to memory.

### Skills

| Skill | Loaded by | What it holds |
|---|---|---|
| `sdlc-propose` | lead | major/minor request → validated, approved OpenSpec change |
| `sdlc-memory` | lead | read relevant lessons; record at most 3 per change, in the PR |
| `sdlc-fix` / `sdlc-patch` | lead | bug → regression test → fix → PR; no-behaviour change or hotfix → PR |
| `sdlc-build` | lead | task loop, verification, floor check (no skipped tests or new suppressions), rework, archive |
| `sdlc-review` / `sdlc-critique` / `sdlc-pr` | lead | review panel and triage; critic with independent re-runs; push and PR, never merge |
| `sdlc-spec-authoring` | PM, architect | OpenSpec rules; scenarios are public-interface behaviour (they become the test seams) |
| `sdlc-implement-task` | developer | test-first at the agreed seam, verify, never lower the bar, ≤15-line report |
| `sdlc-code-review` | every reviewer | scope, severities, lowered-bar checks, one-line findings |
| `sdlc-attack` | critic | prove each defect with a failing test |
| `grilling` + `domain-modeling` ([mattpocock/skills](https://github.com/mattpocock/skills)) | lead via `/sdlc-grill`; PM, architect, release | interview until every decision is settled; GLOSSARY.md and ADRs |
| `tdd`, `diagnosing-bugs`, `codebase-design`, `pr` (mattpocock/skills) | developer; tests and architecture reviewers; release | red-green in vertical slices; debugging loop ending in a regression test; deep modules; PR body with merge danger and blast radius |
| `api-and-interface-design`, `security-and-hardening`, `constraint-driven-development` ([addyosmani/agent-skills](https://github.com/addyosmani/agent-skills)) | architect and architecture reviewer; security reviewer and critic; critic | contract-first APIs; OWASP checklist; catalogue of ways a quality bar gets lowered |

- **Each agent sees only its skills.** `permission.skill` in each agent file hides the others, so a
  session pays only for the skill descriptions it can use. Skills you add yourself stay visible to all.
- **Third-party skills are vendored, unmodified, with their licences**, pinned to a commit (see
  `.opencode/skills/README.md`). Nothing is fetched at install time. Their workflow skills (spec,
  plan, implement, review, git, ship) are left out on purpose: they would compete with OpenSpec and
  the `/sdlc-*` commands. Where a vendored skill assumes a human (TDD's "confirm the seams"), the
  `sdlc-*` skill says how the pipeline answers it: the OpenSpec scenarios are the agreed seams.
- `--no-vendor-skills` installs only the `sdlc-*` skills (and drops `/sdlc-grill`).
- If the same skill is also installed elsewhere (e.g. `npx skills add` into `.agents/skills`),
  opencode loads both; `init` warns so you can remove one copy.
- **Optional first step:** `/sdlc-grill <idea>` interviews you in rounds, each question with a
  recommended answer, then hands a short brief to `/sdlc-propose` in the same session.

- **Teammates need:** opencode, git, `gh`, the project toolchain, and the `openspec` CLI (for proposals).
- **State lives in the repo:** the `sdlc/<change-id>` branch, the `tasks.md` checkboxes and the PR.
  Re-run `/sdlc-build <id>` to resume.
- **Guard rails are enforced by opencode permissions, not by prompts:**
  - only the lead commits or pushes, and only to `sdlc/*` branches;
  - `gh pr merge`, `git merge`, `git rebase`, force pushes and pushes to protected branches are denied;
  - a human merges the PR on GitHub.
- `harness.toml` isn't used in this mode. Delete it, or keep it if you also run the harness CLI.
- **Cost profiles** (`--profile`, default `lean`) set how many agent sessions a change uses:

  | | `lean` (default) | `standard` | `thorough` |
  |---|---|---|---|
  | Reviewers | correctness; + security, tests on high-risk paths | correctness, security, tests | all five |
  | Critic | every change touching non-test code; always on high-risk paths | same | every change |
  | QA agent | only scenarios no passing test covers | every change | every change |
  | Attempts per task / rework cycles | 2 / 1 | 3 / 2 | 3 / 2 |
  | Step caps (developer / critic / QA) | 30 / 18 / 10 | 40 / 30 / 15 | 40 / 30 / 15 |

  Every profile keeps the hard gates: build, lint, tests and e2e must pass, and protected branches
  are never merged. All agents report in at most 15 lines and quote only the relevant output, so
  the lead's context, which grows over a build, stays small.
- **Watching costs.** `harness cost` covers only `harness run`; it never sees the standalone
  pipeline. Use instead:
  - `opencode stats --days 7 --models --project ""`: tokens per model for this repo. With the
    default models, Sonnet is the lead, architect and critic, and Haiku is everyone else.
  - Your provider's billing page, for money. For GitHub Copilot that's
    https://github.com/settings/billing (Metered usage → Copilot), where you can set a budget
    with alerts.
- **To refresh after upgrading:** `harness opencode init --standalone --update`, then review the
  diff. It rewrites the agents, commands and skills and keeps your `.opencode/sdlc.md`, only adding
  sections a new version introduces (such as Change tracks). If you have
  edited a skill, re-apply your edit from the diff. (`--force` overwrites `sdlc.md` too.)

The difference from the harness CLI: there, the harness process enforces gates, budgets and
verification in code. In standalone mode the `sdlc-lead` agent follows the pipeline written in the
skills, with opencode's permissions as the hard limits. That keeps the repo tool-independent;
use the CLI when you want the budget controls, panels with quorum, and the harness's own checks.

## Team mode (multi-agent SDLC)

`--team` (or `[team] enabled = true`) turns the pipeline into a coordinated team of specialist
agents. It works in both native and OpenSpec modes.

```
                     ┌──────────────────────── coordinator (scheduler + tech lead) ───────────────────────┐
 product manager ─► architect ─► plan-review panel ─► task graph ─► developers ×N ─► integrator ─► QA + judge panel
 (spec/proposal)   (plan/design/   (quorum vote)      (parallel       (one git       (merges,       (vote per criterion,
                    tasks)                             waves)          worktree each) conflicts)     debate on disagreement)
                                                                                                           │
               release manager ◄── gate ◄── tech-lead triage ◄── specialist review panel ◄─────────────────┘
               (release notes)              (drops false positives)  (security · tests · performance · architecture · correctness)
```

| Role | Does | Default model (override in `[models]`) |
|---|---|---|
| `product_manager` | spec / OpenSpec proposal and delta specs | `planner` |
| `architect` | plan / design and tasks, **task dependency graph** | `planner` |
| `tech_lead` | plan-review panel, review triage, **escalations** | `plan_reviewer` |
| `developer` | parallel builders, one task per git worktree | `builder` |
| `integrator` | resolves merge conflicts on the integration branch | `builder` |
| `qa` | hands-on QA session, evaluation judge | `evaluator` |
| `<x>_reviewer` | specialist reviewers: `security`, `tests`, `performance`, `architecture`, `correctness` | `reviewer` |
| `release_manager` | release notes / PR description | `reviewer` |

How the team coordinates:

- **Parallel build.** The architect turns the tasks into a dependency graph, ordering only
  tasks that share files or outputs. Up to `max_parallel` developers then work at once, each in its
  own `git worktree` branched from the current integration head, and verify their task there.
  Finished branches merge into the run branch one at a time. The full suite must pass after each
  merge; if it doesn't, the merge is undone and the task is retried with the failure as feedback.
- **Conflicts.** The integrator agent resolves merge conflicts, keeping both sides' intent. If any
  conflict markers remain, the merge is aborted and the task is redone on the latest code.
- **Escalation.** When a task exhausts its attempts, the tech lead diagnoses the failure and chooses
  `retry` (with guidance), `split` (2–4 ordered subtasks; the parent completes when they all do), or
  `abort`.
- **Shared memory.** `blackboard.jsonl` collects decisions (the task graph, escalations, conflict
  resolutions), developer notes (`echo "HARNESS_NOTE: ..."`) and review findings. Every developer
  prompt includes a digest, plus what teammates are working on at that moment.
- **Consensus.**
  - Plan review is a panel vote: a quorum must approve, and rejecting reviewers' issues are pooled.
  - Evaluation is a judge panel. Every acceptance criterion is graded by each judge; criteria a
    judge doesn't grade count as not met.
  - If judges disagree, each sees the others' (anonymised) reasoning and may revise, for up to
    `debate_rounds` rounds. Each criterion then passes only with a quorum.
  - Panels can mix vendors: `--judges anthropic:claude-opus-5-5,openai:gpt-5.6,openai-compat:...|qwen3-coder`.
- **Specialist review + triage.** Reviewers each focus on one area, in parallel. The tech lead
  accepts or rejects each blocking finding with a reason, and only accepted findings become rework.

```bash
harness run "Add rate limiting to the public API" --team --parallel 4 \
  --reviewers security,tests,performance --judges anthropic:claude-opus-5-5,openai:gpt-5.6 \
  --quorum majority --debate-rounds 1 --openspec
```

Run artifacts add `task_graph.json`, `blackboard.jsonl`, `escalation_*.json`,
`*_panel.json` (votes and debate history), a per-reviewer `review_N.json`, and `release_notes.md`.

## OpenSpec mode

With `--openspec` (or `[openspec] enabled = true`), the planning stages are an
[OpenSpec](https://github.com/Fission-AI/OpenSpec) change instead of the harness's own spec/plan.
The resulting `openspec/changes/<id>/` folder is the same one `/opsx:propose` would produce, so
humans and other tools can read and edit it.

```
intent ─► openspec init (if needed) ─► openspec new change <id>
       ─► author artifacts in the schema's dependency order (proposal → specs → design → tasks),
          each from `openspec instructions <artifact> --json` (instruction, template, project
          context and rules from openspec/config.yaml)
       ─► openspec validate --strict  ⇄ fix agent
       ─► adversarial review of the whole change ⇄ revisions
       ─► commit proposal  [optional: pause for human approval of the proposal]
       ─► build: one agent session per unchecked `- [ ] N.M` in tasks.md → verify → tick → commit
       ─► evaluate: acceptance criteria = the delta specs' #### Scenarios
       ─► review ─► gate ─► openspec archive (deltas merged into openspec/specs) ─► merge / PR
```

- **Schema-agnostic.** Artifacts, their order, and their instructions come from the CLI
  (`status`/`instructions --json`), so custom workflow schemas work without code changes.
- **Authors stay in their lane.** Artifact-authoring agents may only write inside the change
  directory. Anything else they touch is reverted and logged.
- **No human in the loop by default.** Where OpenSpec's instructions say to "ask the user", the
  author records an assumption in the artifact instead. Use `--approve-proposal` to review the
  proposal before any code is written (`harness approve <run_id>` then continues the build).
- **Rework lands in tasks.md.** Evaluation and review findings are appended as a new numbered
  task group (`## 3. Rework: review findings (cycle 1)`), so the change's own checklist stays
  the record of the work.
- **Bring your own proposal.** `harness run --change add-2fa` implements an existing, committed
  change (for example one written with `/opsx:propose` in your editor) without re-authoring it.
- **Specs stay the source of truth.** On acceptance, `openspec archive` merges the deltas into
  `openspec/specs/` and moves the change to `openspec/changes/archive/YYYY-MM-DD-<id>/`. Both
  are committed on the run branch, so the PR or merge carries the updated specs.
- **Judges see code.** Evaluation and review diffs exclude `openspec/`. The judges get the
  scenarios as structured acceptance criteria instead.

Requires the OpenSpec CLI (`npm install -g @fission-ai/openspec`, Node ≥ 20.19; tested with
2.1.1), or set `--openspec-bin "npx -y @fission-ai/openspec"`.

```bash
harness run "Add CSV export to the reports page" --openspec --approve-proposal \
  --model anthropic:claude-sonnet-5-5 --test-command "pytest -q"
harness run --change add-csv-export            # implement an existing OpenSpec change
```

## Design principles

- **Artifacts, not chat history, carry context.** Each stage writes a validated artifact
  (`spec.json`, `plan.json`, transcripts, `evaluation_N.json`, `review_N.json`, `summary.md`) to
  `.harness/runs/<run_id>/`. Every run is resumable from `state.json`.
- **Any model, any provider.** Agents act through plain text + one ```bash block per turn
  (mini-swe-agent style), and structured stages use fenced JSON validated by Pydantic with
  automatic retry. No provider-specific tool calling or JSON mode is required. Each role can
  use a different model.
- **Verification is ground truth.** A task is committed only after its `verify` command and the
  full suite pass. In evaluation, a failing suite overrides whatever the LLM judge says. Any
  unmet acceptance criterion fails the evaluation.
- **Separate, skeptical evaluator.** An independent QA agent works through the acceptance
  criteria hands-on (its working-tree changes are discarded), then a judge model grades only on
  evidence.
- **Risk-tiered gates.** Auth, payments, migrations, infra/CI, secrets, or large diffs require
  human approval. Docs-only changes skip tests. Auto-merge is opt-in (`never` | `docs` | `low`).
- **Bounded everything.** Cost and call budgets, step limits, task attempts, rework cycles,
  and plan revisions are all configurable. A budget stop is a resumable failure.

## Install

```bash
pip install -e .            # needs Python 3.11+, pydantic, git
pip install -e '.[litellm]' # optional: 100+ providers via LiteLLM
pip install -e '.[dev]' && pytest   # 128 offline tests, no API keys needed
                                     # (OpenSpec / opencode / node tests run if those tools are installed;
                                     #  opencode tests use a local fake model server)
```

## Use

```bash
export ANTHROPIC_API_KEY=...        # or OPENAI_API_KEY, OPENAI_COMPAT_API_KEY, etc.
cd your-repo                        # must be a clean git working tree

harness run "Add a --json flag to the export command" \
  --model anthropic:claude-sonnet-5-5 \
  --evaluator-model openai:gpt-5.6 \  # an independent judge from another vendor
  --test-command "pytest -q" \
  --workspace docker --max-cost 15

harness status                       # list runs
harness status <run_id>              # show the PR-ready summary
harness resume <run_id>              # after a failure, budget stop, or crash
harness approve <run_id> [--merge]   # high-risk runs wait here
harness reject  <run_id> --reason "..."
```

Model specs: `anthropic:<model>`, `openai:<model>`, `openai-compat:<base_url>|<model>`
(vLLM, Ollama, OpenRouter, Bedrock/Vertex gateways...), `litellm:<model>`,
`opencode:<provider>/<model>` (through your opencode setup).
Roles: `planner`, `plan_reviewer`, `builder`, `evaluator`, `reviewer`.

Library use:

```python
from harness import Harness, Config
h = Harness("path/to/repo", Config(default_model="anthropic:claude-sonnet-5-5",
                                   models={"evaluator": "openai:gpt-5.6"},
                                   test_command="pytest -q", max_cost_usd=10))
state = h.start("Fix the off-by-one in pagination")
```

## Configuration

Put a `harness.toml` in the target repo (see `harness.example.toml`). CLI flags override it.

## What a run leaves behind

```
.harness/runs/20261122-091536-fix-pagination/
  intent.md  spec.md/.json  plan.md/.json  plan_review_*.json
  build/<task>-a<attempt>.jsonl      # every agent step: reply, command, exit code, output
  qa_<cycle>.jsonl  tests/*.txt  evaluation_<cycle>.md/.json  review_<cycle>.md/.json
  gate.json  summary.md              # summary.md is ready to paste as a PR description
  events.jsonl  state.json
```

The work lands on the `harness/<run_id>` branch, one commit per verified task. `.harness/` is
added to `.git/info/exclude`, so artifacts are never committed.

## Safety

- `--workspace local` (the default) runs agent commands **directly on your machine** in the repo
  directory. API keys are stripped from the agent's environment and state-changing git
  commands are refused, but this is not a sandbox. Use it only on repos and models you trust.
- `--workspace docker` runs every command in a container with the repo bind-mounted and
  **networking off by default** (`network = "none"`). Use `setup_command` to install
  dependencies; it needs `network = "bridge"` if it downloads anything.
- Nothing is pushed. Merges are local and happen only when the gate allows.

## Extending

- **New stage**: add a schema and prompt in `stages.py`, then a `_stage_<name>` method in
  `orchestrator.py` that calls `self._goto(...)`.
- **New provider**: any object with `.name` and `.complete(messages) -> Completion`.
  Pass it via `Harness(..., llms={"builder": my_llm})`.
- **New sandbox**: any object with `.root`, `.run(cmd, timeout) -> CmdResult`, `.close()`.
  Pass it via `workspace_factory=`.
- **Evaluate the harness itself**: point it at Terminal-Bench / SWE-bench Pro tasks through
  Harbor, and re-run whenever you change prompts, models, or limits.

## Known limits

- OpenSpec mode runs the `openspec` CLI on the host. Authoring agents in a Docker workspace
  can read the change files but can't call `openspec` unless the image includes it; the
  harness supplies the instructions, templates and spec list in the prompt either way.
- Without `--team`, tasks run one at a time. With `--team`, the test suite runs once per worktree
  and once after every merge, so slow suites cost more as parallelism grows.
- Resuming a team-mode run restarts tasks that were in flight. Finished tasks, attempt counts,
  splits and the task graph are kept.
- Parallel developers share one machine in `local` mode. Tests that use fixed ports or global
  state can interfere with each other; use `docker` workspaces or `max_parallel = 1` for those.
- `DockerWorkspace` is implemented but was not exercised in this build's test environment.
  The test suite covers the local workspace, the orchestration, and the HTTP provider wire formats.
- Model prices are not built in. Set `[pricing]` so cost budgets mean something. Unpriced models
  count as $0 but are still bounded by `max_calls`.
# harness
