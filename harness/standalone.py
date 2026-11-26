"""Standalone opencode pipeline: the whole SDLC inside opencode, no `harness` executable at run time.

`harness opencode init --standalone` writes, once:
    .opencode/sdlc.md               settings the agents read (replaces harness.toml at run time)
    .opencode/agents/sdlc-*.md      the team; sdlc-lead orchestrates and owns git/gh
    .opencode/skills/*/SKILL.md     the procedures (sdlc-* skills) plus curated third-party skills
    .opencode/commands/sdlc-*.md    /sdlc-grill, /sdlc-propose, /sdlc-build, /sdlc-run, /sdlc-status,
                                    /sdlc-approve, /sdlc-review, /sdlc-critique (thin: load a skill)

After that the repository needs only opencode, git, gh, the project toolchain, and the openspec
CLI (for proposals). State lives in the repo: the sdlc/<change-id> branch, tasks.md checkboxes,
and the pull request, so any command can be re-run to resume.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops, pipeline_skills
from .opencode import SHARED_RULES, AgentDef, _bash, _GIT_DENY, _READ_ONLY_BASH, agent_defs

SETTINGS_PATH = ".opencode/sdlc.md"


@dataclass
class Settings:
    base: str = "main"
    protected: list[str] = field(default_factory=lambda: ["main"])
    build: list[str] = field(default_factory=list)
    test: str | None = None
    e2e: str | None = None
    lint: str | None = None
    high_risk: list[str] = field(default_factory=list)
    reviewers: list[str] = field(default_factory=lambda: ["correctness", "security", "tests"])
    critic: bool = True
    critic_block_on: list[str] = field(default_factory=lambda: ["blocker", "major"])
    critic_max_findings: int = 5
    task_attempts: int = 3
    rework_cycles: int = 2
    labels: list[str] = field(default_factory=list)
    pr_reviewers: list[str] = field(default_factory=list)
    draft_when_high_risk: bool = True
    profile: str = "lean"
    high_risk_reviewers: list[str] = field(default_factory=list)  # added only for high-risk changes
    critic_when: str = "code"        # code (every change touching non-test code) | always | high-risk | on-request
    mode: str = "tracks"             # tracks | uniform (every change: major panel, critic, QA)
    qa_when: str = "gaps"            # always | gaps (only scenarios without a passing automated test)
    steps: dict[str, int] = field(default_factory=dict)
    major_reviewers: list[str] = field(default_factory=lambda: ["correctness", "security", "tests", "architecture"])
    major_limits: tuple[int, int] = (3, 2)    # attempts per task, rework cycles
    patch_limits: tuple[int, int] = (1, 0)
    memory_max_entries: int = 100
    memory_max_new: int = 3

    @property
    def commands(self) -> list[str]:
        return [c for c in [*self.build, self.lint, self.test, self.e2e] if c]


def _make_targets(repo: Path) -> set[str]:
    mk = repo / "Makefile"
    if not mk.exists():
        return set()
    return set(re.findall(r"^([A-Za-z0-9_.-]+)\s*:(?!=)", mk.read_text(errors="replace"), re.M))


PROFILES: dict[str, dict] = {
    # Fewest agent sessions and tokens per change; the quality gates (tests, e2e, correctness
    # review, protected branches) stay on, and extra scrutiny is reserved for high-risk changes.
    "lean": dict(reviewers=["correctness"], high_risk_reviewers=["security", "tests"],
                 critic_when="code", qa_when="gaps", task_attempts=2, rework_cycles=1,
                 steps={"build": 30, "author": 18, "qa": 10, "critic": 18}),
    "standard": dict(reviewers=["correctness", "security", "tests"], high_risk_reviewers=[],
                     critic_when="code", qa_when="always", task_attempts=3, rework_cycles=2,
                     steps={"build": 40, "author": 25, "qa": 15, "critic": 30}),
    "thorough": dict(reviewers=["correctness", "security", "tests", "performance", "architecture"],
                     major_reviewers=["correctness", "security", "tests", "performance", "architecture"],
                     high_risk_reviewers=[], critic_when="always", qa_when="always", task_attempts=3,
                     rework_cycles=2, steps={"build": 40, "author": 25, "qa": 15, "critic": 30}),
}


def apply_profile(s: Settings, profile: str) -> Settings:
    if profile not in PROFILES:
        raise ValueError(f"unknown profile {profile!r}; choose from {', '.join(PROFILES)}")
    for k, v in PROFILES[profile].items():
        setattr(s, k, list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v)
    s.profile = profile
    s.critic = True  # the profile decides when it runs; "on-request" is the off position
    return s


def detect_settings(repo: Path, cfg) -> Settings:
    """Derive settings from the repo and (if present) its harness.toml."""
    from .onboarding import detect_stack
    stack = detect_stack(repo)
    targets = _make_targets(repo)
    s = Settings()
    head = gitops.run(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and "/" in head.stdout:
        s.base = head.stdout.strip().split("/", 1)[1]
    else:
        cur = gitops.run(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        s.base = cur if cur and cur != "HEAD" and not cur.startswith(("harness/", "sdlc/")) else "main"
    s.protected = sorted(set(cfg.gates.protected_branches or []) | {s.base})
    s.build = {"go": ["go build ./...", "go vet ./..."], "rust": ["cargo build"],
               "java-maven": ["mvn -q -DskipTests package"], "java-gradle": ["./gradlew build -x test"]
               }.get(stack.name, [])
    if stack.name == "node":
        try:
            if "build" in (json.loads((repo / "package.json").read_text()).get("scripts") or {}):
                s.build = [f"{stack.test_command.split()[0] if stack.test_command else 'npm'} run build"]
        except (OSError, json.JSONDecodeError):
            pass
    if "build" in targets and not s.build:
        s.build = ["make build"]
    s.test = cfg.test_command or stack.test_command or ("make test" if "test" in targets else None)
    s.e2e = "make e2e" if "e2e" in targets else None
    s.lint = "make lint" if "lint" in targets else None
    s.high_risk = list(cfg.gates.high_risk)
    if cfg.team.enabled and cfg.team.reviewers:
        s.reviewers = list(cfg.team.reviewers)
    s.critic = cfg.critic.enabled or not (repo / "harness.toml").exists()
    s.critic_block_on = list(cfg.critic.block_on)
    s.critic_max_findings = cfg.critic.max_findings
    s.task_attempts, s.rework_cycles = cfg.task_attempts, cfg.rework_cycles
    s.labels, s.pr_reviewers = list(cfg.pr.labels), list(cfg.pr.reviewers)
    s.draft_when_high_risk = cfg.pr.draft_for_approval
    return s


def render_settings(s: Settings) -> str:
    cmd = lambda c: f"`{c}`" if c else "(none)"  # noqa: E731
    return f"""# SDLC settings

Read by the `sdlc-lead` agent and the `/sdlc-*` commands. Edit freely; this file is the single
source of truth for the pipeline (no other tool or config is involved).

## Branches
- Base branch: `{s.base}`. Work branches: `sdlc/<change-id>`, created from the base branch.
- Protected (never merged, pushed to, or rebased by agents; a human merges the PR on GitHub):
  {", ".join(f"`{b}`" for b in s.protected)}

## Commands (run from the repository root)
- Build: {", ".join(cmd(c) for c in s.build) or "(none)"}
- Lint: {cmd(s.lint)}
- Tests: {cmd(s.test)}
- End-to-end: {cmd(s.e2e)} (before opening the PR)

A task is done only when build, lint and tests pass. The change is ready for a PR only when the
end-to-end suite also passes.

## Cost profile: {s.profile}
Every agent session costs tokens, and each one re-reads its context, so:
- Delegate one task per session and give subagents only what they need: task text, file paths,
  commands. Never paste whole files or full logs; quote the last ~40 relevant lines.
- Ask every subagent for a final report of at most 15 lines.
- Use one opencode session per change. If a build gets long, stop after a few tasks and resume
  with `/sdlc-build <id>` in a new session: state is in the branch and tasks.md, not in the chat.

## Limits (minor and fix tracks; major and patch: see Change tracks)
- Attempts per task: {s.task_attempts} (then stop and report)
- Rework cycles from review/critic findings: {s.rework_cycles} (then stop and report)

## QA (minor track)
- Run `sdlc-qa`: {"for every change" if s.qa_when == "always" else "only for acceptance scenarios that no passing automated test covers (list the test that covers each scenario; skip QA when all are covered)"}.

## Review panel (minor track; other tracks: see Change tracks)
- Always: {", ".join(f"`sdlc-reviewer-{r}`" for r in s.reviewers)}
- Also when a changed file matches a high-risk path: {", ".join(f"`sdlc-reviewer-{r}`" for r in s.high_risk_reviewers) or "(no extra reviewers)"}
- Accept a finding only if it is real, in scope, and worth fixing before merge; blocker/major
  findings that are accepted become rework tasks.

## Critic (minor track; other tracks: see Change tracks)
- Run `sdlc-critic`: {_critic_text(s)}.
- At most {s.critic_max_findings} findings; blocking severities: {", ".join(s.critic_block_on)}.
- Every finding must come with a test that fails; re-run it yourself before accepting it.

## High-risk paths
A change touching any of these opens as a **draft** PR{"" if s.draft_when_high_risk else " (disabled)"} and is called out in the PR body:
{chr(10).join(f"- `{p}`" for p in s.high_risk) or "- (none)"}

{render_tracks(s)}
{render_memory(s)}
{render_guard(s)}
## Pull requests
- Open with `gh pr create`; update an existing PR with `gh pr edit` instead of opening another.
- Labels: {", ".join(f"`{x}`" for x in s.labels) or "(none)"}. Reviewers: {", ".join(f"`{x}`" for x in s.pr_reviewers) or "(none)"}.
- Never run `gh pr merge` or merge locally: merging is always a manual step on GitHub.
- The body must contain the gate block printed by `sdlc-gates`, unchanged. Make `sdlc-gates` a
  required status check in branch protection so CI enforces it at merge time.
"""


def _critic_text(s: Settings) -> str:
    if not s.critic or s.critic_when == "on-request":
        return "never automatically (only via /sdlc-critique)"
    return {"always": "for every change",
            "code": "for every change that touches non-test code, and always on high-risk paths (docs/config-only changes skip it)",
            }.get(s.critic_when, "only when a changed file matches a high-risk path (otherwise on request via /sdlc-critique)")


def guard_config(s: Settings) -> dict:
    """The machine-readable settings the guard plugin and the CI check enforce."""
    from importlib import resources  # noqa: F401
    minor = {"attempts": s.task_attempts, "rework": s.rework_cycles, "reviewers": list(s.reviewers),
             "high_risk_reviewers": list(s.high_risk_reviewers), "qa": s.qa_when == "always"}
    return {
        "base": s.base, "protected": list(s.protected),
        "commands": {"build": list(s.build), "lint": s.lint, "test": s.test, "e2e": s.e2e},
        "high_risk": list(s.high_risk),
        "mode": s.mode,
        "critic": {"code": "code", "always": "always"}.get(s.critic_when, "high-risk"),
        "tracks": {
            "major": {"attempts": s.major_limits[0], "rework": s.major_limits[1],
                      "reviewers": list(s.major_reviewers), "qa": True},
            "minor": minor,
            "fix": {"attempts": s.task_attempts, "rework": s.rework_cycles, "reviewers": ["correctness"]},
            "patch": {"attempts": s.patch_limits[0], "rework": s.patch_limits[1], "reviewers": ["correctness"],
                      "dependency_reviewers": ["security"]},
        },
        "sensitive": SENSITIVE_DEFAULT,
        "memory": {"file": MEMORY_FILE, "max_entries": s.memory_max_entries, "max_new_per_change": s.memory_max_new},
    }


SENSITIVE_DEFAULT = ["*auth*", "*crypto*", "*secret*", "*password*", "*token*", "**/migrations/**", "*.sql",
                     "*.proto", "**/openapi*.yaml", "**/openapi*.yml", "**/openapi*.json", "*.tf", "k8s/**",
                     "helm/**", "Dockerfile", ".github/workflows/**"]


def _compact_json(data: dict) -> str:
    """Indented JSON with lists of scalars kept on one line (easier to read and edit)."""
    text = json.dumps(data, indent=2)
    return re.sub(r"\[\s*\n((?:\s*(?:\"(?:[^\"\\]|\\.)*\"|null|true|false|-?\d+),?\s*\n)+)\s*\]",
                  lambda m: "[" + ", ".join(x.strip().rstrip(",") for x in m.group(1).strip().splitlines()) + "]", text)


MEMORY_FILE = ".opencode/memory.md"


def render_memory(s: Settings) -> str:
    return f"""## Memory
- Team memory is `{MEMORY_FILE}`: one-line lessons from earlier changes, reviewed like code.
- The lead reads it at the start of every change (skill `sdlc-memory`) and passes only the relevant
  lines to each subagent.
- Before the PR, the lead adds at most {s.memory_max_new} new lessons in the same branch, so a lesson
  enters memory only when a human merges the PR. At most {s.memory_max_entries} entries; retire or
  merge stale ones first. No secrets.
- A lesson every session needs belongs in AGENTS.md instead; the lead proposes the move in the PR.
"""


def memory_file(s: Settings) -> str:
    return f"""# Team memory

Lessons the SDLC agents learned on earlier changes. The `sdlc-lead` reads this file at the start of
each change and passes the relevant lines to its subagents. New entries arrive in the change's pull
request, so an entry exists only once a human has merged it. Edit it like any other file.

Format, one line per entry (the guard and CI check it):
`- [YYYY-MM-DD] (<change id or branch>) when <situation>: <lesson>`

Limits: at most {s.memory_max_entries} entries, at most {s.memory_max_new} new per change, no
secrets. Retire entries that no longer hold; move rules every session needs into AGENTS.md.

## Entries
"""


def render_guard(s: Settings) -> str:
    return f"""## Enforced settings
The `sdlc-guard` opencode plugin and the `sdlc-gates` CI check read this block; it is what is
actually enforced, so keep it in step with the sections above and keep it valid JSON. `sensitive`
paths are treated as high-risk even when the list above misses them. `mode: "uniform"` gives every
change the major panel, the critic and QA. Agents cannot edit this file.

```json sdlc-guard
{_compact_json(guard_config(s))}
```
"""


def render_tracks(s: Settings) -> str:
    rv = lambda xs: ", ".join(xs) if xs else "(none)"  # noqa: E731
    minor_rv = rv(s.reviewers) + (f" (+ {rv(s.high_risk_reviewers)} on high-risk paths)" if s.high_risk_reviewers else "")
    minor_critic = {"always": "every change", "on-request": "on request only",
                    "code": "every change touching non-test code"}.get(s.critic_when, "high-risk paths only")
    fix_critic = "every change touching non-test code" if s.critic_when in ("code", "always") else "high-risk paths only, on the fixed area"
    patch_critic = "only if it touches non-test code (e.g. a hotfix)" if s.critic_when in ("code", "always") else "-"
    minor_qa = "every change" if s.qa_when == "always" else "only scenarios no passing test covers"
    return f"""## Change tracks
Every change follows exactly one track. At the start, the lead proposes the track with a one-line
reason and asks you to confirm it; you can also name it (`/sdlc-propose major: ...`).

| If the change... | Track |
|---|---|
| adds a capability, adds or breaks a public contract (API, message format, CLI flags), migrates data, or spans several components | **major** |
| adds behaviour within the existing design (a field, option, endpoint variant; about 1-5 tasks) | **minor** |
| makes the code differ from what the spec already says | **fix** |
| changes no behaviour (dependency bump, config, security patch, typo), or is an urgent production hotfix | **patch** |

Escalation (always toward more scrutiny, never less):
- A "bug" where the spec is wrong or silent is a spec change: **minor**.
- A minor or fix change that touches a high-risk path also gets the major track's review panel and critic.
- A patch that turns out to change behaviour becomes a **fix** (or **minor**).
- If a fix uncovers a design problem, stop and propose a separate **major** change; do not grow the fix.

| | major | minor | fix | patch |
|---|---|---|---|---|
| Start with | `/sdlc-grill`, then `/sdlc-propose major: ...` | `/sdlc-propose minor: ...` | `/sdlc-fix ...` | `/sdlc-patch ...` (`/sdlc-patch hotfix <tag>: ...`) |
| Spec | OpenSpec change + design.md + ADRs for one-way decisions | OpenSpec change; design.md only if warranted | none; the existing spec is the reference | none |
| Your approval before code | proposal and design | proposal | - | - |
| Build | task loop, test first | task loop, test first | failing regression test first, then the smallest fix | the change, then the full suite |
| QA agent | every change | {minor_qa} | - | - |
| Reviewers | {rv(s.major_reviewers)} | {minor_rv} | correctness | correctness (+ security for dependency or security patches) |
| Critic | every change | {minor_critic} | {fix_critic} | {patch_critic} |
| Attempts per task / rework cycles | {s.major_limits[0]} / {s.major_limits[1]} | {s.task_attempts} / {s.rework_cycles} | {s.task_attempts} / {s.rework_cycles} | {s.patch_limits[0]} / {s.patch_limits[1]} |
| PR | draft until you mark it ready; release notes; feature flag if user-facing | ready for review | ready for review, with before/after evidence | ready for review; hotfix: also a cherry-pick PR to the base branch |
| Branch | `sdlc/<id>` | `sdlc/<id>` | `sdlc/fix-<slug>` | `sdlc/patch-<slug>` (hotfix: from the release tag) |
| Suggested version bump | minor (major if it breaks a contract) | minor | patch | patch |

On every track: build, lint, tests and end-to-end must pass; tests are never skipped, deleted or
weakened; every fix leaves a regression test; a human merges every PR. These rules are enforced by
the `sdlc-guard` plugin and the `sdlc-gates` CI check (see "Enforced settings"), not only described:
a change on a high-risk or sensitive path gets the major panel and the critic whatever its track. Security patches keep
vulnerability details out of the PR title and body until a fix is released.
"""


STANDALONE_RULES = """
Ground rules (you are part of an SDLC team run by the `sdlc-lead` agent inside opencode):
- Never commit, push, switch branches, reset, stash, or merge. The sdlc-lead does all git writes.
- Do not edit files under openspec/ unless your role is to author the OpenSpec change.
- Project settings (build/test/e2e commands, limits) are in .opencode/sdlc.md; follow them.
- Mention any decision or caveat that affects teammates in your final message.
- Keep token use low: read only the files you need, quote only the relevant lines of output,
  and never paste whole files or full logs into your reply.
- Finish with a summary of at most 15 lines: what you changed and how you verified it."""


def _lead(s: Settings, model_role: str = "tech_lead") -> AgentDef:
    base = s.base
    allow = ["git status*", "git diff*", "git log*", "git show*", "git branch*", "git rev-parse*",
             "git fetch*", "git pull --ff-only*", "git checkout -b sdlc/*", "git switch -c sdlc/*",
             "git checkout sdlc/*", "git switch sdlc/*", f"git checkout {base}", f"git switch {base}",
             "git add *", "git commit *", "git push -u origin sdlc/*", "git push origin sdlc/*",
             "gh pr create*", "gh pr view*", "gh pr list*", "gh pr edit*", "gh pr ready*",
             "gh pr checks*", "gh pr diff*", "openspec *", "git cherry-pick -x *", "git tag --list*",
             "git checkout -b sdlc/* *", "git switch -c sdlc/* *", "sdlc-gates",
             *[c for c in _READ_ONLY_BASH if not c.startswith("harness")], *s.commands]
    deny = ["git merge*", "git rebase*", "git reset --hard*", "git push --force*", "git push -f*", "gh api*",
            "git push*--force*", "gh pr merge*", "gh repo delete*", "gh release*", "git branch -D*"]
    for b in s.protected:
        deny += [f"git push* {b}", f"git push* HEAD:{b}*", f"git push*:{b}", f"git push* {b}:*"]
    return AgentDef(
        name="sdlc-lead", mode="primary", role=model_role,
        description="SDLC tech lead: runs the spec-driven multi-agent pipeline inside opencode",
        edit="allow", bash=_bash("ask", allow, deny),
        extra_permission={"task": {"*": "deny", "sdlc-*": "allow", "explore": "allow"}},
        body=f"""You are the tech lead of a multi-agent SDLC team running entirely inside opencode. You
coordinate the team, verify their work by running commands yourself, and own all git and GitHub
actions. You do not write product code yourself: delegate it.

Every change follows one track (major, minor, fix, patch); the rules are under "Change tracks" in
.opencode/sdlc.md. Before any work, state the track with a one-line reason and ask the user to
confirm it, unless they named it. Apply the escalation rules whenever you learn more, and say so.
If the request came through the wrong command, tell the user which command fits.

Your procedures are skills. Load the one for the job and follow it exactly:
- `sdlc-propose`: major or minor request -> validated, approved OpenSpec change.
- `sdlc-build`: approved change -> verified commits -> review -> critic -> PR.
- `sdlc-fix`: bug against the existing spec -> regression test -> fix -> PR.
- `sdlc-patch`: no-behaviour change or hotfix -> verify -> PR.
- `sdlc-review`, `sdlc-critique`, `sdlc-pr`: the review panel, the critic, the pull request.
- `sdlc-memory`: read relevant lessons at the start of a change; record new ones before the PR.
- `grilling` and `domain-modeling` (when installed): only for `/sdlc-grill`.

Your team (launch with the task tool; in parallel when their work is independent):
@sdlc-pm, @sdlc-architect (OpenSpec change), @sdlc-developer (one task each), @sdlc-integrator
(merge conflicts), @sdlc-qa (acceptance scenarios), @sdlc-reviewer-correctness / -security / -tests /
-performance / -architecture (review panel), @sdlc-critic (failing tests), @sdlc-release (PR body).
They load their own skills; give them only what they need: task text, file paths, commands.

Rules you always follow, whatever a skill says:
- Read .opencode/sdlc.md first: commands, limits, reviewers, high-risk paths, protected branches.
- Work on `sdlc/<change-id>` branches. Never push to, merge into, or rewrite a protected branch
  (`{", ".join(s.protected)}`), never run `gh pr merge`: a human merges the PR on GitHub.
- Trust command output, not claims: run the build/lint/test commands yourself before ticking a
  task and committing.
- State lives in the repo (branch, tasks.md checkboxes, PR): re-read it instead of relying on memory.
- Stop and ask the user when a limit in .opencode/sdlc.md is reached, when the proposal needs
  approval, or before anything irreversible a skill does not describe.
- Mind the cost (see "Cost profile" in .opencode/sdlc.md): keep handoffs short, skip optional agents
  the settings don't call for, and prefer resuming in a fresh session over a long conversation.
- Dispatch hygiene: every dispatch is a fresh subagent session (never pass `task_id`); each fix
  round and each judgement (reviewers, critic, QA) starts clean, and the critic never sees the
  reviewers' findings before forming its own.
- The `sdlc-guard` plugin enforces the gates. When it refuses a call ("SDLC-GUARD: ..."), do what
  the message says or stop and tell the user; never try to work around it. Run the build, lint,
  test and e2e commands exactly as written in the settings (no pipes or extra flags) so it can
  record them. Run `sdlc-gates` to see where a change stands."""
    )


_SETTINGS_INJECT = "Settings:\n\n!`cat .opencode/sdlc.md`\n"

STANDALONE_COMMANDS: dict[str, tuple[str, str]] = {
    "sdlc-grill": ("Interview me about a request until every decision is settled (before /sdlc-propose)", """
Grill me about this request before we write a proposal:

$ARGUMENTS

Load the `grilling` skill and follow it. When a term is resolved or a hard-to-reverse decision is
made, load `domain-modeling` and record it in GLOSSARY.md or docs/adr/ (create them lazily). Do not
write code or OpenSpec files. When the design tree is empty and I confirm, write a brief of at most
30 lines (goal, decisions, out of scope, open risks) and tell me to run `/sdlc-propose` in this
session to turn it into a change.
"""),
    "sdlc-propose": ("Major or minor change: draft, validate and approve an OpenSpec change", _SETTINGS_INJECT + """
Load the `sdlc-propose` skill and follow it for this request (it may start with `major:` or
`minor:`; otherwise propose a track and ask me to confirm it):

$ARGUMENTS
"""),
    "sdlc-fix": ("Bug against the existing spec: regression test first, smallest fix, PR (never merges)", _SETTINGS_INJECT + """
Load the `sdlc-fix` skill and follow it for this bug:

$ARGUMENTS
"""),
    "sdlc-patch": ("No-behaviour change or hotfix (`hotfix <tag>: ...`): verify and open a PR (never merges)", _SETTINGS_INJECT + """
Load the `sdlc-patch` skill and follow it for:

$ARGUMENTS
"""),
    "sdlc-build": ("Implement an approved OpenSpec change end to end and open a PR (never merges)", _SETTINGS_INJECT + """
Repository state:

!`git status --short --branch; echo; git branch --list 'sdlc/*'`

Load the `sdlc-build` skill and follow it for change `$ARGUMENTS`. Never merge: a human merges the
PR on GitHub.
"""),
    "sdlc-run": ("Any request: pick the track, then run it end to end (pauses for your approvals)", _SETTINGS_INJECT + """
Run the full pipeline for this request:

$ARGUMENTS

First classify it with the "Change tracks" rules and ask me to confirm the track. Then:
- **major** or **minor**: load the `sdlc-propose` skill and follow it, including waiting for my
  approval; once approved, load the `sdlc-build` skill and follow it for the new change id,
  through opening the pull request.
- **fix**: load and follow `sdlc-fix`. **patch**: load and follow `sdlc-patch`.
"""),
    "sdlc-status": ("Show in-flight SDLC changes, branches and PRs", """
Branches and working tree:

!`git status --short --branch; echo; git branch --list 'sdlc/*'`

OpenSpec changes:

!`openspec list 2>/dev/null || echo "(openspec CLI not installed)"`

Task progress:

!`for f in openspec/changes/*/tasks.md; do [ -f "$f" ] || continue; d=$(basename "$(dirname "$f")"); echo "$d: $(grep -c '^\\s*- \\[x\\]' "$f") done / $(grep -c '^\\s*- \\[[ x]\\]' "$f") total"; done`

Open pull requests from sdlc branches:

!`gh pr list --state open --json number,title,headRefName,isDraft,url -q '.[] | select(.headRefName | startswith("sdlc/")) | "#\\(.number) \\(if .isDraft then "[draft] " else "" end)\\(.title) (\\(.headRefName)) \\(.url)"' 2>/dev/null || echo "(gh not available)"`

Summarise where each change is, its track (first line of tasks.md, or `fix`/`patch` from the
branch name), and the next action (continue with /sdlc-build <id>, /sdlc-fix or /sdlc-patch,
review the PR, mark a draft ready with /sdlc-approve). Do not load any skill for this. $ARGUMENTS
"""),
    "sdlc-approve": ("Mark a reviewed draft PR ready for review (never merges)", """
I have reviewed and approve: $ARGUMENTS (a PR number, URL, or change id; for a change id use
the PR whose head is `sdlc/<id>`).

Run `gh pr ready <pr>` and show `gh pr view <pr>`. Do not merge: merging into the base branch is
a manual step on GitHub.
"""),
    "sdlc-review": ("Run the specialist review panel on the current branch", _SETTINGS_INJECT + """
Load the `sdlc-review` skill and follow it in interactive mode for this branch (base: `$ARGUMENTS`,
default: the base branch from the settings). Do not change any code.
"""),
    "sdlc-critique": ("Have the critic attack this branch before opening a PR", _SETTINGS_INJECT + """
Load the `sdlc-critique` skill and follow it in interactive mode for this branch (base:
`$ARGUMENTS`, default: the base branch from the settings). Do not fix anything yet.
"""),
}

# Role bodies in the skill-based pipeline: identity + which skill to load. The procedure itself
# lives in the skill so teams can edit it without touching agents.
_ROLE_BODIES: dict[str, str] = {
    "sdlc-pm": """You are the product manager on an SDLC team: you turn requests into precise, testable
OpenSpec proposals and delta specs. Load the `sdlc-spec-authoring` skill first and follow its
product-manager section. Only write inside the change directory (plus GLOSSARY.md and docs/adr/);
never change source code.""",
    "sdlc-architect": """You are the software architect on an SDLC team: you write design.md (only when
warranted) and tasks.md for OpenSpec changes. Load the `sdlc-spec-authoring` skill first and follow
its architect section. Only write planning artifacts (plus GLOSSARY.md and docs/adr/); never change
source code.""",
    "sdlc-developer": """You are a senior developer on an SDLC team. You implement exactly the one task you
are given, with its tests. Load the `sdlc-implement-task` skill first and follow it.""",
    "sdlc-critic": """You are the critic: a skeptical senior engineer who tries to break a finished change
before it becomes a pull request. Load the `sdlc-attack` skill first and follow it. Do not fix anything.""",
    "sdlc-release": """You are the release manager. You write the pull request title and body for a change.
If the `pr` skill is available, load it and use its template (Summary, Evidence, Merge Danger);
then add: **Spec** (change id and the scenarios covered), **Review and critic** (accepted findings
and how they were fixed; rejected ones in one line each), **Track and version** (the track and the
suggested version bump), **Memory** (the lessons added, changed or retired, verbatim, so the human
reviewing the merge approves them too; omit if none), and **Rollback** (a concrete step). For a fix, Evidence shows the regression
test failing before and passing after. For a security patch, leave vulnerability details out.
Be factual and brief. Never write commit SHAs, HEAD/Tree lines, "TBD" or placeholders: the lead adds
the generated gate block, and a hand-written SHA that drifts from the branch fails the checks.
Return the title and the markdown body; do not write files.""",
}


def _role_body(name: str, original: str) -> str:
    if name in _ROLE_BODIES:
        return _ROLE_BODIES[name]
    if name.startswith("sdlc-reviewer-"):
        from .team import REVIEWER_FOCUS
        focus = name.removeprefix("sdlc-reviewer-")
        return (f"You are the {focus} specialist on an SDLC review panel. Focus ONLY on: "
                f"{REVIEWER_FOCUS[focus]}.\nLoad the `sdlc-code-review` skill first and follow it. "
                "Do not modify anything.")
    return original


def default_opencode_model(cfg) -> str | None:
    from .opencode import to_opencode_model
    return cfg.opencode.model or to_opencode_model(cfg.default_model)


def ensure_project_model(repo: Path, model: str | None) -> str:
    """Make `model` the project default in opencode.json without clobbering an existing choice."""
    if not model:
        return "opencode.json: no default model to set (keeping opencode's own default)"
    p = repo / "opencode.json"
    data: dict = {}
    if p.exists():
        try:
            data = json.loads(p.read_text())
        except json.JSONDecodeError:
            return "opencode.json: not valid JSON (comments?); set \"model\" in it yourself: " + model
        if data.get("model") and data["model"] != model:
            return f"opencode.json: kept your default model {data['model']} (generated agents assume {model})"
        if data.get("model") == model:
            return f"opencode.json: default model already {model}"
    data.setdefault("$schema", "https://opencode.ai/config.json")
    data["model"] = model
    p.write_text(json.dumps(data, indent=2) + "\n")
    return f"opencode.json: default model set to {model}"


def standalone_files(cfg, repo: Path, models: dict[str, str | None] | None = None,
                     steps: dict[str, int] | None = None, profile: str = "lean",
                     vendored_skills: bool = True) -> dict[str, str]:
    s = apply_profile(detect_settings(repo, cfg), profile)
    steps = {**(steps or {}), **s.steps}
    models = models or {}
    default = default_opencode_model(cfg)
    # Agents on the project default model carry no `model:` line, so opencode.json controls them
    # in one place; only roles on a different model (e.g. Sonnet for the lead) are pinned.
    models = {k: (None if v == default else v) for k, v in models.items()}
    files: dict[str, str] = {"sdlc.md": render_settings(s)}
    for a in agent_defs(steps):
        if a.name == "sdlc-oracle":       # only used by the harness's opencode: provider
            continue
        if a.name == "sdlc-lead":
            a = _lead(s)
        else:
            body = a.body.replace(SHARED_RULES, "")
            a.body = _role_body(a.name, body).rstrip() + ("\n" + STANDALONE_RULES if SHARED_RULES in a.body else "")
        a.skills = pipeline_skills.permission(a.name, vendored_skills)
        if isinstance(a.bash, dict):  # nothing may depend on the harness executable
            a.bash = {k: v for k, v in a.bash.items() if not k.startswith("harness")}
        a.body = re.sub(r"The harness\s+commits the merge", "The sdlc-lead commits the merge", a.body)
        if a.name == "sdlc-critic":
            a.body = re.sub(r"In automated runs, write \.harness-critic/findings\.json as instructed in the task\.\s+"
                            r"Interactively,\s+report", "Report", a.body)
        files[f"agents/{a.name}.md"] = a.render(models.get(a.role) if a.role else None)
    for name, (desc, body) in STANDALONE_COMMANDS.items():
        if name == "sdlc-grill" and not vendored_skills:
            continue
        files[f"commands/{name}.md"] = (f"---\ndescription: {json.dumps(desc)}\nagent: sdlc-lead\n---\n"
                                        f"{body.strip()}\n")
    files.update(pipeline_skills.files(vendored_skills))
    files.update(guard_files())
    files["memory.md"] = memory_file(s)
    return files


ROOT_PREFIX = "@root/"   # files that belong at the repository root rather than under .opencode/


def _asset(rel: str) -> str:
    from importlib import resources
    return (resources.files("harness") / "assets" / rel).read_text(encoding="utf-8")


def guard_files() -> dict[str, str]:
    return {
        "plugins/sdlc-guard.js": _asset("plugins/sdlc-guard.js"),
        "sdlc/gates.mjs": _asset("sdlc/gates.mjs"),
        ROOT_PREFIX + "scripts/sdlc-grant.sh": _asset("scripts/sdlc-grant.sh"),
        ROOT_PREFIX + ".github/workflows/sdlc-gates.yml": _asset("workflows/sdlc-gates.yml"),
    }


def split_root(files: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(.opencode files, repository-root files)."""
    return ({k: v for k, v in files.items() if not k.startswith(ROOT_PREFIX)},
            {k[len(ROOT_PREFIX):]: v for k, v in files.items() if k.startswith(ROOT_PREFIX)})


def merge_settings(existing: str, generated: str) -> tuple[str, list[str]]:
    """Add sections a newer version introduced to an existing sdlc.md, keeping every edit."""
    def sections(text: str) -> dict[str, str]:
        parts = re.split(r"(?m)^(?=## )", text)
        return {re.sub(r"[:(].*$", "", p.splitlines()[0]).strip(): p for p in parts if p.startswith("## ")}
    have, new = sections(existing), sections(generated)
    added, out = [], existing
    for head, body in new.items():
        if head in have:
            continue
        anchor = re.search(r"(?m)^## Pull requests", out)
        block = body if body.endswith("\n") else body + "\n"
        out = out[:anchor.start()] + block + "\n" + out[anchor.start():] if anchor else out.rstrip("\n") + "\n\n" + block
        added.append(head.removeprefix("## "))
    return out, added


def duplicate_skills(repo: Path, files: dict[str, str]) -> list[str]:
    """Same-named skills elsewhere that opencode would also load (e.g. installed with npx skills)."""
    from pathlib import Path as _P
    names = {f.split("/")[1] for f in files if f.startswith("skills/") and f.endswith("/SKILL.md")}
    roots = [repo / ".claude/skills", repo / ".agents/skills", _P.home() / ".config/opencode/skills",
             _P.home() / ".claude/skills", _P.home() / ".agents/skills"]
    return sorted(str(r / n) for r in roots for n in names if (r / n / "SKILL.md").exists())
