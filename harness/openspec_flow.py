"""OpenSpec-driven stages, mixed into ``Harness``.

    propose  ── openspec init (if needed) + `openspec new change`
             ── author each artifact in the schema's dependency order, following the
                CLI's own instructions/templates/context/rules (proposal → specs → design → tasks)
             ── `openspec validate --strict` with an agent fix loop
             ── adversarial review of the whole change, with revisions
             ── commit artifacts; optional human approval of the proposal
    build    ── one agent session per unchecked tasks.md checkbox; verify; tick; commit
    evaluate ── acceptance criteria = the delta specs' scenarios
    review / gate  (shared with native mode)
    finish   ── `openspec archive` merges deltas into openspec/specs, then merge / PR
    rework   ── findings become a new numbered task group appended to tasks.md
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import gitops, stages
from .agent import BUILDER_SYSTEM, DONE_MARKER, ExecutorAgent
from .openspec import ApplyTask, OpenSpec, OpenSpecError

AUTHOR_SYSTEM = f"""You are a staff engineer writing OpenSpec planning artifacts for a change, working inside a
git repository (the current directory). You act ONLY by running shell commands.

Rules for every response:
- Think briefly, then give EXACTLY ONE ```bash fenced block. Each block runs in a fresh,
  non-interactive bash shell from the repo root.
- Read the code as much as you need to ground the artifacts in reality (grep, sed -n, head).
- Write files with heredocs (cat <<'EOF' > path). ONLY create or edit files inside the change
  directory you are given. Never modify source code, tests, or other OpenSpec files; such
  edits are reverted automatically.
- No human is available to answer questions. Where the instructions say to ask the user,
  make a reasonable, conservative assumption and record it in the artifact instead.
- When the artifact is written, or you have decided that an optional artifact is not
  warranted for this change, respond with a block containing only:
```bash
echo {DONE_MARKER}
```"""


def _rel(repo: Path, p: str | Path) -> str:
    try:
        return str(Path(p).resolve().relative_to(repo))
    except ValueError:
        return str(p)


def _section(md: str, name: str) -> str:
    m = re.search(rf"^##\s+{re.escape(name)}\s*$(.*?)(?=^##\s|\Z)", md, re.M | re.S)
    return re.sub(r"<!--.*?-->", "", m.group(1), flags=re.S).strip() if m else ""


class OpenSpecStages:
    """Mixin: expects the attributes and helpers defined on ``Harness``."""

    # ------------------------------------------------------------ helpers
    def _os(self) -> OpenSpec:
        return OpenSpec(self.repo, self.cfg.openspec_bin)

    def _change_rel(self) -> str:
        return f"openspec/changes/{self.state.change_id}"

    def _guard_paths(self, allowed_prefix: str, label: str) -> None:
        """Revert any working-tree change outside ``allowed_prefix``."""
        out = gitops.git(self.repo, "status", "--porcelain", "--untracked-files=all")
        reverted = []
        for line in out.splitlines():
            code, path = line[:2], line[3:].strip().strip('"')
            if " -> " in path:
                path = path.split(" -> ", 1)[1]
            if path.startswith(allowed_prefix.rstrip("/") + "/"):
                continue
            if code == "??":
                target = self.repo / path
                shutil.rmtree(target) if target.is_dir() else target.unlink(missing_ok=True)
            else:
                gitops.git(self.repo, "checkout", "HEAD", "--", path, check=False)
            reverted.append(path)
        if reverted:
            self._event("reverted_outside_writes", session=label, paths=reverted)

    def _author(self, label: str, prompt: str, role: str = "planner") -> None:
        (self.run_dir / "propose").mkdir(exist_ok=True)
        agent = self._make_agent(self._meter(role), self.ws, AUTHOR_SYSTEM,
                              self.cfg.author_max_steps, self.cfg.command_timeout)
        res = agent.run(prompt + self._skills(role, session=True),
                        self.run_dir / "propose" / f"{label}.jsonl")
        self._guard_paths(self._change_rel(), label)
        self._event("author", session=label, agent=res.status, steps=res.steps)

    def _change_text(self, limit: int = 60_000) -> str:
        root = self.repo / self._change_rel()
        parts = []
        for p in sorted(root.rglob("*.md")):
            if p.name == "README.md":
                continue
            parts.append(f"=== {p.relative_to(root)} ===\n{p.read_text(errors='replace')}")
        return "\n\n".join(parts)[:limit]

    def _existing_specs(self, os_: OpenSpec) -> str:
        try:
            specs = os_.list_specs()
        except OpenSpecError:
            return "(could not list specs)"
        if not specs:
            return "(none yet: this project has no main specs)"
        return "\n".join(f"- `{s['id']}` ({s.get('requirementCount', '?')} requirements) at "
                         f"openspec/specs/{s['id']}/spec.md" for s in specs)

    # ------------------------------------------------------------ propose
    def _stage_propose(self) -> None:
        st, os_ = self.state, self._os()
        if not os_.is_initialized():
            if not self.cfg.openspec_init:
                self._fail("openspec/ not found and openspec_init is disabled")
            os_.init()
            gitops.commit_all(self.repo, f"openspec: init ({os_.version()})")
            self._event("openspec_init")
        preexisting = os_.change_exists(st.change_id)
        if not preexisting:
            os_.new_change(st.change_id, st.intent.strip().splitlines()[0][:200])
            self._event("change_created", change=st.change_id)
        info = os_.apply_info(st.change_id) if preexisting else {}
        if preexisting and info.get("state") != "blocked" and info.get("tasks"):
            # Authored elsewhere (e.g. /opsx:propose) and ready to apply: implement it as-is.
            self._event("using_existing_change", change=st.change_id, tasks=len(info["tasks"]))
        else:
            self._author_artifacts(os_)
        self._validate_change(os_)
        for rev in range(self.cfg.plan_revisions):
            text = self._change_text()
            review = self._plan_review(lambda m: stages.review_change(m, st.intent, text),
                                       f"plan_review_{rev}")
            self._write(f"plan_review_{rev}.json", stages.dump(review))
            self._event("plan_review", revision=rev, approved=review.approved, issues=len(review.issues))
            if review.approved:
                break
            issues = "\n".join(f"- {i}" for i in review.issues)
            self._author(f"revise_{rev}", role=self._role("architect", "planner"), prompt=(
                f"# Revise OpenSpec change `{st.change_id}` (directory `{self._change_rel()}/`)\n\n"
                f"# Original request\n{st.intent}\n\n# Reviewer issues (address every one)\n{issues}\n\n"
                "Edit the existing artifacts in place. Keep the delta-spec format "
                "(## ADDED|MODIFIED|REMOVED|RENAMED Requirements, ### Requirement:, #### Scenario: with "
                "- **WHEN** / - **THEN**) and the tasks.md checkbox format (- [ ] N.M ...)."))
            self._validate_change(os_)
        info = os_.apply_info(st.change_id)
        if info.get("state") == "blocked" or not info.get("tasks"):
            self._fail(f"change is not ready to apply (state={info.get('state')}, "
                       f"missing={info.get('missingPrerequisites')}, tasks={len(info.get('tasks', []))})")
        sha = gitops.commit_all(self.repo, f"openspec({st.change_id}): propose\n\n{st.intent[:500]}")
        self._derive_spec(os_)
        if not self.cfg.test_command:
            st.test_command = stages.detect_test_command(self._meter("planner"), self._context())
        else:
            st.test_command = self.cfg.test_command
        self._write("plan.md", self._change_text())
        self._event("proposed", change=st.change_id, tasks=len(info["tasks"]),
                    commit=(sha or "")[:8], test_command=st.test_command)
        st.stage = "build"
        if self.cfg.approve_proposal:
            st.status, st.pending_gate = "awaiting_approval", "proposal"
            self._event("awaiting_approval", gate="proposal")
        else:
            self._event("enter")

    def _author_artifacts(self, os_: OpenSpec) -> None:
        st = self.state
        attempts: dict[str, int] = {}
        files = "\n".join(gitops.tracked_files(self.repo, 250))
        specs = self._existing_specs(os_)
        while True:
            status = os_.status(st.change_id)
            required = set(status.get("applyRequires", []))
            pending = [a for a in status["artifacts"] if a["status"] != "done"
                       and attempts.get(a["id"], 0) < (self.cfg.task_attempts if a["id"] in required else 1)]
            if not pending:
                missing = [a["id"] for a in status["artifacts"]
                           if a["status"] != "done" and a["id"] in required]
                if missing:
                    self._fail(f"required OpenSpec artifacts not produced: {missing}")
                return
            art = pending[0]
            attempts[art["id"]] = attempts.get(art["id"], 0) + 1
            ins = os_.instructions(art["id"], st.change_id)
            deps = "\n".join(
                f"- {d['id']} ({'written' if d.get('done') else 'not written / skipped'}): "
                f"{self._change_rel()}/{d.get('path', '')}" for d in ins.get("dependencies", [])) or "- (none)"
            prompt = (
                f"# Request\n{st.intent}\n\n"
                f"# Write OpenSpec artifact `{art['id']}`: {ins.get('description', '')}\n"
                f"Change directory: `{self._change_rel()}/`\n"
                f"Output path: `{_rel(self.repo, ins.get('resolvedOutputPath', ''))}`\n\n"
                f"## Instructions (from OpenSpec, schema `{ins.get('schemaName')}`)\n{ins.get('instruction', '')}\n\n"
                f"## Template\n```markdown\n{ins.get('template', '')}\n```\n")
            if ins.get("context"):
                prompt += f"\n## Project context (openspec/config.yaml)\n{ins['context']}\n"
            if ins.get("rules"):
                prompt += "\n## Project rules for this artifact\n" + "\n".join(f"- {r}" for r in ins["rules"]) + "\n"
            prompt += (f"\n## Artifacts this one builds on (read them first)\n{deps}\n\n"
                       f"## Existing main specs\n{specs}\n\n## Repository files\n```\n{files}\n```\n")
            if attempts[art["id"]] > 1:
                prompt += f"\nNOTE: a previous attempt did not produce `{art['id']}`, which is REQUIRED. Write it now.\n"
            role = self._role("product_manager" if art["id"] in ("proposal", "specs") else "architect",
                              "planner")
            self._author(f"{art['id']}-a{attempts[art['id']]}", prompt, role)

    def _validate_change(self, os_: OpenSpec) -> None:
        st = self.state
        for attempt in range(self.cfg.validate_fix_attempts + 1):
            v = os_.validate(st.change_id)
            self._write("validation.json", json.dumps(v.__dict__, indent=2))
            self._event("validate", valid=v.valid, errors=len(v.errors), warnings=len(v.warnings))
            if v.valid:
                return
            if attempt == self.cfg.validate_fix_attempts:
                break
            self._author(f"fix_validation_{attempt}", role=self._role("architect", "planner"), prompt=(
                f"# Fix OpenSpec validation errors in change `{st.change_id}` "
                f"(directory `{self._change_rel()}/`)\n\n"
                f"`openspec validate {st.change_id} --strict` reported:\n```\n{v.report()}\n```\n\n"
                "Fix every ERROR (and warnings where sensible) by editing the change's files. "
                "Delta specs need: '## ADDED|MODIFIED|REMOVED|RENAMED Requirements', "
                "'### Requirement: <name>' with SHALL/MUST text, and at least one "
                "'#### Scenario: <name>' with '- **WHEN** ...' / '- **THEN** ...' lines. "
                "A change with no spec-level behaviour change sets `skip_specs: true` in .openspec.yaml.\n\n"
                f"# Current change files\n{self._change_text(30_000)}"))
        self._fail(f"OpenSpec change {st.change_id} is still invalid:\n{v.report()}")

    def _derive_spec(self, os_: OpenSpec) -> None:
        """Project the OpenSpec change onto the harness's Spec so evaluate/review stay shared."""
        st = self.state
        proposal_path = self.repo / self._change_rel() / "proposal.md"
        proposal = proposal_path.read_text() if proposal_path.exists() else ""
        reqs, criteria = [], []
        for d in os_.deltas(st.change_id):
            items = d.get("requirements") or ([d["requirement"]] if d.get("requirement") else [])
            for r in items:
                reqs.append(f"[{d['spec']}] {d['operation']}: {r.get('name')} — {r.get('text', '')}")
                if d["operation"] == "REMOVED":
                    criteria.append(f"[{d['spec']}] Requirement '{r.get('name')}' no longer applies (REMOVED)")
                for sc in r.get("scenarios", []):
                    flat = " ".join(l.strip() for l in sc.get("rawText", "").splitlines())
                    criteria.append(f"[{d['spec']}] {r.get('name')} / {sc.get('name')}: {flat}")
        if not criteria:  # skip_specs change: fall back to the task list
            criteria = [t.description for t in os_.tasks(st.change_id)]
        summary = "\n\n".join(x for x in (_section(proposal, "Why"), _section(proposal, "What Changes")) if x)
        spec = stages.Spec(title=f"{st.change_id}", summary=summary[:3000] or st.intent[:1000],
                           requirements=reqs, acceptance_criteria=criteria or [st.intent[:300]])
        self._write("spec.json", stages.dump(spec))
        self._write("spec.md", stages.spec_md(spec))

    # ------------------------------------------------------------ build
    def _build_openspec(self) -> None:
        st, os_ = self.state, self._os()
        spec = self._spec()
        while True:
            info = os_.apply_info(st.change_id)
            tasks = info.get("tasks", [])
            pending = [t for t in tasks if not t["done"]]
            if not pending:
                break
            t = pending[0]
            num = (re.match(r"^\s*(\d+(?:\.\d+)*)", t["description"]) or [None, t["id"]])[1]
            while st.attempt <= self.cfg.task_attempts:
                self._event("task", id=num, attempt=st.attempt)
                prompt = self._openspec_task_prompt(t["description"], st.feedback)
                (self.run_dir / "build").mkdir(exist_ok=True)
                meter, spec_model = self._dev_meter("builder", st.attempt, num)
                agent = self._make_agent(meter, self.ws, BUILDER_SYSTEM,
                                      self.cfg.builder_max_steps, self.cfg.command_timeout, spec_model)
                res = agent.run(prompt, self.run_dir / "build" / f"task-{num}-a{st.attempt}.jsonl")
                # Planning artifacts belong to the harness during build.
                gitops.git(self.repo, "checkout", "HEAD", "--", "openspec", check=False)
                gitops.git(self.repo, "clean", "-fdq", "--", "openspec", check=False)
                ok, report = self._verify_task(stages.Task(id=f"task-{num}", title=t["description"],
                                                           description=t["description"]))
                self._event("task_result", id=num, agent=res.status, steps=res.steps, verified=ok)
                if ok:
                    os_.tick(ApplyTask(t["id"], t["description"], False, t["sourcePath"], int(t["line"])))
                    sha = gitops.commit_all(self.repo, f"openspec({st.change_id}): {t['description'][:72]}")
                    st.completed.append(f"{t['description']}" + (f" ({sha[:8]})" if sha else ""))
                    st.attempt, st.feedback = 1, None
                    self._save()
                    break
                st.feedback = (f"Verification failed after your last attempt (agent status: "
                               f"{res.status}).\n{report[-6000:]}")
                st.attempt += 1
                self._save()
            else:
                self._fail(f"task {num} failed verification after {self.cfg.task_attempts} attempts; "
                           f"uncommitted changes left on branch {st.branch} for inspection")
        self._goto("evaluate")

    def _openspec_task_prompt(self, description: str, feedback: str | None) -> str:
        st, os_ = self.state, self._os()
        spec = self._spec()
        info = os_.apply_info(st.change_id)
        ctx = "\n".join(f"- {_rel(self.repo, p)}" for ps in info.get("contextFiles", {}).values()
                        for p in ps)
        done = "\n".join(f"- [x] {x['description']}" for x in info.get("tasks", []) if x["done"]) or "- (none)"
        prompt = (
            f"# OpenSpec change `{st.change_id}`: implement ONE task\n\n"
            f"Read the change's context files first:\n{ctx}\n\n"
            f"# Acceptance scenarios for the whole change\n"
            + "\n".join(f"- {c}" for c in spec.acceptance_criteria) +
            f"\n\n# Completed tasks\n{done}\n\n# YOUR TASK\n{description}\n\n"
            "Implement only this task (plus anything strictly required for it), including the tests "
            "and docs it calls for. Perform the verification the task describes before finishing. "
            "Do NOT edit files under openspec/: the harness ticks tasks.md and manages the change.\n")
        if st.test_command:
            prompt += f"Full test suite (must keep passing): `{st.test_command}`\n"
        if feedback:
            prompt += f"\n# Feedback from the previous attempt (fix these)\n{feedback}\n"
        return prompt + self._critic_context(description) + self._skills("builder", session=True)

    def _rework_openspec(self, source: str, items: list[str]) -> None:
        st, os_ = self.state, self._os()
        info = os_.apply_info(st.change_id)
        tasks_md = Path((info.get("contextFiles", {}).get("tasks") or
                         [self.repo / self._change_rel() / "tasks.md"])[0])
        clean = [re.sub(r"\s+", " ", i).strip()[:400] for i in items if i.strip()]
        os_.append_tasks(tasks_md, f"Rework: {source} findings (cycle {st.rework_cycle})",
                         [f"Fix: {i} — and add or adjust a test that verifies the fix" for i in clean])
        gitops.commit_all(self.repo, f"openspec({st.change_id}): add {source} rework tasks")

    # ------------------------------------------------------------ finish
    def _archive_openspec(self) -> None:
        st, os_ = self.state, self._os()
        try:
            out = os_.archive(st.change_id)
            self._write("archive.json", json.dumps(out, indent=2))
            gitops.commit_all(self.repo, f"openspec({st.change_id}): archive and update specs")
            st.archived_as = out.get("archive", {}).get("archivedAs")
            self._event("archived", archived_as=st.archived_as)
        except OpenSpecError as e:
            st.error = f"archive failed (change left active): {e}"
            self._event("archive_failed", error=str(e)[:500])
