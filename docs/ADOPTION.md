# Adopting sdlc-harness

This guide covers three things: using the harness on your own project, rolling it out to a team,
and distributing the harness itself so other teams can adopt it.

---

## 1. Install

Requires Python ≥ 3.11 and git. Optional: Node ≥ 20.19 for OpenSpec and opencode, and Docker
for isolated workspaces.

```bash
# from a wheel someone shared with you
pipx install ./sdlc_harness-0.17.0-py3-none-any.whl

# or from the team's git repository (pin a tag)
pipx install "git+https://github.com/<org>/sdlc-harness@v0.17.0"

# optional companions
npm install -g @fission-ai/openspec opencode-ai
```

`pipx` keeps the harness isolated from project virtualenvs; `pip install` works too.

## 2. Start a new project

```bash
mkdir greeter && cd greeter
harness init --commit                      # git init, harness.toml, .gitignore, first commit
export ANTHROPIC_API_KEY=...               # or configure another provider in harness.toml
harness doctor                             # preflight: tools, keys, config, clean tree
harness run "Scaffold a Python package 'greeter' with a CLI, pytest tests and a README"
```

The first run plans the scaffold, proposes the test command, builds and verifies it, and leaves a
branch `harness/<run-id>` (or merges it, depending on `[gates] auto_merge`). From then on, describe
features one at a time:

```bash
harness run "Add a --shout flag that upper-cases the greeting"
harness status                 # list runs
harness status <run-id>        # PR-ready summary
harness cost                   # what the last run cost, by role/stage/model/task
```

Tip: the first request matters. Name the language, the test framework and the layout you want, so
the planner doesn't have to guess.

## 3. Add it to an existing project

```bash
cd my-service
harness init --preset team --openspec --ci github --commit
harness doctor --run-tests     # the test suite must be green before the first run
```

`init` detects the stack (Python, Node, Go, Rust, Maven, Gradle, Makefile) and fills in the test
and setup commands. If the repo already has an `AGENTS.md`, nothing to do: every agent receives it automatically
(`harness init --agents-md` adds a short harness section to it if you want). Then draft the
project skills and review them before the first run:

```bash
harness skills init            # .opencode/skills/*/SKILL.md, drafted from this repo
harness skills list            # resolve every TODO(verify), then commit the folder
```
 Then review `harness.toml`. The settings that matter most:

| Setting | Why |
|---|---|
| `[project] test_command` | The harness only accepts work that passes it. Make it fast and reliable. |
| `[gates] extra_high_risk` | Paths that always need a human, e.g. `src/billing/*`. |
| `[pricing]` | Without prices, cost budgets count every call as $0. |
| `[workspace] kind = "docker"` | Isolates agent commands from your machine. Recommended for shared or CI use. |
| `[models]` | Strong models for architect, judges and reviewers; a cheap-to-strong `[cost] developer_ladder` for coding. |

### Presets

| | `solo` | `team` | `enterprise` |
|---|---|---|---|
| Developers | 1 | 3 in parallel (worktrees) | 3 in parallel |
| Review | 1 reviewer | 3-specialist panel + triage | 5-specialist panel + triage |
| Workspace | local | local | docker |
| Auto-merge | docs only | docs only | never |
| OpenSpec proposal approval | off | on (with `--openspec`) | on (with `--openspec`) |
| Pre-PR critic (failing-test proof) | on, ≤ 3 findings | on, ≤ 5 findings | on, ≤ 5 findings |
| Budget: session cap / soft / hard | $2 / $10 / $25 | $3 / $20 / $50 | $5 / $50 / $150 |

## 4. Roll it out to a team

1. **Commit the configuration.** `harness.toml`, `openspec/` and `.opencode/` (agents, commands and
   skills) live in the repo, so everyone and CI use the same models, gates, budgets, agents and
   skills. Treat skills like code and review changes to them in PRs. `.harness/` (run artifacts)
   is git-ignored.
2. **Pick one way in, or offer all three:**
   - **CLI:** `harness run "..."` locally.
   - **opencode:** `harness init --opencode` installs the `sdlc-lead` agent and `/sdlc-*` commands
     (`/sdlc-propose`, `/sdlc-build`, `/sdlc-status`, `/sdlc-review`).
   - **Pull requests from laptops:** `[pr] enabled = true` (or `harness run ... --pr`) pushes
     the run branch and opens the PR with `gh`, so review happens on GitHub like any other change.
   - **CI:** `harness init --ci github` adds `.github/workflows/sdlc-harness.yml`. Anyone with
     write access runs it from the Actions tab with a request or an OpenSpec change id, and it
     opens a PR (a draft when the run hit a high-risk gate). Add `ANTHROPIC_API_KEY` (and
     `OPENAI_API_KEY` if used) as repository secrets, and set `--harness-source` to where your
     team installs the harness from.
3. **Keep humans on the gates that matter.**
   - With OpenSpec, `approve_proposal = true` means agents start coding only after someone approves
     the proposal.
   - High-risk paths always stop for `harness approve`.
   - In CI, the pull request review is the final gate. Pair it with CODEOWNERS and branch
     protection.
4. **Watch cost for the first weeks.** With the standalone opencode pipeline, use
   `opencode stats --models` and your provider's billing page (`harness cost` only covers
   `harness run`); keep the default `lean` profile unless reviews start missing things. With the
   harness CLI: `harness cost` after each run; tune `[cost]` and
   `[models]`. Coding sessions are usually the largest share. The ladder and prompt caching are
   the biggest levers.
5. **Start small.** Begin with docs, tests and small features, then widen scope as trust grows.
   Every run leaves a full audit trail in `.harness/runs/<id>/`: spec, plan, transcripts,
   evaluation, review, gate decision and cost.

### Repos that should not depend on the harness

If teammates should only need opencode, generate the standalone pipeline once and commit it:
`harness opencode init --standalone --agents-md`. Settings then live in `.opencode/sdlc.md`, and
every `/sdlc-*` command runs entirely inside opencode, with git and gh used by the `sdlc-lead` agent.

The pipeline is skill-based: each stage is a `sdlc-*` skill in `.opencode/skills/`, so a team adapts
the process by editing a SKILL.md in a normal PR, the same way it changes code. After upgrading the
harness, run `harness opencode init --standalone --update` and review the diff: it refreshes the
agents, commands and skills and keeps your `.opencode/sdlc.md`.

Agree on the change tracks (major, minor, fix, patch) as a team before the first run: they decide
how much ceremony, and how many agent sessions, each change gets. They are in the "Change tracks"
section of `.opencode/sdlc.md`. `--update` adds that section to an existing `sdlc.md` and keeps
everything else you edited.

The gates are enforced, not just described: the `sdlc-guard` opencode plugin refuses tool calls
that skip a gate, and the `sdlc-gates` workflow re-checks each PR. After installing:

1. Commit `.opencode/`, `scripts/sdlc-grant.sh` and `.github/workflows/sdlc-gates.yml`.
2. In GitHub branch protection for the base branch, require the `sdlc-gates` status check.
3. Tell the team that limits and critic verdicts are overridden only by a human, with
   `scripts/sdlc-grant.sh` (attempt, rework, accept-critic), and that `SDLC_GUARD=off` is for
   emergencies.

## 5. Distribute the harness itself

So other teams can adopt it:

1. **Put it in a repository** your organisation can reach, and tag releases (`v0.17.0`). Pin the tag
   in CI (`--harness-source "git+https://github.com/<org>/sdlc-harness@v0.17.0"`).
2. **Add a license before sharing outside your organisation.** The package doesn't ship one yet;
   choosing it is your call (MIT and Apache-2.0 are common for internal tooling).
3. **Ship wheels.** `python -m build` (or `pip wheel . --no-deps -w dist`) produces
   `dist/sdlc_harness-<version>-py3-none-any.whl`. Upload it to a GitHub release, an internal
   package index (Artifactory, Nexus, CodeArtifact), or PyPI (`twine upload dist/*`) if public.
4. **Share organisation defaults.** Teams start from `harness init --preset ...`. For company-wide
   rules (models, pricing, high-risk paths), keep a reference `harness.toml` in your docs or a
   template repository and have teams copy it.
5. **Version the agent prompts.** The opencode agents and commands are generated from the
   installed harness version. After upgrading, run `harness opencode init --force` and review the
   diff like any other change.

## 6. Safety checklist

- [ ] `workspace = "docker"` for CI and shared machines (agent commands run arbitrary shell).
- [ ] Least-privilege API keys with spend limits at the provider.
- [ ] `max_cost_usd` (hard stop) and `soft_limit_usd` (pause and ask) set.
- [ ] `extra_high_risk` covers your sensitive paths; `auto_merge` is `never` or `docs` to begin with.
- [ ] `[gates] protected_branches = ["main"]` so the harness never merges into main itself.
- [ ] Branch protection and required reviews on the default branch (the server-side guarantee).
- [ ] Nothing is pushed by the harness itself. CI pushes the run branch and opens a PR.

## 7. Troubleshooting

| Symptom | Fix |
|---|---|
| `working tree has uncommitted changes` | Commit or stash; runs branch from a clean HEAD. |
| A task fails verification repeatedly | Check that `harness doctor --run-tests` is green before the run; read `.harness/runs/<id>/build/*.jsonl`. |
| Run stopped on budget | `harness approve <id> --budget <usd>` (soft gate) or `harness resume <id>` after raising `max_cost_usd`. |
| `opencode run` hangs when scripted by hand | It waits for stdin; use `</dev/null`. The harness handles this. |
| Costs show $0 | Add `[pricing]` for your models. |
| `harness init --commit` or a run seems stuck (≤ 0.7.1) | git was waiting for a commit-signing passphrase or an interactive hook. Upgrade to 0.7.2+: harness commits are unsigned and skip hooks, and git calls time out with a hint. Set `[git] sign_commits = true` only if signing never prompts. |
