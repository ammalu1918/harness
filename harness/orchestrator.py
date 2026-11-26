"""The SDLC state machine.

    spec -> plan (+ adversarial plan review) -> build (per task: agent loop + verify + commit)
         -> evaluate (tests + hands-on QA agent + skeptical judge)
         -> review (code review) -> gate (risk tier, human approval, merge)

Evaluation or review failures add fix tasks and loop back to build, up to
``rework_cycles`` times. All state lives in <repo>/.harness/runs/<run_id>/ so any
run can be resumed after a crash, a budget stop, or a human approval.
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from . import gitops, stages
from .agent import BUILDER_SYSTEM, PROBE_SYSTEM, ExecutorAgent, transcript_digest
from .budget import Budget, BudgetExceeded, Meter, Usage
from .config import ROLES, Config
from .gates import assess, is_docs_only, may_auto_merge
from .llm import LLM, LLMError, make_llm
from .openspec import OpenSpec, OpenSpecError, change_id_from
from .openspec_flow import OpenSpecStages
from .team import fallback_role
from .opencode import AGENT_FOR_ROLE, OpencodeAgent, OpencodeLLM, render as render_opencode, install as install_opencode, to_opencode_model
from .team_flow import TeamStages
from .critic_flow import CriticStages
from .pr import PRStages
from . import skills as skills_mod
from .structured import StructuredOutputError
from .workspace import Workspace, make_workspace

HARNESS_DIR = ".harness"
TERMINAL = {"succeeded", "failed", "rejected"}


@dataclass
class RunState:
    id: str
    intent: str
    base_branch: str
    base_sha: str
    branch: str
    stage: str = "spec"
    status: str = "running"  # running | awaiting_approval | succeeded | failed | rejected
    outcome: str | None = None  # merged | ready_for_pr
    task_index: int = 0
    attempt: int = 1
    feedback: str | None = None
    rework_cycle: int = 0
    extra_tasks: list[dict] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    test_command: str | None = None
    usage: dict = field(default_factory=dict)
    error: str | None = None
    change_id: str | None = None        # OpenSpec change driving this run (OpenSpec mode)
    pending_gate: str | None = None     # proposal | merge, while awaiting_approval
    archived_as: str | None = None
    team: dict = field(default_factory=dict)  # team-mode scheduler state
    soft_limit_usd: float | None = None       # current soft budget (raised on approval)
    max_cost_override: float | None = None    # hard budget raised on approval
    reviewed_sha: str | None = None           # head at the last code review (incremental re-review)
    accepted_findings: list[str] = field(default_factory=list)
    critic_findings: list[dict] = field(default_factory=list)  # confirmed, blocking, with repro tests
    pr_url: str | None = None
    pr_error: str | None = None
    created: float = field(default_factory=time.time)
    updated: float = field(default_factory=time.time)


def _slug(text: str, n: int = 32) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-") or "run"


class Harness(OpenSpecStages, TeamStages, CriticStages, PRStages):
    def __init__(self, repo: str | Path, config: Config | None = None,
                 llms: dict[str, LLM] | None = None,
                 workspace_factory: Callable[[Path], Workspace] | None = None,
                 log: Callable[[str], None] | None = None):
        self.repo = Path(repo).resolve()
        gitops.ensure_repo(self.repo)
        # Keep run artifacts and common build junk out of harness commits.
        for pattern in (f"/{HARNESS_DIR}/", "__pycache__/", "*.pyc", ".pytest_cache/"):
            gitops.exclude_path(self.repo, pattern)
        self.cfg = config or Config.load(self.repo)
        gitops.SIGN_COMMITS, gitops.TIMEOUT = self.cfg.sign_commits, self.cfg.git_timeout
        self._llms = llms or {}
        self._ws_factory = workspace_factory
        self.log = log or (lambda m: print(m, file=sys.stderr, flush=True))
        self.state: RunState | None = None
        self._git_lock = threading.RLock()
        self._llm_lock = threading.RLock()  # re-entrant: _configure_llm -> _oc_env re-acquires it
        self._io_lock = threading.RLock()
        self.budget: Budget | None = None
        self.ws: Workspace | None = None

    # ------------------------------------------------------------ public API
    def start(self, intent: str | None = None, change_id: str | None = None) -> RunState:
        """Start a run. In OpenSpec mode (config.spec_mode == "openspec" or ``change_id``
        given) the run is driven by an OpenSpec change; pass the id of an existing change
        to implement a proposal that was authored elsewhere."""
        if not gitops.is_clean(self.repo):
            raise RuntimeError("working tree has uncommitted changes; commit or stash them first")
        use_openspec = self.cfg.spec_mode == "openspec" or change_id is not None
        if use_openspec:
            os_ = OpenSpec(self.repo, self.cfg.openspec_bin)
            if change_id:
                if not os_.change_exists(change_id):
                    if not intent:
                        raise RuntimeError(f"OpenSpec change {change_id!r} not found")
                elif not intent:
                    prop = os_.change_dir(change_id) / "proposal.md"
                    intent = prop.read_text() if prop.exists() else f"Implement OpenSpec change {change_id}"
            else:
                if not intent:
                    raise RuntimeError("an intent is required")
                base_id, change_id, n = change_id_from(intent), change_id_from(intent), 2
                while os_.change_exists(change_id):
                    change_id, n = f"{base_id}-{n}", n + 1
        if not intent:
            raise RuntimeError("an intent is required")
        run_id = time.strftime("%Y%m%d-%H%M%S-") + _slug(change_id or intent)
        base = gitops.current_branch(self.repo)
        st = RunState(id=run_id, intent=intent, base_branch=base,
                      base_sha=gitops.head_sha(self.repo), branch=f"harness/{run_id}",
                      stage="propose" if use_openspec else "spec", change_id=change_id)
        self.state = st
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "intent.md").write_text(f"# Intent\n\n{intent}\n")
        gitops.checkout_new_branch(self.repo, st.branch, st.base_sha)
        st.soft_limit_usd = self.cfg.cost.soft_limit_usd
        self._event("start", base=base, base_sha=st.base_sha, change=change_id)
        self._save()
        return self._drive()

    def resume(self, run_id: str) -> RunState:
        self.load(run_id)
        st = self.state
        assert st
        if st.status in TERMINAL and st.status != "failed":
            return st
        if st.status == "awaiting_approval":
            self.log(f"[{st.id}] awaiting approval; use `harness approve {st.id}`")
            return st
        if gitops.current_branch(self.repo) != st.branch:
            gitops.checkout(self.repo, st.branch)
        if st.attempt > self.cfg.task_attempts:  # grant a fresh set of attempts
            st.attempt = 1
        st.status, st.error = "running", None
        self._event("resume", stage=st.stage)
        return self._drive()

    def approve(self, run_id: str, merge: bool = False, approver: str = "human",
                budget: float | None = None) -> RunState:
        self.load(run_id)
        st = self.state
        assert st
        if st.status != "awaiting_approval":
            raise RuntimeError(f"run {run_id} is {st.status}, not awaiting approval")
        gate, st.pending_gate = st.pending_gate or "merge", None
        self._event("approved", by=approver, gate=gate)
        if gate == "budget":
            new = budget or (st.soft_limit_usd or 0) * 2 or None
            st.soft_limit_usd = new
            hard = self.cfg.max_cost_usd
            if new and hard is not None and new >= (st.max_cost_override or hard):
                st.max_cost_override = new * 1.25
            self._event("budget_raised", soft_limit=new, hard_limit=st.max_cost_override)
        if gate in ("proposal", "budget"):
            if gitops.current_branch(self.repo) != st.branch:
                gitops.checkout(self.repo, st.branch)
            st.status = "running"
            self._event("enter")
            return self._drive()
        self._finish(merge)
        self._save()
        return st

    def reject(self, run_id: str, reason: str = "") -> RunState:
        self.load(run_id)
        assert self.state
        self.state.status, self.state.error = "rejected", reason or "rejected by human"
        self._event("rejected", reason=reason)
        self._save()
        return self.state

    def load(self, run_id: str) -> RunState:
        d = json.loads((self.repo / HARNESS_DIR / "runs" / run_id / "state.json").read_text())
        self.state = RunState(**d)
        return self.state

    def list_runs(self) -> list[RunState]:
        root = self.repo / HARNESS_DIR / "runs"
        out = []
        for p in sorted(root.glob("*/state.json")) if root.exists() else []:
            out.append(RunState(**json.loads(p.read_text())))
        return out

    # ------------------------------------------------------------ plumbing
    @property
    def run_dir(self) -> Path:
        assert self.state
        return self.repo / HARNESS_DIR / "runs" / self.state.id

    def _save(self) -> None:
        with self._io_lock:
            self._save_unlocked()

    def _save_unlocked(self) -> None:
        st = self.state
        assert st
        st.updated = time.time()
        if self.budget:
            st.usage = self.budget.usage.to_dict()
        tmp = self.run_dir / "state.json.tmp"
        tmp.write_text(json.dumps(asdict(st), indent=2))
        tmp.replace(self.run_dir / "state.json")

    def _event(self, kind: str, **data) -> None:
        assert self.state
        with self._io_lock, (self.run_dir / "events.jsonl").open("a") as f:
            f.write(json.dumps({"t": time.time(), "stage": self.state.stage, "kind": kind,
                                **data}) + "\n")
        detail = " ".join(f"{k}={v}" for k, v in data.items() if not isinstance(v, (list, dict)))
        self.log(f"[{self.state.id}] {self.state.stage}: {kind} {detail}".rstrip())

    def _write(self, name: str, content: str) -> None:
        p = self.run_dir / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    def _meter(self, role: str, task: str | None = None, cap: float | None = None) -> Meter:
        llm = self._llm(role)
        return Meter(llm, self.budget, role, self.state.stage if self.state else None, task, cap)

    def _dev_meter(self, role: str, attempt: int, task: str | None,
                   top: bool = False) -> tuple[Meter, str | None]:
        """Meter for a coding session; picks the model-ladder rung for this attempt."""
        cap = self.cfg.cost.session_cap_usd
        ladder = self.cfg.cost.developer_ladder
        if not ladder:
            return self._meter(role, task, cap), None
        rung = len(ladder) - 1 if top else min(max(attempt, 1) - 1, len(ladder) - 1)
        spec = ladder[rung]
        key = f"ladder:{spec}"
        with self._llm_lock:
            if key not in self._llms:
                self._llms[key] = self._configure_llm(make_llm(spec, self.cfg.pricing))
        stage = self.state.stage if self.state else None
        return Meter(self._llms[key], self.budget, role, stage, task, cap), spec

    def _llm(self, role: str) -> LLM:
        assert self.budget
        with self._llm_lock:
            if role not in self._llms:
                # Share an injected/created client with the fallback role unless this role has
                # its own model configured.
                fb = role
                while fb and fb not in self._llms and fb not in self.cfg.models:
                    fb = fallback_role(fb)
                if fb and fb in self._llms and role not in self.cfg.models:
                    self._llms[role] = self._llms[fb]
                else:
                    self._llms[role] = self._configure_llm(
                        make_llm(self.cfg.model_for(role), self.cfg.pricing))
        return self._llms[role]

    # ------------------------------------------------------------ agent engines
    def _configure_llm(self, llm: LLM) -> LLM:
        if hasattr(llm, "cache") and not self.cfg.cost.prompt_cache:
            llm.cache = False
        if isinstance(llm, OpencodeLLM):
            llm.bin, llm.timeout = self.cfg.opencode.bin, self.cfg.opencode.timeout
            llm.env = {**self._oc_env(), **llm.env}
        return llm

    def _oc_model(self, role: str) -> str | None:
        r: str | None = role
        while r:
            if r in self.cfg.opencode.models:
                return self.cfg.opencode.models[r]
            r = fallback_role(r)
        return self.cfg.opencode.model or to_opencode_model(self.cfg.model_for(role))

    def _oc_env(self) -> dict[str, str]:
        """Env for opencode processes; installs the role agents into a run-local config dir
        unless the repo already ships its own (.opencode/agents/sdlc-developer.md)."""
        env = dict(self.cfg.opencode.env)
        if "OPENCODE_CONFIG_DIR" in env or (self.repo / ".opencode/agents/sdlc-developer.md").exists():
            return env
        with self._llm_lock:
            d = self.repo / HARNESS_DIR / "opencode" / (self.state.id if self.state else "default")
            if not (d / "agents" / "sdlc-developer.md").exists():
                install_opencode(d, self._opencode_files(), force=True)
        env["OPENCODE_CONFIG_DIR"] = str(d)
        return env

    def _opencode_models(self) -> dict[str, str | None]:
        roles = {a: self._oc_model(a) for a in set(AGENT_FOR_ROLE) | {
            "tech_lead", "release_manager", "integrator", "critic"} | {f"{r}_reviewer" for r in
                                                             ("correctness", "security", "tests",
                                                              "performance", "architecture")}}
        roles["oracle"] = self.cfg.opencode.model
        return roles

    def _opencode_steps(self) -> dict[str, int]:
        return {"build": self.cfg.builder_max_steps, "author": self.cfg.author_max_steps,
                "qa": max(self.cfg.probe_max_steps, 5), "critic": self.cfg.critic.max_steps}

    def _opencode_files(self) -> dict[str, str]:
        return render_opencode(self._opencode_models(), self._opencode_steps())

    def _make_agent(self, meter: Meter, ws: Workspace, system: str, max_steps: int,
                    timeout: float, model_spec: str | None = None):
        if self.cfg.engine == "opencode":
            model = (to_opencode_model(model_spec) if model_spec else None) or self._oc_model(meter.role)
            return OpencodeAgent(meter, ws.root, AGENT_FOR_ROLE.get(meter.role, "sdlc-developer"),
                                 model=model, bin=self.cfg.opencode.bin,
                                 env=self._oc_env(), timeout=self.cfg.opencode.timeout)
        agent = ExecutorAgent(meter, ws, system, max_steps, timeout)
        agent.compact_trigger_chars = self.cfg.cost.compact_trigger_chars
        return agent

    def _tasks(self) -> list[stages.Task]:
        plan = stages.Plan.model_validate_json((self.run_dir / "plan.json").read_text())
        return plan.tasks + [stages.Task(**t) for t in self.state.extra_tasks]  # type: ignore

    def _spec(self) -> stages.Spec:
        return stages.Spec.model_validate_json((self.run_dir / "spec.json").read_text())

    def _plan(self) -> stages.Plan:
        return stages.Plan.model_validate_json((self.run_dir / "plan.json").read_text())

    def _context(self) -> str:
        readme = ""
        for name in ("README.md", "README.rst", "README.txt", "README"):
            if (self.repo / name).exists():
                readme = (self.repo / name).read_text(errors="replace")
                break
        return stages.repo_context(gitops.tracked_files(self.repo), readme)

    def _drive(self) -> RunState:
        st = self.state
        assert st
        self.budget = Budget(st.max_cost_override or self.cfg.max_cost_usd, self.cfg.max_calls,
                             Usage.from_dict(st.usage))
        try:
            factory = self._ws_factory or (lambda root: make_workspace(
                self.cfg.workspace, root, self.cfg.docker_image, self.cfg.setup_command,
                self.cfg.docker_network))
            self.ws = factory(self.repo)
            while st.status == "running":
                getattr(self, f"_stage_{st.stage}")()
                self._soft_budget_gate()
                self._save()
        except (BudgetExceeded, StructuredOutputError, LLMError, OpenSpecError, RuntimeError) as e:
            st.status, st.error = "failed", f"{type(e).__name__}: {e}"
            self._event("failed", error=st.error)
            self.log(f"[{st.id}] resumable with: harness resume {st.id}")
        finally:
            if self.ws:
                self.ws.close()
            if st.status == "awaiting_approval":
                self._return_to_base()
            self._save()
        return st

    def _soft_budget_gate(self) -> None:
        st = self.state
        if (st.status == "running" and st.soft_limit_usd is not None and self.budget
                and self.budget.usage.cost_usd >= st.soft_limit_usd):
            st.status, st.pending_gate = "awaiting_approval", "budget"
            self._event("awaiting_approval", gate="budget", spent=round(self.budget.usage.cost_usd, 4),
                        soft_limit=st.soft_limit_usd)

    def _goto(self, stage: str) -> None:
        assert self.state
        self.state.stage = stage
        self._event("enter")

    def _fail(self, reason: str) -> None:
        raise RuntimeError(reason)

    # ------------------------------------------------------------ project skills
    def _skill_list(self) -> list:
        if not hasattr(self, "_skills_cache"):
            self._skills_cache = skills_mod.load(self.repo) if self.cfg.skills else []
        return self._skills_cache

    def _instructions(self) -> "skills_mod.Instructions":
        if not hasattr(self, "_instructions_cache"):
            self._instructions_cache = skills_mod.project_instructions(self.repo, self.cfg.instructions)
        return self._instructions_cache

    def _skills(self, role: str, session: bool = False) -> str:
        """Project guidance for a role: AGENTS.md (always-on rules) followed by the role's skills.

        opencode sessions already load AGENTS.md and advertise skills themselves, so they get only
        a pointer to the relevant skills, never a second copy.
        """
        opencode_session = session and self.cfg.engine == "opencode"
        out = "" if opencode_session else skills_mod.instructions_block(self._instructions())
        chain, r = [], fallback_role(role)
        while r:
            chain.append(r)
            r = fallback_role(r)
        picked = skills_mod.for_role(self._skill_list(), role, chain)
        if picked:
            out += skills_mod.pointer_block(picked) if opencode_session else skills_mod.prompt_block(picked)
        return out

    def _critic_summary(self) -> str:
        runs = sorted(self.run_dir.glob("critique_*.json"))
        if not runs:
            return "- not run"
        lines = []
        for p in runs:
            r = json.loads(p.read_text())
            lines.append(f"- cycle {r['cycle']}: {len(r['blocking'])} blocking, {len(r['minor'])} minor, "
                         f"{len(r['rejected'])} rejected by judge, {len(r['unconfirmed'])} not reproduced")
            lines += [f"  - minor: {f['title']} (`{f['repro_path']}`)" for f in r["minor"]]
        return "\n".join(lines)

    def _code_diff(self, since: str | None = None) -> str:
        """Diff for judges and reviewers.

        OpenSpec planning files are excluded (judges get the spec separately), as are lockfiles,
        generated, minified and binary files, which cost tokens without informing a review.
        ``since`` gives an incremental diff for re-reviews.
        """
        st = self.state
        assert st
        base = since or st.base_sha
        files = gitops.changed_files(self.repo, base)
        noise = [f for f in files if self._is_noise(f)]
        exclude = (["openspec"] if st.change_id else []) + noise
        d = gitops.diff(self.repo, base, exclude=exclude or None)
        if noise:
            d += (f"\n[{len(noise)} generated/lock/binary file(s) omitted from this diff: "
                  f"{', '.join(noise[:20])}{' ...' if len(noise) > 20 else ''}]\n")
        return d

    def _is_noise(self, path: str) -> bool:
        from fnmatch import fnmatch
        name = path.rsplit("/", 1)[-1]
        return any(fnmatch(path, p) or fnmatch(name, p) for p in self.cfg.cost.diff_exclude)

    def _review_diff(self) -> tuple[str, list[str] | None]:
        st = self.state
        assert st
        if self.cfg.cost.incremental_review and st.reviewed_sha and st.rework_cycle > 0 \
                and st.reviewed_sha != gitops.head_sha(self.repo):
            return self._code_diff(since=st.reviewed_sha), st.accepted_findings or None
        return self._code_diff(), None

    def _run_tests(self, label: str) -> tuple[bool, str]:
        cmd = self.state.test_command  # type: ignore
        if not cmd:
            return True, "(no test command configured)"
        r = self.ws.run(cmd, timeout=self.cfg.test_timeout)  # type: ignore
        report = f"$ {cmd}\nexit code: {r.returncode}\n{r.output[-8000:]}"
        self._write(f"tests/{label}.txt", report)
        return r.ok, report

    # ------------------------------------------------------------ stages
    def _stage_spec(self) -> None:
        st = self.state
        assert st
        spec = stages.write_spec(self._meter(self._role("product_manager", "planner")), st.intent,
                                 self._context() + self._skills(self._role("product_manager", "planner")))
        self._write("spec.json", stages.dump(spec))
        self._write("spec.md", stages.spec_md(spec))
        self._event("artifact", file="spec.md", criteria=len(spec.acceptance_criteria))
        self._goto("plan")

    def _stage_plan(self) -> None:
        st = self.state
        assert st
        spec, ctx = self._spec(), self._context() + self._skills(self._role("architect", "planner"))
        feedback: list[str] | None = None
        plan = None
        for rev in range(self.cfg.plan_revisions + 1):
            plan = stages.write_plan(self._meter(self._role("architect", "planner")), spec, ctx,
                                     self.cfg.test_command, feedback)
            if self.cfg.plan_revisions == 0:
                break
            review = self._plan_review(lambda m, p=plan: stages.review_plan(m, spec, p),
                                       f"plan_review_{rev}")
            self._write(f"plan_review_{rev}.json", stages.dump(review))
            self._event("plan_review", revision=rev, approved=review.approved,
                        issues=len(review.issues))
            if review.approved:
                break
            feedback = review.issues
        assert plan
        st.test_command = self.cfg.test_command or plan.test_command
        self._write("plan.json", stages.dump(plan))
        self._write("plan.md", stages.plan_md(plan))
        self._event("artifact", file="plan.md", tasks=len(plan.tasks), test_command=st.test_command)
        self._goto("build")

    def _stage_build(self) -> None:
        st = self.state
        assert st
        if self.team.enabled:
            return self._build_team()
        if st.change_id:
            return self._build_openspec()
        spec, plan, tasks = self._spec(), self._plan(), self._tasks()
        while st.task_index < len(tasks):
            task = tasks[st.task_index]
            while st.attempt <= self.cfg.task_attempts:
                meter, rung = self._dev_meter("builder", st.attempt, task.id)
                self._event("task", id=task.id, attempt=st.attempt, model=rung or meter.name)
                agent = self._make_agent(meter, self.ws, BUILDER_SYSTEM,  # type: ignore
                                         self.cfg.builder_max_steps, self.cfg.command_timeout, rung)
                (self.run_dir / "build").mkdir(exist_ok=True)
                res = agent.run(stages.build_prompt(spec, plan, task, st.completed, st.feedback)
                                + self._critic_context(task.id + task.title + task.description)
                                + self._skills("builder", session=True),
                                self.run_dir / "build" / f"{task.id}-a{st.attempt}.jsonl")
                ok, report = self._verify_task(task)
                self._event("task_result", id=task.id, agent=res.status, steps=res.steps, verified=ok)
                if ok:
                    sha = gitops.commit_all(self.repo, f"harness({st.id}): {task.title}\n\n"
                                                       f"Task {task.id}. Run artifacts in "
                                                       f".harness/runs/{st.id}/")
                    st.completed.append(f"{task.id}: {task.title}" + (f" ({sha[:8]})" if sha else ""))
                    st.task_index, st.attempt, st.feedback = st.task_index + 1, 1, None
                    self._save()
                    break
                st.feedback = (f"Verification failed after your last attempt "
                               f"(agent status: {res.status}).\n{report[-6000:]}")
                st.attempt += 1
                self._save()
            else:
                self._fail(f"task {task.id!r} failed verification after "
                           f"{self.cfg.task_attempts} attempts; uncommitted changes left on "
                           f"branch {st.branch} for inspection")
        self._goto("evaluate")

    def _verify_task(self, task: stages.Task, ws: Workspace | None = None,
                     repo: Path | None = None) -> tuple[bool, str]:
        st = self.state
        assert st
        ws, repo = ws or self.ws, repo or self.repo
        changed = [l[3:].strip() for l in gitops.git(repo, "status", "--porcelain").splitlines()]
        if changed and is_docs_only(changed, self.cfg.gates):
            return True, "docs-only change; tests skipped"
        reports = []
        for cmd in dict.fromkeys(c for c in (task.verify, st.test_command) if c):
            r = ws.run(cmd, timeout=self.cfg.test_timeout)  # type: ignore
            reports.append(f"$ {cmd}\nexit code: {r.returncode}\n{r.output[-4000:]}")
            if not r.ok:
                return False, "\n\n".join(reports)
        return True, "\n\n".join(reports) or "(no verify command)"

    def _stage_evaluate(self) -> None:
        st = self.state
        assert st
        spec, cycle = self._spec(), st.rework_cycle
        if st.change_id:
            prog = self._os().apply_info(st.change_id).get("progress", {})
            if prog.get("remaining"):
                self._fail(f"{prog['remaining']} OpenSpec tasks still unchecked")
        files = gitops.changed_files(self.repo, st.base_sha)
        if not files:
            self._fail("build produced no changes")
        if is_docs_only(files, self.cfg.gates):
            tests_ok, report = True, "docs-only change; test suite skipped"
        else:
            tests_ok, report = self._run_tests(f"evaluate_{cycle}")
        qa = ""
        if self.cfg.probe_max_steps > 0:
            probe = self._make_agent(self._meter(self._role("qa", "evaluator")), self.ws, PROBE_SYSTEM,  # type: ignore
                                  self.cfg.probe_max_steps, self.cfg.command_timeout)
            criteria = "\n".join(f"- {c}" for c in spec.acceptance_criteria)
            res = probe.run(f"# Change under test\n{spec.title}: {spec.summary}\n\n"
                            f"# Acceptance criteria\n{criteria}\n\n# Files changed\n"
                            f"{gitops.diff_stat(self.repo, st.base_sha)}\n\nVerify the change."
                            + self._skills(self._role("qa", "evaluator"), session=True),
                            self.run_dir / f"qa_{cycle}.jsonl")
            qa = f"QA agent summary:\n{res.notes}\n\nQA session log:\n{transcript_digest(res.messages)}"
            # The QA agent must not leave changes behind.
            gitops.git(self.repo, "checkout", "--", ".")
            gitops.git(self.repo, "clean", "-fdq")
        ev = self._judge(spec, self._code_diff(), report, qa)
        # Ground truth overrides the judge.
        if not tests_ok:
            ev.passed = False
            ev.bugs.insert(0, f"Test suite fails:\n{report[-3000:]}")
        if any(not c.met for c in ev.criteria):
            ev.passed = False
        self._write(f"evaluation_{cycle}.json", stages.dump(ev))
        self._write(f"evaluation_{cycle}.md", stages.evaluation_md(ev))
        self._event("evaluation", passed=ev.passed, tests_ok=tests_ok, bugs=len(ev.bugs))
        if ev.passed:
            self._goto("review")
        else:
            unmet = [f"Unmet criterion: {c.criterion} ({c.evidence})" for c in ev.criteria if not c.met]
            self._rework("evaluation", ev.bugs + unmet)

    def _stage_review(self) -> None:
        st = self.state
        assert st
        if self.team.enabled:
            return self._review_team()
        diff, prior = self._review_diff()
        rv = stages.review_code(self._meter("reviewer"), self._spec(), diff, prior=prior,
                                guidance=self._skills("reviewer"))
        st.reviewed_sha = gitops.head_sha(self.repo)
        st.accepted_findings = [f"{f.issue} {f.suggestion}".strip() for f in rv.blocking()]
        self._write(f"review_{st.rework_cycle}.json", stages.dump(rv))
        self._write(f"review_{st.rework_cycle}.md", stages.review_md(rv))
        blocking = rv.blocking()
        self._event("review", verdict=rv.verdict, blocking=len(blocking), findings=len(rv.findings))
        if blocking:
            self._rework("review", [f"[{f.severity}] {f.file or ''} {f.issue} {f.suggestion}".strip()
                                    for f in blocking])
        else:
            self._goto(self._after_review())

    def _rework(self, source: str, items: list[str]) -> None:
        st = self.state
        assert st
        if st.rework_cycle >= self.cfg.rework_cycles:
            self._fail(f"{source} still failing after {self.cfg.rework_cycles} rework cycles; "
                       f"see artifacts in {self.run_dir}")
        st.rework_cycle += 1
        st.attempt, st.feedback = 1, None
        if st.change_id:
            self._rework_openspec(source, items)
            self._event("rework", source=source, items=len(items), cycle=st.rework_cycle)
            self._goto("build")
            return
        task = stages.Task(id=f"fix-{st.rework_cycle}-{source}",
                           title=f"Address {source} findings (cycle {st.rework_cycle})",
                           description="Fix every issue below. Add or adjust tests that would have "
                                       "caught them.\n" + "\n".join(f"- {i}" for i in items))
        st.extra_tasks.append(task.model_dump())
        st.attempt, st.feedback = 1, None
        self._event("rework", source=source, items=len(items), cycle=st.rework_cycle)
        self._goto("build")

    def _stage_gate(self) -> None:
        st = self.state
        assert st
        files = gitops.changed_files(self.repo, st.base_sha)
        risk = assess(files, gitops.lines_changed(self.repo, st.base_sha), self.cfg.gates)
        self._write("gate.json", json.dumps({"tier": risk.tier, "reasons": risk.reasons,
                                             "files": files}, indent=2))
        if self.team.enabled and self.team.release_notes:
            self._release_notes()
        self._write("summary.md", self._summary(risk.tier, risk.reasons))
        self._event("gate", tier=risk.tier)
        if risk.needs_human():
            st.status, st.pending_gate = "awaiting_approval", "merge"
            self._event("awaiting_approval", gate="merge", reasons=risk.reasons)
            if self.cfg.pr.enabled and self.cfg.pr.draft_for_approval:
                self._ship_pr(draft=True)      # the PR review becomes the human gate
            return
        self._finish(merge=may_auto_merge(risk, self.cfg.gates))

    def _finish(self, merge: bool) -> None:
        st = self.state
        assert st
        target = self.cfg.pr.base or st.base_branch
        if merge and self.cfg.gates.is_protected(target):
            self._event("merge_blocked", branch=target,
                        reason="protected branch: merging is a manual step on the pull request")
            self.log(f"[{st.id}] not merging into protected branch {target!r}: merge the PR yourself")
            merge = False
        if gitops.current_branch(self.repo) != st.branch:
            gitops.checkout(self.repo, st.branch)
        if st.change_id and self.cfg.openspec_archive:
            self._archive_openspec()
            gate_file = self.run_dir / "gate.json"
            if gate_file.exists():
                g = json.loads(gate_file.read_text())
                self._write("summary.md", self._summary(g["tier"], g["reasons"]))
        if self.cfg.pr.enabled:
            # Merging happens on the forge, after CI and review; never locally in PR mode.
            self._ship_pr(draft=False, auto_merge=merge and self.cfg.pr.github_auto_merge)
            st.outcome = "pr_opened" if st.pr_url else "ready_for_pr"
        elif merge:
            gitops.merge(self.repo, st.base_branch, st.branch,
                         f"Merge {st.branch}: {self._spec().title}")
            st.outcome = "merged"
        else:
            st.outcome = "ready_for_pr"
        st.stage, st.status = "done", "succeeded"
        self._event("done", outcome=st.outcome, branch=st.branch, pr=st.pr_url)
        self._return_to_base()

    def _return_to_base(self) -> None:
        """Leave the user on the branch they started from, so the next run branches from it."""
        st = self.state
        try:
            if gitops.current_branch(self.repo) != st.base_branch and gitops.is_clean(self.repo):
                gitops.checkout(self.repo, st.base_branch)
        except gitops.GitError as e:
            self._event("checkout_base_failed", error=str(e)[:300])

    def _summary(self, tier: str, reasons: list[str]) -> str:
        st = self.state
        assert st
        spec = self._spec()
        crit = "\n".join(f"- [x] {c}" for c in spec.acceptance_criteria)
        usage = self.budget.usage.to_dict() if self.budget else {}
        return (f"# {spec.title}\n\n{spec.summary}\n\n## Acceptance criteria\n{crit}\n\n"
                f"## Tasks\n" + "\n".join(f"- {c}" for c in st.completed) +
                f"\n\n## Changes\n```\n{gitops.diff_stat(self.repo, st.base_sha)}```\n\n"
                f"## Risk: {tier}\n" + "\n".join(f"- {r}" for r in reasons) +
                (f"\n\n## Critic\n" + self._critic_summary() if self.cfg.critic.enabled else "") +
                (f"\n\n## OpenSpec\n- change: `{st.change_id}`\n- archived as: "
                 f"`{st.archived_as or 'not archived'}`" if st.change_id else "") +
                f"\n\n## Run\n- id: `{st.id}`\n- branch: `{st.branch}` (base `{st.base_branch}`)\n"
                f"- rework cycles: {st.rework_cycle}\n- model calls: {usage.get('calls')}, "
                f"cost ${usage.get('cost_usd', 0):.2f}, prompt-cache hit rate "
                f"{usage.get('cache_hit_rate', 0):.0%}\n\n"
                f"Artifacts: `.harness/runs/{st.id}/` (spec, plan, transcripts, evaluation, review)\n"
                + (f"\n---\n\n{(self.run_dir / 'release_notes.md').read_text()}"
                   if (self.run_dir / "release_notes.md").exists() else ""))


__all__ = ["Harness", "RunState", "ROLES"]
