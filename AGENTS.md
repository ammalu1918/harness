# AGENTS.md: working on sdlc-harness

Rules for any coding agent (and human) changing this repository. Read this first; deeper detail is
in `docs/ARCHITECTURE.md` and `CONTRIBUTING.md`.

## What this repo is

A Python package (`harness/`, CLI `harness`) with two products that share code:

1. **The harness CLI** (`harness run ...`): a model-agnostic SDLC state machine
   (spec → plan → build → evaluate → review → critique → gate) that drives agents itself.
2. **The standalone opencode pipeline** (`harness opencode init --standalone`): a generator that
   writes agents, commands, skills, a guard plugin, scripts and a CI workflow *into a target
   repo*, after which that repo needs only opencode, git, gh, its toolchain and the openspec CLI.

Most recent work is on product 2. Its generated files are data, not code paths of this package:
they run in someone else's repo, on someone else's machine, under opencode.

## Commands

```bash
pip install -e '.[dev]'          # Python 3.11+
pytest -q                        # whole suite, ~4 min; no API keys, no network
pytest -q tests/test_guard.py    # one file
python -m pip wheel --no-deps -w dist .   # build the wheel
```

- Tests that need a real CLI skip themselves when it is missing: opencode (`$HARNESS_OPENCODE_BIN`,
  `opencode` on PATH, or `/tmp/oc/node_modules/.bin/opencode`), openspec, node (guard rules).
  Before claiming opencode behaviour works, run those tests with the binary present.
- opencode tests talk to `FakeModel` (tests/test_opencode.py), a local OpenAI-compatible
  streaming server scripted per test. Its actions are `{"bash": cmd}`, `{"tool": name, "args": {}}`
  and `{"text": str}`.

## Invariants (do not break these)

- **Merges into protected branches are always manual.** Nothing generated may run `gh pr merge`,
  `git merge` into a protected branch, push to one, rebase or force-push. These are enforced by
  opencode permissions in `standalone._lead` and by the guard; keep both.
- **Generated standalone files never depend on the `harness` executable.** `tests/test_standalone.py`
  checks that no generated file calls `harness` (`HARNESS_CALL`). Keep it passing.
- **Gates are enforced by tools, not only described.** If you add a rule to a skill that the guard
  can check, add the check to `harness/assets/sdlc/gates.mjs` and a real-binary test in
  `tests/test_guard.py`. The guard and the CI check share that one module; never fork the logic.
- **Escalation only adds scrutiny.** Requirements are computed from the diff
  (`requirements()` in gates.mjs). A label (track) may raise them, never lower them.
- **Non-interactive git and opencode.** Git runs through `gitops` (no prompts, timeouts, unsigned
  harness commits unless configured). opencode always runs with stdin closed (`</dev/null`), or it
  hangs.
- **Cost-aware defaults.** The default models are GitHub Copilot Claude Haiku 5.5 for every role
  and Sonnet 5.5 for architect, critic and lead (`config.py`). The default standalone profile is
  `lean`. Don't add agent sessions to the default path without a reason and a setting to turn them off.
- **Vendored third-party skills stay unmodified** (`harness/vendor/skills`, MIT, pinned commits in
  `pipeline_skills.VENDORED`). Adapt them through our `sdlc-*` skills instead of editing them, and
  keep their LICENSE files.
- **Team memory is reviewed, not learned silently.** Lessons enter `.opencode/memory.md` only
  through a PR; the generator never overwrites that file; the guard checks format, caps and secrets.
- **`--update` never discards a team's settings.** `.opencode/sdlc.md` is kept; new sections are
  added by `standalone.merge_settings`. Any new settings section must merge cleanly.

## Where things live

| Change | Files |
|---|---|
| CLI flags and output | `harness/cli.py` |
| Defaults, config loading, model routing | `harness/config.py`, `harness/team.py` |
| Harness-run stages | `harness/orchestrator.py`, `stages.py`, `openspec_flow.py`, `team_flow.py`, `critic_flow.py` |
| Standalone settings (`sdlc.md`), agents, commands, profiles, tracks | `harness/standalone.py` (agent base definitions in `harness/opencode.py`) |
| Standalone skills (the procedures) and who may load them | `harness/pipeline_skills.py` |
| Guard plugin, gate rules, grant script, CI workflow | `harness/assets/` |
| Project skills drafted from a repo (`harness skills init`) | `harness/skills.py` |
| Onboarding (`init`, `doctor`) | `harness/onboarding.py` |

## Conventions

- Python 3.11, type hints, dataclasses or Pydantic models; the only runtime dependency is
  pydantic. Don't add dependencies to the package. Generated JS must run on Node 18+ and Bun with
  no packages.
- Prompts, skills and docs: plain, direct English; sentence case headings; no marketing language.
  Every agent report is capped (at most 15 lines). Skills keep their `description` short, because
  it is sent with every session of the agents that may load the skill.
- opencode frontmatter: agents need `description` and `mode`; skills need `name` (matching the
  folder, `^[a-z0-9]+(-[a-z0-9]+)*$`) and `description`. Permission maps are last-match-wins.
- Tests: behaviour over implementation; one test file per area; real CLIs where the behaviour
  depends on them. A bug fix comes with a test that failed before it.

## When you change behaviour

- Update `README.md` (user-facing), `docs/ADOPTION.md` (rollout), `docs/GATES.md` (guard rules),
  `docs/ARCHITECTURE.md` (structure) as relevant, and add an entry to `CHANGELOG.md`.
- Releases: bump the version in `pyproject.toml` and `harness/__init__.py` and the install examples
  in `README.md` and `docs/ADOPTION.md`, run the full suite, build the wheel, and check that
  `harness/assets/**` and `harness/vendor/**` are in it (`python -m zipfile -l dist/*.whl`).
- If a generated file changes, check that a repo on the previous version upgrades cleanly with
  `harness opencode init --standalone --update`.

## Don't

- Don't call the harness from generated files, or make generated files need Python or node on a
  developer's machine. CI may use node; opencode runs the plugin with Bun.
- Don't weaken a test to make it pass, or skip a real-binary test you haven't run.
- Don't commit `.harness/`, build outputs (`dist/`, `build/`, `*.egg-info`) or credentials.
