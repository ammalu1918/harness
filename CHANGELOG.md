# Changelog

All notable changes. Versions follow semantic versioning; the standalone pipeline's generated files
are part of the interface (upgrade them with `harness opencode init --standalone --update`).

## Unreleased

## 0.17.0

Team memory.

- `.opencode/memory.md`: one-line lessons (`- [date] (source) when <situation>: <lesson>`), never
  overwritten by `--update` or `--force`.
- `sdlc-memory` skill for the lead: read relevant lessons at the start of a change and forward only
  those; record at most 3 new lessons in the branch before the PR, and fix or retire wrong ones.
  The PR body lists them under **Memory**, so they're approved when the PR is merged.
- Enforced by the guard and CI: entry format, at most 100 entries, at most 3 new per change, no
  secrets. The gate block gains a `Memory:` line. `--update` adds the Memory section to an older
  `sdlc.md`; its JSON block keeps working and uses the default limits unless you add a `"memory"` key.
- Repository documentation: `AGENTS.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `docs/ARCHITECTURE.md`,
  `docs/GATES.md`.

## 0.16.0

Enforced gates for the standalone pipeline.

- **`sdlc-guard` opencode plugin** (`.opencode/plugins/sdlc-guard.js`) refuses tool calls that skip a
  gate:
  - commits without passing build/lint/test on the exact working tree, or with a lowered bar;
  - dispatches without a current plan, past attempt or review-round limits, resuming a session, or
    to non-`sdlc-*` agents;
  - PRs without e2e on HEAD, the required reviewers/QA/critic, a passing critic verdict, the current
    gate block and a clean body;
  - edits to the pipeline's own files.
- **`sdlc-gates` CI workflow** re-checks every `sdlc/*` PR from its diff and body. Make it a required
  status check.
- **Shared rules module** `.opencode/sdlc/gates.mjs`, used by both, with an "Enforced settings" JSON
  block in `sdlc.md`.
- **PR body lint:** stale `HEAD:`/`Tree:` lines, unknown SHAs, `TBD`/`TODO`/"this pass",
  `<placeholders>`.
- **Option B critic policy:** the critic runs on every change that touches non-test code. Sensitive
  paths (auth, crypto, migrations, `.proto`, OpenAPI, Terraform, k8s/helm, Dockerfiles, workflows)
  get the major panel and the critic whatever the track. `"mode": "uniform"` runs the full loop on
  every change.
- **Dispatch hygiene** is a named, enforced rule: a fresh subagent session per round and judgement.
- **Human-only overrides:** `scripts/sdlc-grant.sh` (attempt, rework, accept-critic, status).
- The critic ends its report with a `CRITIC-VERDICT:` line. Developer dispatches name `Task N.M`.
  Fix and patch work starts with a `todowrite` plan.

## 0.15.0

Change tracks.

- Four tracks: **major**, **minor**, **fix**, **patch**, with classification and escalation rules in
  a "Change tracks" section of `sdlc.md`. The lead proposes a track and asks you to confirm it.
- New `sdlc-fix` (failing regression test first, then the smallest fix) and `sdlc-patch` (no-behaviour
  changes; hotfixes from a release tag with a cherry-pick PR to the base branch) skills and commands.
- `/sdlc-propose major|minor: ...`; major requires grilling, design.md and ADRs, and opens a draft PR.
- `--update` adds new settings sections to an existing `sdlc.md`, keeping your edits.

## 0.14.0

Skill-based standalone pipeline.

- Every stage procedure is an `sdlc-*` skill; agents and commands are thin wrappers that load them.
- Nine curated third-party skills vendored unmodified with their MIT licences: from
  mattpocock/skills (`grilling`, `tdd`, `codebase-design`, `diagnosing-bugs`, `domain-modeling`,
  `pr`) and addyosmani/agent-skills (`api-and-interface-design`, `constraint-driven-development`,
  `security-and-hardening`).
- Per-agent `permission.skill`: each agent sees only its own skills.
- `/sdlc-grill`; a floor check in the build; `--update` and `--no-vendor-skills`; a warning for
  duplicate skill installs.
- The lean profile's step caps rose to allow for skill loads (developer 30, critic 18, author 18).

## 0.13.0 and earlier

The harness and the first standalone pipeline, built incrementally:

- **Harness CLI:**
  - model-agnostic state machine (spec → plan → build → evaluate → review → critique → gate),
    resumable runs;
  - bash-only executor; structured output validated with Pydantic.
- **Integrations and modes:**
  - OpenSpec mode;
  - team mode (parallel builders in worktrees, integrator, specialist review panel, quorum and
    debate);
  - opencode as engine and as an interactive team.
- **Cost:** per-role models, ladder, prompt caching, session caps, soft and hard budgets, incremental
  re-review.
- **Delivery:** pre-PR critic; project skills; PR creation and push; protected branches with manual
  merges; AGENTS.md handling; `harness init` / `doctor`.
- **Standalone opencode pipeline** (no harness at run time), with lean, standard and thorough cost
  profiles.
- **Default models:** GitHub Copilot Claude Haiku 5.5, and Sonnet 5.5 for architect, critic and lead.
