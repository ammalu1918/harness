# Architecture

sdlc-harness has two products built from one package:

- **The harness CLI** runs the SDLC itself: a Python process drives agents through a resumable
  state machine and enforces gates, budgets and verification in code.
- **The standalone opencode pipeline** is generated into a target repository. It then runs
  entirely inside opencode, with no harness process at run time. Skills hold its procedures,
  opencode permissions and a guard plugin enforce it, and a CI check backs it up.

```
harness/
  cli.py                 entry point (run, resume, approve, reject, status, cost, pr, init, doctor,
                         skills, opencode init)
  config.py  team.py     configuration (defaults <- harness.toml <- CLI) and role/model routing
  orchestrator.py        the state machine (Harness), mixing in the stage modules below
  stages.py              stage schemas, prompts and markdown renderers
  openspec_flow.py       OpenSpec proposal / apply / archive stages
  team_flow.py           team mode: architect task graph, parallel builders in worktrees, panels
  critic_flow.py         pre-PR critic stage
  consensus.py           panels, quorum voting, debate
  agent.py               bash-only executor loop (one ```bash block per turn)
  llm.py  structured.py  providers; JSON output validated with Pydantic, with retry
  budget.py              usage/cost metering, session caps
  gates.py  pr.py        risk-tiered merge gates, protected branches; push + gh PRs
  gitops.py  workspace.py  non-interactive git; local and docker workspaces
  blackboard.py          append-only team notes (HARNESS_NOTE)
  skills.py              project skills drafted from a repo; AGENTS.md section
  onboarding.py          harness init / doctor
  opencode.py            opencode engine, agent definitions (AgentDef), run_opencode
  standalone.py          standalone generator: settings, profiles, tracks, lead, commands
  pipeline_skills.py     the sdlc-* skills, vendored skill map, per-agent skill permissions
  assets/                files copied verbatim into target repos (guard, gates, scripts, CI)
  vendor/skills/         curated third-party skills (MIT, unmodified)
```

## 1. The harness CLI

### State machine

`Harness` (orchestrator.py) persists a `RunState` to `.harness/runs/<id>/state.json` after every
step, so every run can be resumed (`harness resume`). Stages:

```
spec -> plan -> build -> evaluate -> review -> critique -> gate
           ^       ^         |           |          |
           |       +---------+-----------+----------+   rework (bounded by rework_cycles)
     propose (OpenSpec mode, waits for approval)
```

- **Artifacts carry context, not chat.** Each stage writes a validated artifact (spec, plan,
  transcripts, evaluation, review, gate, summary) and the next stage reads that.
- **Verification is ground truth.** A task commits only after its verify command and the suite
  pass. A failing suite overrides any judge.
- **Gates** (gates.py): risk tier from the diff (auth, payments, migrations, infra, secrets, size);
  high-risk runs stop at `awaiting_approval`. Protected branches are never merged into; with PR
  mode the run ends with a pull request (pr.py).
- **Engines:** the built-in bash loop (agent.py) or opencode (`engine = "opencode"`), where each
  role runs as an opencode agent through `run_opencode`.
- **Team mode** (team_flow.py): the architect produces a task graph; builders run in parallel git
  worktrees; an integrator resolves conflicts; evaluation and review run as panels (consensus.py).
- **Cost** (budget.py): per-role models, model ladder, prompt caching, session caps, soft and hard
  budgets. Budget stops are resumable failures.

## 2. The standalone pipeline

### What `harness opencode init --standalone` writes

```
<repo>/
  .opencode/
    sdlc.md                     settings: prose for agents + a JSON block the guard enforces
    memory.md                   team memory: one-line lessons, added through PRs (never regenerated)
    agents/sdlc-*.md            thin roles: identity, permissions, allowed skills
    commands/sdlc-*.md          thin entry points: inject settings, load a skill
    skills/sdlc-*/SKILL.md      the procedures (propose, build, fix, patch, review, critique, pr, ...)
    skills/<vendored>/          curated third-party skills, with LICENSE
    skills/README.md            which agent may load which skill
    plugins/sdlc-guard.js       the guard (loaded by opencode automatically)
    sdlc/gates.mjs              gate rules, shared by the guard and CI
  scripts/sdlc-grant.sh         human-only overrides (limits, critic acceptance)
  .github/workflows/sdlc-gates.yml   CI check on sdlc/* pull requests
  opencode.json                 project default model (not overwritten if already set)
  AGENTS.md                     optional SDLC section (--agents-md)
```

`standalone_files()` returns `{relative path: content}`. Paths prefixed `@root/` go to the
repository root, everything else under `.opencode/`. `--update` rewrites everything except
`sdlc.md`, to which `merge_settings()` only adds sections a newer version introduced.

### Layers

| Layer | Holds | Enforced by |
|---|---|---|
| Settings (`sdlc.md`) | commands, branches, limits, panels, tracks, high-risk paths | the JSON block, read by gates.mjs |
| Agents | who may do what: bash allow/deny, edit, `permission.skill`, `permission.task` | opencode permissions |
| Skills | how each stage is done | the agents' instructions |
| Guard plugin | evidence and gates on every tool call | `tool.execute.before/after` hooks |
| CI check | the same gates, from the PR's diff and body | a required GitHub status check |

The design rule: anything that can be checked mechanically moves from the skill layer into the
guard, and from there into CI. Skills keep only judgement.

### Agents and skills

`opencode.agent_defs()` defines the base roles. `standalone.py` replaces the lead (`_lead`) and
swaps role bodies for thin ones (`_ROLE_BODIES`) that point at a skill. `pipeline_skills.AGENT_SKILLS`
maps each agent to the managed skills it may load. `permission()` turns that into an opencode
`permission.skill` map: managed skills meant for other agents are denied, so they are not listed
(and not paid for) in that agent's sessions. Skills a team adds are visible to all.

### Tracks and requirements

Every change follows one track: **major**, **minor**, **fix** or **patch** (`render_tracks`). The
track is recorded as the first line of `tasks.md` (`<!-- sdlc-track: major -->`) or in the branch
name (`sdlc/fix-*`, `sdlc/patch-*`). What a change must pass through is computed by
`requirements()` in gates.mjs from the track **and the diff**: sensitive or high-risk paths add the
major panel and the critic; any non-test code change adds the critic (option B, `"critic": "code"`);
a fix without a test change is a problem. Labels can only add scrutiny.

### Memory

`.opencode/memory.md` holds one-line lessons (`- [date] (source) when <situation>: <lesson>`). The
lead reads it at the start of a change (`sdlc-memory` skill) and forwards only relevant lines; it
records new lessons in the change's branch before the PR, so humans approve them when merging.
`memoryCheck()` in gates.mjs enforces the format, the caps and a secret scan at commit, at the PR
gate and in CI. The generator never overwrites an existing memory file.

### The guard

`plugins/sdlc-guard.js` wraps `Guard` from `sdlc/gates.mjs`:

- **before** a tool call: refuse edits to pipeline files; refuse `git commit` unless the configured
  commands passed on this exact working tree (content fingerprint: a git tree id built from a
  temporary index) and the diff doesn't lower the bar; refuse dispatches without a current plan,
  past attempt or review-round limits, resuming a session (`task_id`), or to non-`sdlc-*` agents;
  refuse `gh pr create/edit` unless every requirement holds and the body carries the current gate
  block and passes the lint. `sdlc-gates` is a pseudo-command the guard rewrites into a print of
  the gate block.
- **after** a tool call: record evidence (a configured command run verbatim with exit 0), reviewer
  / QA / critic runs at HEAD, and the critic's `CRITIC-VERDICT` line.

Records live in `.git/sdlc-guard/<branch>/` (outside history). Human overrides append to `grants`
and `critic-accepted` in the same folder via `scripts/sdlc-grant.sh`, which agents cannot run.

### CI

`.github/workflows/sdlc-gates.yml` runs `node .opencode/sdlc/gates.mjs ci` on pull requests from
`sdlc/*` branches. It recomputes requirements from the PR diff, checks the gate block in the body
against the head commit, re-runs the floor check and the body lint. It cannot see agent sessions,
so it trusts the gate block for "reviewer X ran", but it can't be satisfied by a block that is
stale, malformed or missing required reviewers or a passing (or human-accepted) critic verdict.

## Extending

- **New harness stage:** schema and prompt in `stages.py`, `_stage_<name>` in a flow module, wire it
  with `self._goto`.
- **New standalone stage or rule:** write the procedure as an `sdlc-*` skill in
  `pipeline_skills.SDLC_SKILLS`, give it to agents in `AGENT_SKILLS`, add a thin command in
  `STANDALONE_COMMANDS`. If any part is mechanically checkable, put the check in gates.mjs.
- **New gate:** add it to `Guard.before`/`prGate` and to `ci()` in gates.mjs, with a real-binary
  test in `tests/test_guard.py` and a row in `docs/GATES.md`.
- **New vendored skill:** copy it unmodified into `harness/vendor/skills/<name>`, add the source and
  commit to `VENDORED` and the licence file, and map it in `AGENT_SKILLS`.
