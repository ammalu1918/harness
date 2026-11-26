"""Team mode: a coordinated multi-agent build, plus panel-based judging and review.

Build (coordinator = this scheduler, running on the main thread)
    1. architect turns the pending tasks into a dependency graph (maximising safe parallelism)
    2. up to ``max_parallel`` developer agents work concurrently, each in its own git worktree
       branched from the current integration head, and verify their task there
    3. each finished branch is merged into the run branch; conflicts go to the integrator agent;
       the full suite must pass after every merge, otherwise the merge is undone and the task retried
    4. a task that keeps failing is escalated to the tech lead: retry with guidance, split into
       subtasks (the parent completes when all of them do), or abort
    5. developers share decisions on the blackboard (HARNESS_NOTE lines); every prompt gets a digest

Judging and review
    * plan review and evaluation use voting panels (optionally of different models) with quorum,
      and evaluation judges debate when they disagree
    * code review is a panel of specialists (security, tests, performance, architecture, correctness)
      whose findings the tech lead triages before they become rework
    * the release manager writes the PR / release notes at the gate
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import consensus, gitops, stages
from .agent import BUILDER_SYSTEM, DEVELOPER_ADDENDUM, INTEGRATOR_SYSTEM, ExecutorAgent
from .blackboard import Blackboard
from .budget import BudgetExceeded, Meter
from .llm import make_llm
from .openspec import ApplyTask
from .workspace import make_workspace

_MARKER = re.compile(r"^(<<<<<<< |=======$|>>>>>>> )", re.M)


@dataclass
class WorkItem:
    key: str
    title: str
    description: str
    files: list[str] = field(default_factory=list)
    verify: str | None = None
    parent: str | None = None
    checkbox: str = ""  # OpenSpec tasks.md description to tick when complete


@dataclass
class WorkerResult:
    ok: bool
    report: str
    branch: str
    path: Path
    sha: str | None = None
    agent_status: str = ""
    steps: int = 0
    notes: list[str] = field(default_factory=list)


def _safe(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "-", key).strip("-") or "task"


def _acyclic(deps: dict[str, list[str]]) -> bool:
    state: dict[str, int] = {}

    def visit(k: str) -> bool:
        if state.get(k) == 1:
            return False
        if state.get(k) == 2:
            return True
        state[k] = 1
        ok = all(visit(d) for d in deps.get(k, []) if d in deps)
        state[k] = 2
        return ok
    return all(visit(k) for k in deps)


class TeamStages:
    """Mixin for ``Harness``."""

    # ------------------------------------------------------------ infrastructure
    @property
    def team(self):
        return self.cfg.team

    @property
    def board(self) -> Blackboard:
        return Blackboard(self.run_dir / "blackboard.jsonl")

    def _tstate(self) -> dict:
        t = self.state.team
        for k, v in (("attempts", {}), ("escalations", {}), ("subtasks", {}), ("done", []),
                     ("deps", {})):
            t.setdefault(k, v)
        return t

    def _role(self, team_role: str, legacy: str) -> str:
        return team_role if self.team.enabled else legacy

    def _panel(self, prefix: str, specs: list[str], fallback: str) -> list[tuple[str, Meter]]:
        if not specs:
            return [(fallback, self._meter(fallback))]
        out = []
        for i, spec in enumerate(specs):
            role = f"{prefix}_{i}"
            with self._llm_lock:
                if role not in self._llms:
                    self._llms[role] = self._configure_llm(make_llm(spec, self.cfg.pricing))
            out.append((role, Meter(self._llms[role], self.budget, role,
                                    self.state.stage if self.state else None)))
        return out

    # ------------------------------------------------------------ panels used by shared stages
    def _plan_review(self, fn: Callable[[Meter], stages.PlanReview], label: str) -> stages.PlanReview:
        if not self.team.enabled:
            return fn(self._meter("plan_reviewer"))
        panel = self._panel("plan_judge", self.team.plan_review_panel, "tech_lead")
        review, detail = consensus.plan_review(panel, fn, self.team.quorum,
                                               self.cfg.cost.early_stop_panels)
        self._write(f"{label}_panel.json", json.dumps(detail, indent=2))
        return review

    def _judge(self, spec: stages.Spec, diff: str, report: str, qa: str) -> stages.Evaluation:
        if not self.team.enabled:
            return stages.evaluate(self._meter("evaluator"), spec, diff, report, qa)
        panel = self._panel("qa_judge", self.team.evaluation_panel, "qa")
        ev, detail = consensus.evaluate(panel, spec, diff, report, qa, self.team.quorum,
                                        self.team.debate_rounds, self.cfg.cost.early_stop_panels)
        self._write(f"evaluation_{self.state.rework_cycle}_panel.json", json.dumps(detail, indent=2))
        self._event("panel", what="evaluation", judges=len(panel), rounds=detail["rounds"],
                    agreed=detail["agreed"], skipped=detail.get("skipped", 0))
        return ev

    def _review_team(self) -> None:
        st, spec = self.state, self._spec()
        panel = [(name, self._meter(f"{name}_reviewer")) for name in self.team.reviewers]
        diff, prior = self._review_diff()
        results = consensus.review_panel(panel, spec, diff, prior,
                                         {name: self._skills(f"{name}_reviewer") for name, _ in panel})
        pooled = [{"reviewer": n, **f.model_dump()} for n, r in results for f in r.findings]
        blocking = [f for f in pooled if f["severity"] in ("blocker", "major")]
        accepted, triage = blocking, None
        if blocking and self.team.triage:
            triage = stages.triage(self._meter("tech_lead"), spec, blocking)
            verdict = {d.index: d for d in triage.decisions}
            accepted = [f for i, f in enumerate(blocking) if verdict.get(i) is None or verdict[i].accept]
        st.reviewed_sha = gitops.head_sha(self.repo)
        st.accepted_findings = [f"({f['reviewer']}) {f['issue']} {f.get('suggestion') or ''}".strip()
                                for f in accepted]
        for f in pooled:
            self.board.post(f"{f['reviewer']}_reviewer", "finding",
                            f"[{f['severity']}] {f.get('file') or ''} {f['issue']}")
        cycle = st.rework_cycle
        self._write(f"review_{cycle}.json", json.dumps({
            "reviews": {n: r.model_dump() for n, r in results},
            "triage": triage.model_dump() if triage else None, "accepted": accepted}, indent=2))
        md = [f"# Review panel (cycle {cycle})\n"]
        for n, r in results:
            md.append(f"## {n}: {r.verdict}\n{r.summary}\n" + "".join(
                f"- **{x.severity}** {('`' + x.file + '` ') if x.file else ''}{x.issue}\n" for x in r.findings))
        md.append("## Accepted for rework\n" + ("".join(
            f"- ({f['reviewer']}) {f['issue']}\n" for f in accepted) or "- (none)\n"))
        self._write(f"review_{cycle}.md", "\n".join(md))
        self._event("review", reviewers=len(results), findings=len(pooled), blocking=len(blocking),
                    accepted=len(accepted))
        if accepted:
            self._rework("review", [f"[{f['severity']}] ({f['reviewer']}) {f.get('file') or ''} "
                                    f"{f['issue']} {f.get('suggestion') or ''}".strip() for f in accepted])
        else:
            self._goto(self._after_review())

    def _release_notes(self) -> str:
        st = self.state
        cycle = st.rework_cycle
        ev = self.run_dir / f"evaluation_{cycle}.md"
        rv = self.run_dir / f"review_{cycle}.md"
        rn = stages.release_notes(self._meter("release_manager"), self._spec(), st.completed,
                                  gitops.diff_stat(self.repo, st.base_sha),
                                  ev.read_text() if ev.exists() else "", rv.read_text() if rv.exists() else "",
                                  guidance=self._skills("release_manager"))
        md = stages.release_notes_md(rn)
        self._write("release_notes.md", md)
        self._event("release_notes", title=rn.title)
        return md

    # ------------------------------------------------------------ build: work items + graph
    def _collect_items(self) -> tuple[dict[str, WorkItem], dict[str, WorkItem]]:
        """Pending work items (subtasks replace split parents) and the split parents."""
        st, t = self.state, self._tstate()
        top: list[WorkItem] = []
        if st.change_id:
            for task in self._os().apply_info(st.change_id).get("tasks", []):
                if task["done"]:
                    continue
                d = task["description"]
                m = re.match(r"^\s*(\d+(?:\.\d+)*)\s*(.*)", d)
                top.append(WorkItem(key=m.group(1) if m else f"t{task['id']}", title=d,
                                    description=d, checkbox=d))
        else:
            for task in self._tasks():
                if task.id not in t["done"]:
                    top.append(WorkItem(task.id, task.title, task.description, task.files, task.verify))
        items: dict[str, WorkItem] = {}
        parents: dict[str, WorkItem] = {}

        def add(it: WorkItem) -> None:
            if it.key in t["subtasks"]:
                parents[it.key] = it
                for sd in t["subtasks"][it.key]:
                    add(WorkItem(**sd))
            elif it.key not in t["done"]:
                items[it.key] = it
        for it in top:
            add(it)
        return items, parents

    def _ensure_graph(self, items: dict[str, WorkItem]) -> None:
        t = self._tstate()
        top = [i for i in items.values() if i.parent is None]
        if all(i.key in t["deps"] for i in top):
            return
        keys = [i.key for i in top]
        deps: dict[str, list[str]] = {k: [] for k in keys}
        if len(keys) <= 1 or self.team.max_parallel <= 1:
            # Nothing to parallelise: the plan's order is the schedule; no architect call needed.
            t["deps"].update({k: ([keys[i - 1]] if i else []) for i, k in enumerate(keys)})
            self._event("task_graph", tasks=len(keys), waves=len(keys), max_width=1, skipped=True)
            return
        try:
            g = stages.task_graph(self._meter("architect"),
                                  [{"key": i.key, "title": i.title, "description": i.description,
                                    "files": i.files} for i in top])
            for td in g.tasks:
                if td.key in deps:
                    deps[td.key] = [d for d in td.depends_on if d in deps and d != td.key]
            if not _acyclic(deps):
                raise ValueError("cycle in task graph")
            self._write("task_graph.json", json.dumps({"rationale": g.rationale, "deps": deps}, indent=2))
            self.board.post("architect", "decision", f"Task graph: {g.rationale}")
        except Exception as e:  # noqa: BLE001 - fall back to the safe sequential order
            if isinstance(e, BudgetExceeded):
                raise
            deps = {k: ([keys[i - 1]] if i else []) for i, k in enumerate(keys)}
            self._event("task_graph_fallback", reason=str(e)[:200])
        t["deps"].update(deps)
        waves = self._waves(deps)
        self._event("task_graph", tasks=len(keys), waves=len(waves),
                    max_width=max((len(w) for w in waves), default=0))

    @staticmethod
    def _waves(deps: dict[str, list[str]]) -> list[list[str]]:
        done: set[str] = set()
        waves = []
        while len(done) < len(deps):
            w = [k for k in deps if k not in done and all(d in done or d not in deps for d in deps[k])]
            if not w:
                break
            waves.append(w)
            done.update(w)
        return waves

    # ------------------------------------------------------------ build: scheduler
    def _build_team(self) -> None:
        st, t = self.state, self._tstate()
        root = Path(self.team.worktree_root or Path(tempfile.gettempdir()) / "sdlc-harness-worktrees") / st.id
        self._wt_root = root
        shutil.rmtree(root, ignore_errors=True)
        gitops.git(self.repo, "worktree", "prune", check=False)
        items, parents = self._collect_items()
        if items:
            self._ensure_graph(items)
            self._schedule(items, parents)
        self._goto("evaluate")

    def _schedule(self, items: dict[str, WorkItem], parents: dict[str, WorkItem]) -> None:
        st, t = self.state, self._tstate()
        status = {k: "pending" for k in items}
        status.update({k: "split" for k in parents})
        feedback: dict[str, str] = {}
        futures: dict[Future, tuple[str, int]] = {}
        abort: str | None = None
        fatal: BaseException | None = None

        def deps_of(k: str) -> list[str]:
            return t["deps"].get(k, [])

        def satisfied(d: str) -> bool:
            if d in status:
                return status[d] == "done"
            return True  # outside this round: already complete

        with ThreadPoolExecutor(max_workers=max(1, self.team.max_parallel)) as pool:
            while True:
                if abort is None:
                    for k, it in items.items():
                        if len(futures) >= self.team.max_parallel:
                            break
                        if status[k] == "pending" and all(satisfied(d) for d in deps_of(k)):
                            status[k] = "running"
                            attempt = t["attempts"].get(k, 0) + 1
                            peers = [items[x].title for x, s in status.items() if s == "running" and x != k]
                            futures[pool.submit(self._work, it, attempt, feedback.get(k), peers)] = (k, attempt)
                            self._event("task", id=k, attempt=attempt, running=len(futures))
                if not futures:
                    if abort is None and any(s == "pending" for s in status.values()):
                        abort = "dependency deadlock: " + ", ".join(k for k, s in status.items() if s == "pending")
                    break
                finished, _ = wait(list(futures), return_when=FIRST_COMPLETED)
                for f in finished:
                    k, attempt = futures.pop(f)
                    it = items[k]
                    try:
                        wr = f.result()
                    except BaseException as e:  # noqa: BLE001
                        if isinstance(e, BudgetExceeded):
                            fatal, abort = e, abort or str(e)
                        wr = None
                        report = f"worker crashed: {type(e).__name__}: {e}"
                    if wr is not None:
                        for n in wr.notes:
                            self.board.post("developer", "note", n, task=k)
                        if abort:
                            self._cleanup(wr)
                            status[k] = "pending"
                            continue
                        ok, report = (self._integrate(it, wr) if wr.ok else (False, wr.report))
                        self._cleanup(wr)
                        self._event("task_result", id=k, attempt=attempt, agent=wr.agent_status,
                                    steps=wr.steps, verified=wr.ok, integrated=ok)
                        if ok:
                            status[k] = "done"
                            for key in self._complete(it, items, parents):
                                status[key] = "done"
                            self._save()
                            continue
                    elif abort:
                        status[k] = "pending"
                        continue
                    t["attempts"][k] = attempt
                    feedback[k] = f"Your previous attempt failed.\n{report[-6000:]}"
                    if attempt < self.cfg.task_attempts:
                        status[k] = "pending"
                    else:
                        abort = self._escalate(it, attempt, report, items, status, feedback)
                    self._save()
        if fatal:
            raise fatal
        if abort:
            self._fail(abort)

    # ------------------------------------------------------------ build: one worker (thread)
    def _work(self, it: WorkItem, attempt: int, feedback: str | None, peers: list[str]) -> WorkerResult:
        st = self.state
        name = f"{_safe(it.key)}-a{attempt}"
        branch = f"{st.branch}--{name}"
        path = self._wt_root / name
        with self._git_lock:
            if path.exists():
                gitops.git(self.repo, "worktree", "remove", "--force", str(path), check=False)
                shutil.rmtree(path, ignore_errors=True)
            path.parent.mkdir(parents=True, exist_ok=True)
            gitops.git(self.repo, "worktree", "add", "-q", "-B", branch, str(path), "HEAD")
        ws = (self._ws_factory or (lambda root: make_workspace(
            self.cfg.workspace, root, self.cfg.docker_image, self.cfg.setup_command,
            self.cfg.docker_network)))(path)
        try:
            prompt = self._work_prompt(it, feedback, peers)
            (self.run_dir / "build").mkdir(exist_ok=True)
            escalated = self._tstate()["escalations"].get(it.key, 0) > 0
            meter, spec = self._dev_meter("developer", attempt, it.key, top=escalated)
            self._event("session", id=it.key, attempt=attempt, model=spec or meter.name)
            agent = self._make_agent(meter, ws, BUILDER_SYSTEM + DEVELOPER_ADDENDUM,
                                     self.cfg.builder_max_steps, self.cfg.command_timeout, spec)
            res = agent.run(prompt, self.run_dir / "build" / f"{name}.jsonl")
            if st.change_id:
                gitops.git(path, "checkout", "HEAD", "--", "openspec", check=False)
                gitops.git(path, "clean", "-fdq", "--", "openspec", check=False)
            ok, report = self._verify_task(stages.Task(id=_safe(it.key), title=it.title,
                                                       description=it.description, verify=it.verify),
                                           ws=ws, repo=path)
            sha = None
            if ok:
                prefix = f"openspec({st.change_id})" if st.change_id else f"harness({st.id})"
                sha = gitops.commit_all(path, f"{prefix}: {it.title[:72]}")
            return WorkerResult(ok, report, branch, path, sha, res.status, res.steps, res.shared_notes)
        finally:
            ws.close()

    def _work_prompt(self, it: WorkItem, feedback: str | None, peers: list[str]) -> str:
        st = self.state
        if st.change_id:
            body = self._openspec_task_prompt(it.title if not it.parent else it.description, feedback)
            if it.parent:
                body = (f"# SUBTASK of `{it.parent}`: {it.title}\n{it.description}\n\n"
                        "Do only this subtask; the others are handled separately.\n\n" + body)
        else:
            task = stages.Task(id=_safe(it.key), title=it.title, description=it.description,
                               files=it.files, verify=it.verify)
            body = stages.build_prompt(self._spec(), self._plan(), task, st.completed, feedback)
        if peers:
            body += "\n# Teammates are concurrently working on (do not do their work)\n" + \
                    "\n".join(f"- {p}" for p in peers) + "\n"
        body += self._critic_context(it.key + it.title + it.description)
        body += self._skills("developer", session=True)
        notes = self.board.digest()
        if notes:
            body += f"\n# Team notes (decisions and caveats from teammates)\n{notes}\n"
        return body

    # ------------------------------------------------------------ build: integration (main thread)
    def _integrate(self, it: WorkItem, wr: WorkerResult) -> tuple[bool, str]:
        if not wr.sha:
            return True, "no changes"
        with self._git_lock:
            pre = gitops.head_sha(self.repo)
            p = gitops.run(self.repo, *gitops.ident(), "merge", "--no-ff", "--no-edit", "--no-verify",
                           "-m", f"Merge task {it.key}: {it.title[:60]}", wr.branch)
            if p.returncode != 0:
                conflicted = [l for l in gitops.git(self.repo, "diff", "--name-only",
                                                    "--diff-filter=U").splitlines() if l]
                if not conflicted:
                    gitops.git(self.repo, "merge", "--abort", check=False)
                    return False, f"merge failed: {p.stderr or p.stdout}"
                self._event("merge_conflict", id=it.key, files=conflicted)
                if not self._resolve_conflicts(it, conflicted):
                    gitops.git(self.repo, "merge", "--abort", check=False)
                    return False, ("Your branch conflicted with teammates' merged work in "
                                   f"{', '.join(conflicted)} and the integrator could not resolve it. "
                                   "Re-implement on top of the latest code, touching as little shared "
                                   "code as possible.")
                gitops.git(self.repo, "add", "-A")
                gitops.git(self.repo, *gitops.ident(), "commit", "-q", "--no-edit", "--no-verify")
                self.board.post("integrator", "decision",
                                f"Resolved merge conflicts for task {it.key} in {', '.join(conflicted)}",
                                task=it.key)
            changed = [l for l in gitops.git(self.repo, "diff", "--name-only", pre, "HEAD").splitlines() if l]
            if changed and not all(c.startswith("openspec/") for c in changed):
                ok, report = self._run_tests(f"integrate_{_safe(it.key)}")
                if not ok:
                    gitops.git(self.repo, "reset", "-q", "--hard", pre)
                    return False, ("Your change passed in isolation but the test suite fails after "
                                   f"merging it with teammates' work:\n{report}")
            return True, ""

    def _resolve_conflicts(self, it: WorkItem, files: list[str]) -> bool:
        meter, spec = self._dev_meter("integrator", 1, it.key, top=True)
        agent = self._make_agent(meter, self.ws, INTEGRATOR_SYSTEM,
                                 self.cfg.builder_max_steps, self.cfg.command_timeout, spec)
        prompt = (f"# Merge conflict while integrating task `{it.key}`: {it.title}\n{it.description}\n\n"
                  f"Conflicted files:\n" + "\n".join(f"- {f}" for f in files) +
                  f"\n\nOther tasks completed so far:\n" + "\n".join(f"- {c}" for c in self.state.completed) +
                  (f"\n\n# Team notes\n{self.board.digest()}" if self.board.digest() else "") +
                  (f"\n\nTest suite: `{self.state.test_command}`" if self.state.test_command else "")
                  + self._skills("integrator", session=True))
        agent.run(prompt, self.run_dir / "build" / f"integrate-{_safe(it.key)}.jsonl")
        for f in files:
            p = self.repo / f
            if p.exists() and _MARKER.search(p.read_text(errors="replace")):
                return False
        return True

    def _cleanup(self, wr: WorkerResult) -> None:
        with self._git_lock:
            gitops.git(self.repo, "worktree", "remove", "--force", str(wr.path), check=False)
            shutil.rmtree(wr.path, ignore_errors=True)
            gitops.git(self.repo, "branch", "-D", wr.branch, check=False)

    # ------------------------------------------------------------ build: completion + escalation
    def _complete(self, it: WorkItem, items: dict[str, WorkItem],
                  parents: dict[str, WorkItem]) -> list[str]:
        """Mark an item done; completing the last subtask completes its parent. Returns keys."""
        st, t = self.state, self._tstate()
        if it.key not in t["done"]:
            t["done"].append(it.key)
        if it.parent:
            self._event("task_done", id=it.key)
            completed = [it.key]
            siblings = [s["key"] for s in t["subtasks"].get(it.parent, [])]
            if all(s in t["done"] for s in siblings):
                parent = parents.get(it.parent) or items.get(it.parent)
                if parent:
                    completed += self._complete(parent, items, parents)
            return completed
        if st.change_id:
            with self._git_lock:
                os_ = self._os()
                for task in os_.apply_info(st.change_id).get("tasks", []):
                    if not task["done"] and task["description"] == it.checkbox:
                        os_.tick(ApplyTask(task["id"], task["description"], False,
                                           task["sourcePath"], int(task["line"])))
                        gitops.commit_all(self.repo, f"openspec({st.change_id}): tick {it.key}")
                        break
        st.completed.append(it.title[:200])
        self._event("task_done", id=it.key)
        return [it.key]

    def _escalate(self, it: WorkItem, attempts: int, report: str, items: dict[str, WorkItem],
                  status: dict[str, str], feedback: dict[str, str]) -> str | None:
        t = self._tstate()
        used = t["escalations"].get(it.key, 0)
        if used >= self.team.escalations:
            return (f"task {it.key!r} failed after {attempts} attempts and {used} escalation(s); "
                    f"see {self.run_dir}/build/")
        t["escalations"][it.key] = used + 1
        esc = stages.escalate(self._meter("tech_lead"), it.title, it.description, attempts,
                              report, self.board.digest())
        self._write(f"escalation_{_safe(it.key)}_{used}.json", stages.dump(esc))
        self.board.post("tech_lead", "decision",
                        f"Escalation of {it.key}: {esc.action}. {esc.diagnosis} {esc.guidance}", task=it.key)
        self._event("escalation", id=it.key, action=esc.action)
        if esc.action == "retry":
            t["attempts"][it.key] = 0
            feedback[it.key] = f"Tech lead guidance after repeated failures:\n{esc.guidance}\n\n" \
                               f"Diagnosis: {esc.diagnosis}\n\nLast failure:\n{report[-3000:]}"
            status[it.key] = "pending"
            return None
        if esc.action == "split" and esc.subtasks:
            subs = []
            prev: list[str] = t["deps"].get(it.key, [])
            for i, s in enumerate(esc.subtasks, 1):
                sub = WorkItem(key=f"{it.key}.s{i}", title=s.title, description=s.description,
                               parent=it.key)  # parent's verify may need every subtask
                subs.append(sub)
                t["deps"][sub.key] = list(prev)
                prev = [sub.key]
                items[sub.key] = sub
                status[sub.key] = "pending"
            t["subtasks"][it.key] = [asdict(s) for s in subs]
            status[it.key] = "split"  # completes when every subtask is done
            return None
        return f"tech lead aborted task {it.key!r}: {esc.diagnosis}"
