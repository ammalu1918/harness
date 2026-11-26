# Enforced gates: reference and troubleshooting

In the standalone pipeline, the `sdlc-guard` opencode plugin refuses tool calls that skip a gate,
and the `sdlc-gates` GitHub workflow re-checks every pull request from an `sdlc/*` branch. Both read
the JSON block under "Enforced settings" in `.opencode/sdlc.md` and share one rules module,
`.opencode/sdlc/gates.mjs`.

## Setup

1. Commit `.opencode/`, `scripts/sdlc-grant.sh` and `.github/workflows/sdlc-gates.yml`.
2. GitHub → Settings → Branches → the rule for your base branch → **Require status checks to pass**
   → add `sdlc-gates`. Without this the CI check reports but doesn't block merging.
3. Check the `commands` in the JSON block: they must be exactly the commands the lead runs. The guard
   records a run only when the command matches verbatim (an optional trailing `2>&1` is allowed).

## What a change requires

Computed from the track and the diff (`node .opencode/sdlc/gates.mjs requirements` prints it):

| Condition | Adds |
|---|---|
| track major, or `"mode": "uniform"` | the major panel, critic and QA |
| track minor | the minor reviewers; `high_risk_reviewers` on high-risk paths |
| track patch with dependency files changed | `dependency_reviewers` (security) |
| any file matching `high_risk` or `sensitive` | the major panel and the critic, whatever the track |
| any non-test code changed (`"critic": "code"`, the default) | the critic |
| track fix (or patch) changing code without a test change | a problem: no PR until a test is added |

Inside opencode, `sdlc-gates` prints the gate block for HEAD and lists what is still missing.

## Refusals and what to do

Every refusal starts with `SDLC-GUARD:`. The agent is told to follow it or stop; these are the fixes.

| Message (abridged) | Why | Fix |
|---|---|---|
| `commit blocked: these commands have not passed on the current working tree` | no recorded passing run of build/lint/test on exactly these files | run each listed command verbatim (no pipes, no extra flags); then commit. Any edit after a run needs a new run. |
| `commit blocked: the change lowers the quality bar` | new skip/suppression, or a deleted test or assertion | remove it; if the task genuinely requires it, the commit message carries `SDLC-FLOOR-OK: <reason>` (shown in the gate block and flagged in CI) |
| `no current plan` | fix/patch dispatch without an open `todowrite` plan | write the plan with todowrite |
| `name the task in the developer prompt as Task N.M` / `is not an unchecked task` | developer dispatch not tied to an open task in tasks.md | name an unchecked task |
| `attempt limit reached for <task>` | the track's attempts are used up | a human decides: `scripts/sdlc-grant.sh attempt <task>` |
| `rework limit reached` | too many review rounds | a human decides: `scripts/sdlc-grant.sh rework` |
| `dispatch hygiene: ... do not pass task_id` | an attempt to resume an earlier subagent session | dispatch fresh |
| `only the sdlc-* agents (and explore) may be dispatched` | work handed to a general-purpose agent | use the sdlc-* agent for the job |
| `the open PR's body has drifted from the branch` | stale HEAD/Tree lines, unknown SHAs or placeholders in the open PR | run `sdlc-gates`, update the body with `gh pr edit` |
| `PR blocked: ...` | a requirement is missing (checks on HEAD, reviewer, QA, critic, regression test) or the body is wrong | do what each line says; paste the `sdlc-gates` block unchanged |
| `the critic's verdict is fail` | blocking findings | rework them; or, if they are invalid, a human accepts: `scripts/sdlc-grant.sh accept-critic "<reason>"` |
| `... is protected: agents cannot change the SDLC pipeline` | an agent tried to edit settings, agents, skills, plugin, scripts, workflow or records | a human edits the file |
| `commit blocked: team memory` / memory lines in `PR blocked` | a memory entry is malformed, the change adds more than the per-change limit, the file is over its cap, or an entry contains a secret | fix the entry to `- [YYYY-MM-DD] (<source>) when <situation>: <lesson>`, keep the best lessons only, retire stale ones, remove the secret |
| `the sdlc-guard settings block ... is not valid JSON` | the JSON block in sdlc.md is broken | fix the JSON by hand |

## Human overrides

Run in a terminal, on the `sdlc/*` branch concerned. Agents are refused if they try.

```bash
scripts/sdlc-grant.sh status                       # what the guard has recorded
scripts/sdlc-grant.sh attempt 2.1                  # one more developer attempt (task id, regression, fix, patch)
scripts/sdlc-grant.sh rework                       # one more review round
scripts/sdlc-grant.sh accept-critic "false positive: X is validated upstream"
SDLC_GUARD=off opencode                            # emergency: guard off for this session (CI still checks)
```

Records live in `.git/sdlc-guard/<branch>/` and never enter the history. Deleting the folder
resets the counts for that branch.

## CI failures

The `sdlc-gates` job prints the requirements it computed, then each problem:

- `no sdlc gate block`: the PR body is missing the block. Have the lead run `sdlc-gates` and
  `gh pr edit`.
- `gate block is for <sha>, but the PR head is <sha>`: commits were pushed after the body was
  written. Same fix.
- `required reviewer X is missing`: the diff needs more scrutiny than the block shows, e.g. a
  sensitive file. Run the review again with the panel `sdlc-gates` lists.
- `a passing (or human-accepted) critic verdict is required`: run the critic, or accept its
  findings with `scripts/sdlc-grant.sh accept-critic` and regenerate the block.
- `the change lowers the quality bar`: as for the commit refusal above.
- `gate block says Memory: ..., the branch has ...`: memory changed after the block was made; run
  `sdlc-gates` and update the body. Memory problems (format, limits, secrets) are reported as for the
  commit refusal above.

## Limits

The guard sees only tool calls made through opencode, and its bash checks match command text, so
a determined workaround (an unusual shell construction, a change made outside opencode) is
possible. That is why the CI check is a required status check: it depends on no agent. It trusts
the gate block for which reviewers ran, but rejects a block that is stale, malformed, or short of
what the diff requires.
