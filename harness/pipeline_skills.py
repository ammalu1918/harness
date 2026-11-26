"""Skill-based standalone pipeline: every stage procedure is an opencode skill.

The `sdlc-*` agents are thin roles (identity, permissions, hard rules). What they *do* lives in
`.opencode/skills/<name>/SKILL.md`, so a team changes its process by editing a skill, not code:

    sdlc-propose / sdlc-build / sdlc-fix / sdlc-patch                     the lead's tracks
    sdlc-review / sdlc-critique / sdlc-pr                                the lead's shared steps
    sdlc-spec-authoring                                                  PM + architect
    sdlc-implement-task                                                  developer
    sdlc-code-review                                                     review panel
    sdlc-attack                                                          critic

Plus a curated set of third-party skills (MIT), vendored in harness/vendor/skills so nothing is
fetched at install time. Only skills that add discipline the pipeline lacks are included; every
workflow skill that would compete with OpenSpec or the /sdlc-* commands (spec, plan, implement,
review, git, ship) is left out on purpose.

Each agent is shown only its own skills (opencode `permission.skill`), which keeps the skill list,
and its tokens, out of sessions that don't need it. Skills not managed here stay visible to all.
"""
from __future__ import annotations

from importlib import resources

GUARD = ("Only the `sdlc-lead` agent runs this procedure. If you are a different agent, stop and "
         "tell the user to switch to `sdlc-lead` (Tab) first.")

SETTINGS = ("Settings live in `.opencode/sdlc.md` (already in your context when a command injected "
            "them; otherwise read it first). They are the only configuration.")

# name -> (description, body). Descriptions are short: every allowed skill's description is sent
# with each session of the agents that may load it.
SDLC_SKILLS: dict[str, tuple[str, str]] = {
    "sdlc-propose": (
        "SDLC proposal phase (major and minor tracks): turn a request into a validated, approved OpenSpec change. For sdlc-lead.",
        f"""# SDLC: propose a change

{GUARD}

{SETTINGS}

1. Start from an up-to-date base branch with a clean working tree (`git status`; `git checkout <base>`;
   `git pull --ff-only`). If `openspec/` does not exist, run
   `openspec init --tools none --no-animation --scope project .`
2. **Track.** The request may start with `major:` or `minor:`. Otherwise classify it with the
   "Change tracks" rules, state the track and a one-line reason, and ask me to confirm. If it is
   really a **fix** or **patch**, say so and stop: it belongs in `/sdlc-fix` or `/sdlc-patch`.
3. **Clarify.** If this session already holds a brief from `/sdlc-grill`, use its decisions as given;
   do not re-ask them. **major** without a brief: load the `grilling` skill and grill me first (when
   it is not installed, ask your questions in numbered rounds, each with a recommended answer).
   **minor**: if the request is ambiguous in a way that changes scope, ask at most three numbered
   questions, each with your recommended answer, and wait.
4. Choose a short kebab-case change id and run `openspec new change <id>`.
5. Delegate in order, following `openspec status --change <id>` and
   `openspec instructions <artifact> --change <id>`: @sdlc-pm writes proposal.md and the delta specs;
   then @sdlc-architect writes design.md and tasks.md. Tell both the track. **major**: design.md is
   required, and one-way decisions are recorded as ADRs. **minor**: design.md only if warranted.
   Give each the request, the brief (if any) and the change id; not the whole conversation.
6. Make the first line of tasks.md `<!-- sdlc-track: <track> -->` so the build knows the track.
7. Run `openspec validate <id> --strict`; send every error back to its author.
8. Show me the track, the proposal, every scenario, the task list (and for **major** the design and
   ADRs), and any assumptions. Ask for approval and wait.
9. When I approve: `git checkout -b sdlc/<id>`, commit only `openspec/changes/<id>` (plus any
   GLOSSARY.md / docs/adr changes the authors made) with message `<id>: proposal`, and tell me to
   run `/sdlc-build <id>`.
"""),
    "sdlc-build": (
        "SDLC build phase: implement an approved OpenSpec change task by task, verify, review, open a PR. For sdlc-lead.",
        f"""# SDLC: build a change

{GUARD}

{SETTINGS} Work autonomously; stop only where a step or a limit in the settings says so.
`<id>` is the change id; `<base>` the base branch from the settings.

1. **Branch.** The working tree must be clean. If `sdlc/<id>` exists, switch to it (this resumes
   the build); otherwise create it from the up-to-date base branch.
2. **Read memory and the change.** Load `sdlc-memory` and follow its Read steps; pass relevant
   lessons in every handoff below. Then read `openspec/changes/<id>/` (proposal, design, tasks, specs). Run
   `openspec validate <id> --strict` and stop if it fails. The track is in the first line of
   tasks.md (`<!-- sdlc-track: ... -->`; **minor** if absent). Use that track's column of the
   "Change tracks" table for limits, QA, reviewers, critic and PR from here on, and escalate if a
   changed file matches a high-risk path.
3. **Implement each unchecked task in tasks.md, in order:**
   a. Delegate to @sdlc-developer, naming the task as `Task N.M` (the guard requires it): the task
      text, the change files to read, the acceptance scenarios the task proves, and the
      build/lint/test commands. One task per fresh session; a retry is a new dispatch.
   b. Verify yourself: run build, lint and tests, each exactly as written in the settings (no pipes
      or extra flags), so the guard records them. On failure, send the last ~40 relevant lines back
      to a fresh @sdlc-developer, up to the attempts limit; the guard refuses dispatches past it.
   c. Floor check: in `git diff` look for a lowered bar: deleted or newly skipped tests, removed
      assertions, new suppressions (e.g. `t.Skip`, `//nolint`, `.skip(`, `eslint-disable`,
      `@ts-ignore`, `# noqa`, `pytest.mark.skip`), or edited thresholds. Treat any the task does
      not explicitly call for as a failed attempt. The guard also refuses such commits; only a task
      that explicitly requires it may carry `SDLC-FLOOR-OK: <reason>` in the commit message.
   d. Tick the box (`- [ ]` -> `- [x]`) and commit: `git add -A && git commit -m "<id>: <N.M> <title>"`.
4. **Verify the whole change.** Run build, lint, tests and the end-to-end command. Then run
   @sdlc-qa as the track says (it may be needed only for scenarios that lack a passing test).
   Unmet scenarios or failures become rework tasks (step 7).
5. **Review.** Load the `sdlc-review` skill and follow it in build mode.
6. **Critic**, when the track or the Critic setting calls for it (run `sdlc-gates`: it lists what this
   change requires, including a critic for any change that touches non-test code): load the
   `sdlc-critique` skill and follow it in build mode.
7. **Rework.** Accepted blocking findings become tasks appended to tasks.md under
   `## N. Rework: <source> findings (cycle k)`, including the critic's failing test to keep as a
   regression test. Commit, then go back to step 3. Respect the rework-cycle limit.
8. **Archive and record.** `openspec archive <id> --yes`, then commit `<id>: archive`. Then follow the
   Record steps of `sdlc-memory`.
9. **Pull request.** Load the `sdlc-pr` skill and follow it.
10. **Report** the PR link, what was verified, and anything that needs my attention. Never merge:
    a human merges the PR on GitHub.

If the guard refuses a call (`SDLC-GUARD: ...`), do what it says or stop and report; never work
around it. Limits are raised only by the user (`scripts/sdlc-grant.sh`).

Cost: if your context is getting long after several tasks, commit, report progress, and tell me to
continue with `/sdlc-build <id>` in a new session: all state is in the branch and tasks.md.
"""),
    "sdlc-review": (
        "SDLC review: run the specialist review panel on a branch diff and triage findings as tech lead. For sdlc-lead.",
        f"""# SDLC: review panel

{GUARD}

{SETTINGS}

1. Diff: `git diff <base>...HEAD -- . ':(exclude)openspec'` (base from the settings unless given).
   Note the changed files.
2. Panel: the reviewers of the change's track ("Change tracks"; for **minor**, the "Always"
   reviewers plus the high-risk reviewers if any changed file matches a high-risk path). A minor or
   fix change on a high-risk path gets the **major** panel. Interactive mode with no known track:
   use the "Always" reviewers (+ high-risk ones). `sdlc-gates` lists the reviewers this change
   requires (sensitive paths add the major panel). Launch them IN PARALLEL, each in a fresh session
   (never pass `task_id`). Give each only: the change id (if any), the diff command, the changed
   file list, and the acceptance scenarios. Do not paste the diff itself, and never pass one
   reviewer's findings (or the critic's) to another: each judgement is independent.
3. Triage as tech lead, one line each: accept a finding only if it is real, in scope, and worth fixing
   before merge; reject false positives, duplicates and out-of-scope suggestions with a reason.

Build mode (called from `sdlc-build`): accepted blocker/major findings become rework tasks; record
the accepted and rejected findings for the PR body.

Interactive mode (`/sdlc-review`): present the accepted findings grouped by severity, then the
rejected ones with reasons. Do not change any code.
"""),
    "sdlc-critique": (
        "SDLC critic stage: have sdlc-critic attack a branch, then independently confirm each failing test. For sdlc-lead.",
        f"""# SDLC: critic

{GUARD}

{SETTINGS}

1. Delegate to a fresh @sdlc-critic: the base branch, the change id (if any), the acceptance
   scenarios, and the limit on findings from the Critic settings. Do not give it the reviewers'
   findings: it judges independently. Its report ends with a `CRITIC-VERDICT:` line, which the
   guard records; without one the critic must be dispatched again.
2. For every finding, re-run its test yourself. Drop findings whose test passes, fails for the wrong
   reason (compile error, broken fixture), or asserts behaviour the spec does not require.
3. Keep only blocking severities from the settings as must-fix; note the rest.
4. A `fail` verdict blocks the PR until a fresh critic passes after rework. If you dropped every
   blocking finding as invalid, show me why and ask me to accept them; only I can, with
   `scripts/sdlc-grant.sh accept-critic "<reason>"`.

Build mode (called from `sdlc-build`): confirmed blocking findings become rework tasks that keep the
failing test as a regression test.

Interactive mode (`/sdlc-critique`): present the confirmed findings (severity, expected vs actual,
test file, command) and ask whether to fix them. Do not fix anything yet.
"""),
    "sdlc-pr": (
        "SDLC pull request: push the sdlc branch and open or update its PR (draft when high-risk). Never merges. For sdlc-lead.",
        f"""# SDLC: pull request

{GUARD}

{SETTINGS}

1. Run `sdlc-gates`. It prints the gate block for HEAD and anything still missing (checks not run
   on HEAD, reviewers, QA, critic verdict, a regression test for a fix). Resolve every item first;
   the guard refuses `gh pr create`/`gh pr edit` until they hold, and CI re-checks them.
2. `git push -u origin <branch>` for the current `sdlc/...` branch (never any other branch; never
   force-push).
3. Delegate the body to @sdlc-release with: the change id, the diff command, the verification
   evidence (commands run and results), the review and critic outcomes, the memory entries added,
   changed or retired, and whether any changed file matches a high-risk path. It returns the title and the body as markdown.
   Tell it the track; the body states the track and the suggested version bump from the
   "Change tracks" table.
4. Put the gate block from `sdlc-gates` into the body exactly as printed. Never write HEAD/Tree
   lines, SHAs, "TBD" or placeholders by hand: the guard and CI reject a body that does not match
   the branch. Pass the body on stdin so no file is written: `--body-file - <<'EOF'` ... `EOF`.
   If a PR exists for the branch (`gh pr list --head sdlc/<id>`), update it with
   `gh pr edit <pr> --body-file -`; otherwise
   `gh pr create --base <base> --head <branch> --title "<title>" --body-file -`, adding `--draft`
   for **major** changes, and when a changed file matches a high-risk path and the settings say so,
   plus the configured labels and reviewers. `<branch>` is the current `sdlc/...` branch; `<base>` is
   the base branch unless the skill that called this one says otherwise (hotfixes).
5. After every later push (rework), run `sdlc-gates` again and update the body with `gh pr edit`,
   so the body never describes an older tree.
6. Never run `gh pr merge`, never merge locally, never push to a protected branch: a human merges
   the PR on GitHub.
"""),
    "sdlc-fix": (
        "SDLC fix track: a bug against the existing spec -> failing regression test -> smallest fix -> PR. For sdlc-lead.",
        f"""# SDLC: fix a bug

{GUARD}

{SETTINGS} Follow the **fix** column of "Change tracks". No OpenSpec change: the existing specs
(`openspec list --specs`, `openspec show <spec>`) are the reference for correct behaviour.

0. **Plan.** Write the session plan with `todowrite` (reproduce, fix, verify, review, PR) and keep it
   current; the guard refuses dispatches without a current plan.
1. **Confirm the track.** The bug must contradict behaviour a spec (or documented contract) already
   defines. If the spec is wrong or silent, stop: it is a **minor** change for `/sdlc-propose`.
   If it is urgent in production and must ship from a release, it is a **patch** hotfix.
2. **Branch.** Clean working tree; from the up-to-date base branch,
   `git checkout -b sdlc/fix-<slug>` (or switch to it if it exists: this resumes the fix). Load
   `sdlc-memory` and follow its Read steps; pass relevant lessons in every handoff.
3. **Reproduce.** Delegate to @sdlc-developer in *regression test only* mode with the bug report and
   the relevant spec scenario. Run the test yourself and confirm it fails for the right reason;
   keep the output as the "before" evidence. No failing test, no fix: after the attempts limit,
   stop and report what was tried.
4. **Fix.** Delegate to @sdlc-developer in *fix* mode. Then run build, lint, tests and end-to-end
   yourself, and do the floor check from `sdlc-build` (3c). The regression test must pass and its
   assertions must be unchanged (`git diff` on the test). Keep the output as the "after" evidence.
5. **Scope check.** If the fix needed a design change or grew beyond the bug, stop and tell me
   (escalate to **major**/**minor**). If a changed file matches a high-risk path, escalate the
   review: the **major** panel and the critic.
6. **Commit** test and fix together: `git add -A && git commit -m "fix(<slug>): <summary>"`.
7. **Review.** Load `sdlc-review` (build mode) with the panel `sdlc-gates` requires; then the critic
   via `sdlc-critique` (required for any fix that touches non-test code). Accepted blocking findings: back to step 4, within the rework limit.
8. **Record and PR.** Follow the Record steps of `sdlc-memory`, then load `sdlc-pr`; the body must
   show the regression test failing before and passing after.
9. **Report** the PR link and the evidence. Never merge.
"""),
    "sdlc-patch": (
        "SDLC patch track: no-behaviour changes (dependencies, config, security patches) and production hotfixes -> PR. For sdlc-lead.",
        f"""# SDLC: patch

{GUARD}

{SETTINGS} Follow the **patch** column of "Change tracks".

0. **Plan.** Write the session plan with `todowrite` and keep it current; the guard refuses
   dispatches without one.
1. **Confirm the track.** A patch changes no behaviour: dependency or toolchain bump, config,
   security patch, docs or typo. A **hotfix** (`hotfix <tag>: ...`) is an urgent fix that ships
   from a release. If the change alters behaviour that is not urgent, stop: use `/sdlc-fix` or
   `/sdlc-propose`.
2. **Branch.**
   - Routine: clean tree, up-to-date base branch, `git checkout -b sdlc/patch-<slug>`.
   - Hotfix: check the tag exists (`git tag --list <tag>`), then `git checkout -b sdlc/patch-<slug> <tag>`.
     Ask me which branch the PR targets (e.g. `release/x.y`) unless the request says; never target
     a protected branch with a push.
   Then load `sdlc-memory` and follow its Read steps; pass relevant lessons in every handoff.
3. **Change.** Delegate to @sdlc-developer with the exact change (for a hotfix: in bug-fix mode,
   regression test first, as in `sdlc-fix` steps 3-4). Dependency bumps: one dependency (or one
   coherent group) per patch; read its changelog for breaking changes and stop if there are any.
4. **Verify** yourself: build, lint, tests, end-to-end, and the floor check from `sdlc-build` (3c).
   Any test whose expectations had to change means behaviour changed: stop and escalate.
5. **Commit**: `git add -A && git commit -m "chore(<slug>): <summary>"` (hotfix: `fix(<slug>): ...`).
6. **Review.** Load `sdlc-review` (build mode) with the panel `sdlc-gates` requires (correctness, plus
   security for dependency or security patches). A patch that touches non-test code (a hotfix)
   also needs the critic via `sdlc-critique`. Rework limit from the patch column.
7. **Record and PR.** Follow the Record steps of `sdlc-memory` (patches rarely teach much: zero is
   fine), then load `sdlc-pr`. Hotfix: the PR targets the release branch I named. Security patches: keep
   vulnerability details out of the title and body ("Update <dependency>" is enough).
8. **Hotfix forward-port.** After the hotfix PR is open: from the up-to-date base branch,
   `git checkout -b sdlc/patch-<slug>-<base>`, `git cherry-pick -x <commit>`, run the tests, and open
   a second PR to the base branch with `sdlc-pr`. If the cherry-pick conflicts, have
   @sdlc-integrator resolve it, then verify.
9. **Report** the PR link(s). Never merge: a human merges every PR.
"""),
    "sdlc-memory": (
        "Team memory: read relevant lessons at the start of a change; record at most a few new ones before the PR. For sdlc-lead.",
        f"""# SDLC: team memory

{GUARD}

Memory is `.opencode/memory.md`: one line per lesson, under `## Entries`, in the form
`- [YYYY-MM-DD] (<change id or branch>) when <situation>: <lesson>`. Limits are in the Memory
section of the settings; the guard and CI enforce the format, the caps and "no secrets".

## Read (at the start of a change)
1. Read the file once. Pick the entries whose situation matches this change (the files, commands,
   components or failure modes involved). Ignore the rest.
2. Pass the relevant entries verbatim to each subagent, under "Lessons from memory", only those
   that concern its job (at most ~10). Never paste the whole file into a handoff.
3. Memory is advice from the past, not truth: if an entry is contradicted by what you observe,
   trust the observation and fix or retire the entry in step "Record".

## Record (after review passes, before the PR)
1. Ask: what cost this change an extra attempt, a rework round, a guard refusal, or a surprise, and
   what one line would have prevented it next time?
2. Write at most the allowed number of new entries. Each must be:
   - **specific and checkable**: names the command, path, component or setting;
   - **durable**: true beyond this change, not a one-off fluke;
   - **new**: not already in memory, AGENTS.md, a skill, or obvious from the code;
   - **safe**: no secrets, tokens, internal URLs with credentials, or personal data.
   Use today's date and this change's id (or branch) as the source.
3. Fix or delete entries this change proved wrong. If the file is at its cap, merge or retire
   stale entries first.
4. If a lesson is a rule every session needs, don't add it here: propose moving it into AGENTS.md
   in the PR body and let the human decide.
5. Commit only the memory file: `git commit -m "memory: <id>"` (docs-only commits need no test run).
   Nothing to record is a fine outcome; don't invent lessons.
6. List the added, changed and retired entries for the PR body's **Memory** section.
"""),
    "sdlc-spec-authoring": (
        "How to write OpenSpec proposals, delta specs, design.md and tasks.md for this pipeline. For sdlc-pm and sdlc-architect.",
        """# SDLC: authoring an OpenSpec change

Ground yourself first: `openspec list --specs`, `openspec show <spec>` for the specs you touch, and
`GLOSSARY.md` / `docs/adr/` if they exist. Use the glossary's terms exactly.

## Product manager (proposal.md, delta specs)
- Follow `openspec instructions <artifact> --change <id>`.
- Every requirement uses SHALL/MUST and has at least one `#### Scenario:` with `- **WHEN**` /
  `- **THEN**`. Scenarios are observable behaviour at a public interface (an HTTP call, a CLI run, an
  exported function), never internals: they become the test seams.
- Keep scope tight to what was asked; list everything else under out of scope.
- If you introduce or sharpen a domain term, load the `domain-modeling` skill (when available) and
  record it in GLOSSARY.md.

## Architect (design.md, tasks.md)
- design.md only when the change warrants it (new component, cross-cutting change, migration,
  security or performance trade-off). If the change adds or alters a public interface (endpoint,
  exported API, message format), load `api-and-interface-design`; for module boundaries and seams,
  load `codebase-design` (when available). Record hard-to-reverse decisions as ADRs via
  `domain-modeling`.
- tasks.md: `## N. <group>` headings and `- [ ] N.M <task>` items. Each task is small, ordered,
  independently verifiable, names the files it touches, and names the scenario(s) it proves (its
  test seam). Tests are written with the code, never deferred to a later task.
- Keep independent work in separate tasks that touch different files.

Only write inside `openspec/changes/<id>/`, plus `GLOSSARY.md` and `docs/adr/`. Never change source code.
"""),
    "sdlc-implement-task": (
        "How sdlc-developer implements one task: test-first at the agreed seam, verify, no lowered bar. For sdlc-developer.",
        """# SDLC: implement one task

1. Read the task, the change files you were pointed to, and the acceptance scenarios it proves.
   Read `GLOSSARY.md` if it exists and use its terms in names and tests.
2. **Seams are pre-agreed.** The scenarios named by the task (or, failing that, the public
   interface the task changes) are the agreed test seams. No human is available: do not ask for
   confirmation, and do not test internals.
3. **Test first** when the task adds or changes behaviour: load the `tdd` skill (when available) and
   work in vertical slices: write one failing test at the seam, run it and see it fail for the right
   reason, write the minimum code to pass, repeat. Pure refactors and config tasks: keep existing
   tests green instead.
4. Run the build, lint and test commands you were given. All must pass.
5. **Never lower the bar** to get green: do not delete, skip or weaken tests, strip assertions,
   add lint/type suppressions, or edit thresholds, unless the task explicitly says so.
6. **Stuck on a failure you cannot explain?** Load `diagnosing-bugs` (when available): build an
   agent-runnable red/green signal first, then hypothesise. There is no human in the loop; if you
   cannot build a signal, stop and report what you tried.
7. Stay strictly in scope: no drive-by refactors, renames or reformatting. Refactoring beyond the
   task belongs to review.

**Bug-fix mode** (the lead says "regression test only" or "fix"):
- *Regression test only*: write one test at the public seam that reproduces the bug and FAILS now
  for the right reason (an assertion, not a compile or setup error). Load `diagnosing-bugs` if you
  cannot reproduce it. Do not change product code. Report the test name, file, command and the
  failing output (last ~15 lines).
- *Fix*: make that test pass with the smallest change that addresses the root cause, keep every
  other test green, and do not edit the regression test's assertions.

Report in at most 15 lines: files changed, the test(s) you added with red -> green evidence (test
name and command), the commands you ran and their result, and any caveat for the lead.
"""),
    "sdlc-code-review": (
        "Review protocol for the sdlc-reviewer-* panel: scope, severities, lowered-bar checks, report format.",
        """# SDLC: code review protocol

- Review only the diff you are pointed to (run the command you were given), through your own focus
  area; other specialists cover the rest. Read surrounding code only as needed to judge the diff.
- Severity: **blocker** (must fix before merge: bugs, security holes, data loss, broken contract),
  **major** (should fix before merge), **minor** (worth fixing, not blocking), **nit** (optional).
- Always flag a lowered bar, whatever your focus: deleted or skipped tests, removed assertions, new
  lint/type suppressions, edited thresholds, stubs left unimplemented.
- Judge against the acceptance scenarios and the project's conventions, not personal taste. No
  speculative findings: each one names the file and line and says what goes wrong.
- At most 8 findings, most severe first. If there are none, say "No findings" and stop.

Report each finding on one line: `severity | file:line | issue | concrete suggestion`.
Do not modify anything.
"""),
    "sdlc-attack": (
        "How sdlc-critic attacks a finished change and proves each defect with a failing test. For sdlc-critic.",
        """# SDLC: attack a change

You try to break a finished change before it becomes a pull request. Do not fix anything.

1. Read the diff (`git diff <base>...HEAD -- . ':(exclude)openspec'`) and the acceptance scenarios.
2. Hunt for defects that matter: wrong results, unhandled edge cases (empty, zero, negative, null,
   unicode, huge inputs), error handling, behaviour the spec requires but the code misses,
   regressions, concurrency and resource leaks.
3. If the change handles untrusted input, authentication, sessions, secrets or external services,
   load `security-and-hardening` (when available) and check it against that.
4. Check for a lowered bar (skipped/deleted tests, stripped assertions, suppressions, edited
   thresholds); for the full catalogue, load `constraint-driven-development` and use its
   floor-guard reference only. Do not start its interview or create CONSTRAINTS.md.
5. Prove every finding with a minimal test that FAILS against the current code, in the project's
   test style, and run it to confirm it fails for the right reason (an assertion, not a broken
   test). No style comments, no speculation, no behaviour the spec does not require.

Report at most the number of findings you were given, each with: severity (blocker | major |
minor), expected vs actual, the test file, and the command that shows it failing. End with exactly
one line: `CRITIC-VERDICT: pass (0 blocking)` or `CRITIC-VERDICT: fail (<n> blocking)`, counting
blocker and major findings.
"""),
}

# Vendored third-party skills: name -> (source repo, pinned commit, licence file).
VENDORED: dict[str, tuple[str, str, str]] = {
    **{n: ("https://github.com/mattpocock/skills", "6f7f7831a625f040a8e06a0e7954826b87ce775a",
           "LICENSE-mattpocock-skills")
       for n in ("grilling", "tdd", "codebase-design", "diagnosing-bugs", "domain-modeling", "pr")},
    **{n: ("https://github.com/addyosmani/agent-skills", "e997ac5b9a74eab332d5e9793bb38a38c8cfdd74",
           "LICENSE-addyosmani-agent-skills")
       for n in ("api-and-interface-design", "constraint-driven-development", "security-and-hardening")},
}

# Which managed skills each agent may load. Anything not managed here stays visible to everyone.
AGENT_SKILLS: dict[str, list[str]] = {
    "sdlc-lead": ["sdlc-propose", "sdlc-build", "sdlc-fix", "sdlc-patch", "sdlc-review", "sdlc-critique", "sdlc-pr",
                  "sdlc-memory",
                  "grilling", "domain-modeling"],
    "sdlc-pm": ["sdlc-spec-authoring", "domain-modeling"],
    "sdlc-architect": ["sdlc-spec-authoring", "domain-modeling", "api-and-interface-design",
                       "codebase-design"],
    "sdlc-developer": ["sdlc-implement-task", "tdd", "codebase-design", "diagnosing-bugs"],
    "sdlc-integrator": ["diagnosing-bugs"],
    "sdlc-qa": [],
    "sdlc-critic": ["sdlc-attack", "security-and-hardening", "constraint-driven-development"],
    "sdlc-reviewer-correctness": ["sdlc-code-review"],
    "sdlc-reviewer-security": ["sdlc-code-review", "security-and-hardening"],
    "sdlc-reviewer-tests": ["sdlc-code-review", "tdd"],
    "sdlc-reviewer-performance": ["sdlc-code-review"],
    "sdlc-reviewer-architecture": ["sdlc-code-review", "codebase-design", "api-and-interface-design"],
    "sdlc-release": ["pr", "domain-modeling"],
}


def managed(vendored: bool = True) -> list[str]:
    return [*SDLC_SKILLS, *(VENDORED if vendored else [])]


def skills_for(agent: str, vendored: bool = True) -> list[str]:
    have = set(managed(vendored))
    return [s for s in AGENT_SKILLS.get(agent, []) if s in have]


def permission(agent: str, vendored: bool = True) -> dict[str, str]:
    """opencode `permission.skill` map: everything allowed except managed skills meant for others."""
    mine = set(skills_for(agent, vendored))
    return {"*": "allow", **{s: "deny" for s in managed(vendored) if s not in mine}}


def _vendor_root():
    return resources.files("harness.vendor")


def vendored_files() -> dict[str, str]:
    """{'skills/<name>/<file>': text} for every vendored skill, plus licence notices."""
    out: dict[str, str] = {}
    root = _vendor_root() / "skills"

    def walk(node, rel: str):
        for child in node.iterdir():
            r = f"{rel}/{child.name}"
            if child.is_dir():
                walk(child, r)
            elif child.name != "__init__.py":
                out[f"skills{r}"] = child.read_text(encoding="utf-8")
    for name in VENDORED:
        walk(root / name, f"/{name}")
        out[f"skills/{name}/LICENSE"] = (_vendor_root() / VENDORED[name][2]).read_text(encoding="utf-8")
    return out


def skill_md(name: str) -> str:
    desc, body = SDLC_SKILLS[name]
    import json
    return f"---\nname: {name}\ndescription: {json.dumps(desc)}\n---\n\n{body.strip()}\n"


def readme(vendored: bool = True) -> str:
    rows = "\n".join(f"| `{a}` | {', '.join(f'`{s}`' for s in skills_for(a, vendored)) or '(none)'} |"
                     for a in AGENT_SKILLS)
    third = ""
    if vendored:
        srcs = sorted({(v[0], v[1]) for v in VENDORED.values()})
        third = "\n## Third-party skills (MIT)\n\nVendored unmodified (minus Codex-only `agents/` files); " \
                "each folder carries its LICENSE.\n\n" + "\n".join(
                    f"- {', '.join(f'`{n}`' for n, v in VENDORED.items() if v[0] == u)}: {u} @ `{c[:12]}`"
                    for u, c in srcs) + "\n"
    return f"""# Skills

The SDLC pipeline is skill-based: the `sdlc-*` agents are thin roles, and the procedures they
follow are the `sdlc-*` skills here. To change how the team works, edit a SKILL.md and commit it.

Each agent can load only the managed skills listed for it below (`permission.skill` in its agent
file), so other agents don't spend tokens on skill descriptions they never use. Skills you add
yourself are visible to every agent.

| Agent | Skills |
|---|---|
{rows}
{third}"""


def files(vendored: bool = True) -> dict[str, str]:
    out = {f"skills/{n}/SKILL.md": skill_md(n) for n in SDLC_SKILLS}
    if vendored:
        out.update(vendored_files())
    out["skills/README.md"] = readme(vendored)
    return out
