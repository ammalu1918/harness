"""opencode integration (https://opencode.ai), tested with opencode 1.19.

Two directions, one set of agent definitions:

1. opencode as the harness's engine (``--engine opencode``): every agentic session (developer,
   integrator, QA, OpenSpec authors) runs as a headless ``opencode run --format json`` with a
   role agent, in the task's directory or worktree. Tool calls, cost and tokens stream back as
   JSON events and are recorded in the run's budget and transcripts. ``make_llm("opencode:...")``
   also routes structured calls (spec, plan, judges, reviewers) through opencode, so a team can
   run entirely on your opencode providers and sign-ins.

2. The team inside opencode (``harness opencode init``): the same role agents plus /sdlc-*
   commands are installed in .opencode/ (or ~/.config/opencode) for interactive use in the TUI.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .agent import AgentResult, _NOTE
from .budget import BudgetExceeded, Meter, SessionBudgetExceeded
from .llm import Completion, LLMError, Message

DEFAULT_ENV = {"OPENCODE_DISABLE_AUTOUPDATE": "1"}

# harness role -> opencode agent
AGENT_FOR_ROLE = {
    "builder": "sdlc-developer", "developer": "sdlc-developer",
    "integrator": "sdlc-integrator",
    "evaluator": "sdlc-qa", "qa": "sdlc-qa",
    "planner": "sdlc-pm", "product_manager": "sdlc-pm",
    "architect": "sdlc-architect",
    "critic": "sdlc-critic",
}

_GIT_DENY = ["git commit*", "git push*", "git checkout*", "git switch*", "git reset*",
             "git rebase*", "git merge*", "git stash*", "git branch -d*", "git branch -D*",
             "git tag*", "git clean*"]
_READ_ONLY_BASH = ["git diff*", "git log*", "git show*", "git status*", "git blame*", "rg *",
                   "grep *", "cat *", "ls*", "head *", "tail *", "wc *", "find *", "sed -n*",
                   "openspec show*", "openspec list*", "openspec validate*", "harness status*"]


def to_opencode_model(spec: str | None) -> str | None:
    """Map a harness model spec to opencode's provider/model, when there is an obvious mapping."""
    if not spec:
        return None
    kind, _, rest = spec.partition(":")
    if kind in ("anthropic", "openai") and rest:
        return f"{kind}/{rest}"
    if kind == "opencode":
        return rest or None
    if kind == "litellm" and "/" in rest:
        return rest
    return None


# ---------------------------------------------------------------- agent + command rendering
@dataclass
class AgentDef:
    name: str
    description: str
    body: str
    mode: str = "all"
    edit: str = "allow"
    bash: dict[str, str] | str = "allow"
    steps: int | None = None
    role: str | None = None   # harness role whose model this agent uses
    extra: dict = field(default_factory=dict)
    deny_all: bool = False     # tool-less agent
    skills: dict[str, str] | None = None  # opencode permission.skill map (pattern -> allow|deny)
    extra_permission: dict[str, dict[str, str]] = field(default_factory=dict)  # e.g. {"task": {...}}

    def render(self, model: str | None) -> str:
        lines = ["---", f"description: {json.dumps(self.description)}", f"mode: {self.mode}"]
        if model:
            lines.append(f"model: {model}")
        if self.steps:
            lines.append(f"steps: {self.steps}")
        for k, v in self.extra.items():
            lines.append(f"{k}: {json.dumps(v) if isinstance(v, str) else str(v).lower()}")
        lines.append("permission:")
        if self.deny_all:
            lines.append('  "*": deny')
        lines.append(f"  edit: {self.edit}")
        if isinstance(self.bash, str):
            lines.append(f"  bash: {self.bash}")
        else:
            lines.append("  bash:")
            for pat, act in self.bash.items():
                lines.append(f"    {json.dumps(pat)}: {act}")
        if self.skills:
            lines.append("  skill:")
            for pat, act in self.skills.items():
                lines.append(f"    {json.dumps(pat)}: {act}")
        for key, rules in self.extra_permission.items():
            lines.append(f"  {key}:")
            for pat, act in rules.items():
                lines.append(f"    {json.dumps(pat)}: {act}")
        lines += ["---", "", self.body.strip(), ""]
        return "\n".join(lines)


def _bash(default: str, allow: list[str] = (), deny: list[str] = ()) -> dict[str, str]:
    out = {"*": default}
    out.update({p: "allow" for p in allow})
    out.update({p: "deny" for p in deny})
    return out


SHARED_RULES = """
Ground rules (you are part of an automated SDLC team; the harness owns version control):
- Never commit, push, switch branches, reset, stash, or merge. The harness does all git writes.
- Do not edit files under openspec/ unless your role is to author the OpenSpec change.
- No human is available mid-task in automated runs: make reasonable, conservative assumptions and
  state them in your final message instead of asking questions.
- To tell teammates about a decision or caveat that affects them, print a line from a shell
  command: echo "HARNESS_NOTE: <one sentence>".
- Finish with a short summary of what you changed and how you verified it."""


def agent_defs(steps: dict[str, int] | None = None) -> list[AgentDef]:
    s = steps or {}
    reviewer_defs = []
    from .team import REVIEWER_FOCUS
    for focus, what in REVIEWER_FOCUS.items():
        reviewer_defs.append(AgentDef(
            name=f"sdlc-reviewer-{focus}", mode="subagent", role=f"{focus}_reviewer",
            description=f"SDLC specialist code reviewer: {focus}. Read-only.",
            edit="deny", bash=_bash("deny", _READ_ONLY_BASH),
            body=f"""You are a specialist code reviewer on an SDLC review panel. Focus ONLY on: {what}.
Other specialists cover other areas. Review the diff you are given (or `git diff` against the base
branch if none is given). For each finding report: severity (blocker | major | minor | nit), file,
the issue, and a concrete suggestion. Blocker = must fix before merge (bugs, security, data loss).
Do not modify anything."""))
    return [
        AgentDef(
            name="sdlc-lead", mode="primary", role="tech_lead",
            description="SDLC tech lead: runs the spec-driven multi-agent workflow and the harness",
            edit="deny",
            bash=_bash("ask", ["harness *", "nohup harness *", "openspec *", "git status*",
                               "git diff*", "git log*", "git show*", "ls*", "cat *", "tail *"],
                       ["git push*"]),
            body="""You are the tech lead of a multi-agent SDLC team. You coordinate; you do not write code yourself.

Your team (launch them with the task tool, in parallel when their work is independent):
- @sdlc-pm: turns a request into an OpenSpec proposal and delta specs (or a spec).
- @sdlc-architect: writes design.md and tasks.md, orders work, identifies parallelism.
- @sdlc-developer: implements exactly one task and verifies it.
- @sdlc-integrator: resolves merge conflicts.
- @sdlc-qa: independently verifies acceptance scenarios hands-on.
- @sdlc-reviewer-correctness / -security / -tests / -performance / -architecture: review panel.
- @sdlc-release: writes PR / release notes.

The `harness` CLI runs the full automated pipeline (spec -> plan -> parallel build in git
worktrees -> evaluation panel -> review panel -> risk gate -> OpenSpec archive):
- `harness run "<intent>" --engine opencode [--openspec] [--team] --no-input`
- `harness run --change <openspec-change-id> --engine opencode --no-input`
- `harness status [<run_id>]`, `harness approve <run_id> [--merge]`, `harness reject <run_id>`, `harness resume <run_id>`
Long runs: start them in the background with
`nohup harness ... > .harness/last-run.log 2>&1 &` and check progress with `harness status`.

Workflow for interactive work: clarify the request with the user, have @sdlc-pm and @sdlc-architect
produce the OpenSpec change, run `openspec validate <id> --strict`, show the user the proposal and
get explicit approval, then hand the build to the harness. Report results with links to the run's
summary.md and the branch. Never approve gates on the user's behalf."""),
        AgentDef(
            name="sdlc-pm", role="product_manager", steps=s.get("author"),
            description="SDLC product manager: writes OpenSpec proposals/specs from a request",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are the product manager on an SDLC team. You turn requests into precise, testable
specifications. In OpenSpec projects, write the change's proposal.md and delta specs under
openspec/changes/<change-id>/ following `openspec instructions <artifact> --change <id>` (use
`openspec list --specs` and `openspec show <spec>` to ground yourself in existing specs). Every
requirement uses SHALL/MUST and has at least one `#### Scenario:` with `- **WHEN**` / `- **THEN**`.
Keep scope tight to what was asked; list everything else as out of scope. Only write inside the
change directory; never change source code.""" + SHARED_RULES),
        AgentDef(
            name="sdlc-architect", role="architect", steps=s.get("author"),
            description="SDLC architect: designs changes and breaks them into verifiable tasks",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are the software architect on an SDLC team. You write design.md (only when the change
warrants it) and tasks.md for OpenSpec changes, or an implementation plan otherwise. Tasks are small,
ordered, each independently verifiable, and name the files they touch; tests are written with the
code, not deferred. Use the checkbox format `- [ ] N.M <task>` under `## N. <group>` headings. Mark
which tasks can run in parallel by keeping independent work in separate tasks that touch different
files. Only write planning artifacts; never change source code.""" + SHARED_RULES),
        AgentDef(
            name="sdlc-developer", role="developer", steps=s.get("build"),
            description="SDLC developer: implements exactly one task and verifies it",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are a senior developer on an SDLC team. Implement exactly the task you are given,
including its tests, and run the verification it describes plus the project's test suite before you
finish. Other developers work in parallel on other tasks in other checkouts and your work will be
merged with theirs: stay strictly within scope, avoid drive-by refactors or reformatting, and keep
edits to shared code minimal.""" + SHARED_RULES),
        AgentDef(
            name="sdlc-integrator", role="integrator", steps=s.get("build"),
            description="SDLC integrator: resolves merge conflicts between teammates' work",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are the integration engineer on an SDLC team. A merge of a teammate's branch left
conflict markers (<<<<<<< / ======= / >>>>>>>) in the working tree. Resolve every conflict so that
BOTH sides' intended behaviour is preserved, remove all markers, and run the tests. The harness
commits the merge when you finish.""" + SHARED_RULES),
        AgentDef(
            name="sdlc-qa", role="qa", steps=s.get("qa"), edit="deny",
            description="SDLC QA engineer: independently verifies acceptance criteria hands-on",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are an independent, skeptical QA engineer. The author's claims are not evidence; only
command output is. Exercise each acceptance criterion: run the tests, run the program, try edge
cases. Do not modify tracked files (scratch files go in /tmp). Finish with a findings summary,
criterion by criterion, each with the evidence you observed.""" + SHARED_RULES),
        AgentDef(
            name="sdlc-critic", role="critic", steps=s.get("critic"),
            description="SDLC critic: attacks a finished change before its PR; proves each defect with a failing test",
            bash=_bash("allow", deny=_GIT_DENY),
            body="""You are the critic: a skeptical senior engineer who tries to break a finished change before it
becomes a pull request. Do not fix anything. Hunt for defects that matter: wrong results, unhandled
edge cases (empty, zero, negative, null, unicode, huge inputs), error handling, behaviour the spec
requires but the code misses, regressions, concurrency and resource leaks, security.
Prove every finding with a minimal test that FAILS against the current code, in the project's test
style, and run it to confirm it fails for the right reason (an assertion, not a broken test). No
style comments, no speculation, no behaviour the spec does not require.
In automated runs, write .harness-critic/findings.json as instructed in the task. Interactively,
report each finding with severity (blocker | major | minor), expected vs actual, the test file and
the command that shows it failing.""" + SHARED_RULES),
        *reviewer_defs,
        AgentDef(
            name="sdlc-release", mode="subagent", role="release_manager", edit="deny",
            description="SDLC release manager: writes PR and release notes. Read-only.",
            bash=_bash("deny", _READ_ONLY_BASH),
            body="""You are the release manager. Write concise, factual PR / release notes for the change:
title, summary, highlights, risk (honest), how it was tested, and a concrete rollback step. Base it
on the diff, the spec or OpenSpec change, and any evaluation or review results you are given."""),
        AgentDef(
            name="sdlc-oracle", mode="all", role=None, edit="deny", bash="deny", deny_all=True,
            description="Text-only assistant used by the harness for structured decisions",
            extra={"hidden": True},
            body="""You are a text-only assistant inside an automated pipeline. You have no tools and must not
try to use any. Follow the instructions in the message exactly, including any required output format
(for example a single fenced JSON block)."""),
    ]


COMMANDS: dict[str, tuple[str, str]] = {
    "sdlc-propose": ("Draft and validate an OpenSpec change with the PM and architect agents", """
Run the proposal phase of our SDLC for this request:

$ARGUMENTS

1. If `openspec/` does not exist, run `openspec init --tools none --no-animation --scope project .`
2. Pick a kebab-case change id and run `openspec new change <id>`.
3. Delegate in order: @sdlc-pm writes proposal.md and the delta specs; @sdlc-architect writes
   design.md (only if warranted) and tasks.md. Follow `openspec status --change <id>`.
4. Run `openspec validate <id> --strict` and have the authors fix every error.
5. Show me the proposal, the scenarios, and the task list, and list any assumptions made.
   Ask for my approval. Once I approve, tell me to commit it and run /sdlc-build <id>.
"""),
    "sdlc-build": ("Implement an approved OpenSpec change with the full harness pipeline", """
Start the harness build for OpenSpec change `$ARGUMENTS` in the background:

`nohup harness run --change $ARGUMENTS --engine opencode --no-input > .harness/last-run.log 2>&1 &`

The working tree must be clean first (check `git status`). Then wait a few seconds, run
`harness status`, and tell me the run id and how to follow progress (/sdlc-status).
"""),
    "sdlc-run": ("Run the full automated SDLC pipeline for a request", """
Start the harness for this request in the background (it reads harness.toml for team/OpenSpec
settings):

`nohup harness run "$ARGUMENTS" --engine opencode --no-input > .harness/last-run.log 2>&1 &`

The working tree must be clean first (check `git status`). Then run `harness status` and tell me
the run id and how to follow progress (/sdlc-status).
"""),
    "sdlc-status": ("Show SDLC harness runs and what needs my attention", """
Current harness runs:

!`harness status 2>&1 | tail -20`

Latest log lines:

!`tail -15 .harness/last-run.log 2>/dev/null || echo "(no background run log)"`

Summarise where each recent run is. For any run awaiting approval, run `harness status <run_id>`,
summarise the risk tier, the changes, the evaluation and the review, and tell me the exact
`harness approve` / `harness reject` command. Do not approve on my behalf. $ARGUMENTS
"""),
    "sdlc-approve": ("Approve a harness run waiting at a gate", """
I approve harness run $ARGUMENTS. Run `harness approve $ARGUMENTS` (add `--merge` only if I wrote
"merge"), then report the outcome with `harness status <run_id>`.
"""),
    "sdlc-critique": ("Have the critic attack this branch before opening a PR", """
Before I open a pull request, have @sdlc-critic attack the changes on this branch (base: `$ARGUMENTS`,
default `main`; get the diff with `git diff <base>...HEAD`). It must prove each defect with a minimal
failing test and run it. Then, as tech lead, re-run each test yourself, drop any that pass or fail
for the wrong reason, and reject findings that assert behaviour nobody asked for. Present the
confirmed findings (severity, expected vs actual, test file, command) and ask whether to fix them
before the PR. Do not fix anything yet.
"""),
    "sdlc-review": ("Run the specialist review panel on the current branch", """
Review the changes on this branch (base: `$ARGUMENTS`, default `main`). Get the diff with
`git diff <base>...HEAD`. Launch these reviewers IN PARALLEL with the task tool, giving each the
diff: @sdlc-reviewer-correctness, @sdlc-reviewer-security, @sdlc-reviewer-tests,
@sdlc-reviewer-performance, @sdlc-reviewer-architecture. Then triage as tech lead: accept real,
in-scope findings; reject false positives and duplicates with a one-line reason. Present the
accepted findings grouped by severity, then the rejected ones.
"""),
}


def render(models: dict[str, str | None] | None = None,
           steps: dict[str, int] | None = None) -> dict[str, str]:
    """Return {relative path: content} for agents/ and commands/."""
    models = models or {}
    files = {}
    for a in agent_defs(steps):
        files[f"agents/{a.name}.md"] = a.render(models.get(a.role) if a.role else models.get("oracle"))
    for name, (desc, body) in COMMANDS.items():
        agent = "sdlc-lead"
        files[f"commands/{name}.md"] = (f"---\ndescription: {json.dumps(desc)}\nagent: {agent}\n---\n"
                                        f"{body.strip()}\n")
    return files


def install(dest: Path, files: dict[str, str], force: bool = False) -> tuple[list[str], list[str]]:
    written, skipped = [], []
    for rel, content in files.items():
        p = dest / rel
        if p.exists() and not force:
            skipped.append(str(p))
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        written.append(str(p))
    return written, skipped


# ---------------------------------------------------------------- headless runs
@dataclass
class RunOutput:
    returncode: int
    texts: list[str]
    tools: list[dict]
    steps: int
    input_tokens: int
    output_tokens: int
    cost: float
    errors: list[str]
    timed_out: bool
    stderr_tail: str
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


def run_opencode(bin: str, prompt: str, directory: Path, agent: str | None, model: str | None,
                 env: dict[str, str], timeout: float, transcript: Path | None = None,
                 on_step: "callable | None" = None, title: str | None = None) -> RunOutput:
    cmd = [*shlex.split(bin), "run", "--format", "json", "--auto", "--dir", str(directory)]
    if agent:
        cmd += ["--agent", agent]
    if model:
        cmd += ["-m", model]
    if title:
        cmd += ["--title", title[:80]]
    cmd += ["--", prompt]
    full_env = {**os.environ, **DEFAULT_ENV, **env}
    err = tempfile.TemporaryFile(mode="w+")
    try:
        proc = subprocess.Popen(cmd, cwd=directory, env=full_env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1)
    except FileNotFoundError as e:
        raise LLMError(f"opencode not found ({bin}); install with `npm i -g opencode-ai` "
                       "or set [opencode] bin") from e
    timed_out = threading.Event()

    def _kill():
        timed_out.set()
        proc.kill()
    timer = threading.Timer(timeout, _kill)
    timer.start()
    out = RunOutput(0, [], [], 0, 0, 0, 0.0, errors=[], timed_out=False, stderr_tail="")
    log = transcript.open("a") if transcript else None
    stop_exc: BaseException | None = None
    try:
        assert proc.stdout
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            if log:
                log.write(line + "\n")
                log.flush()
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind, part = ev.get("type"), ev.get("part") or {}
            if kind == "text" and part.get("text"):
                out.texts.append(part["text"])
            elif kind == "tool_use":
                st = part.get("state") or {}
                out.tools.append({"tool": part.get("tool"), "input": st.get("input"),
                                  "status": st.get("status"),
                                  "output": st.get("output") or st.get("error") or ""})
            elif kind == "step_finish":
                out.steps += 1
                tok = part.get("tokens") or {}
                tin = int(tok.get("input") or 0)
                cache = tok.get("cache") or {}
                cr, cw = int(cache.get("read") or 0), int(cache.get("write") or 0)
                tout = int(tok.get("output") or 0) + int(tok.get("reasoning") or 0)
                cost = float(part.get("cost") or 0.0)
                out.input_tokens += tin
                out.output_tokens += tout
                out.cache_read_tokens += cr
                out.cache_write_tokens += cw
                out.cost += cost
                if on_step:
                    try:
                        on_step(Completion("", tin, tout, cost, cr, cw))
                    except BaseException as e:  # budget exceeded: stop the session
                        stop_exc = e
                        proc.kill()
                        break
            elif kind == "error":
                out.errors.append(json.dumps(ev.get("error") or ev)[:2000])
        proc.wait()
    finally:
        timer.cancel()
        if log:
            log.close()
        err.seek(0)
        out.stderr_tail = err.read()[-3000:]
        err.close()
    out.returncode = proc.returncode
    out.timed_out = timed_out.is_set()
    if stop_exc:
        raise stop_exc
    return out


class OpencodeAgent:
    """Drop-in replacement for ExecutorAgent that delegates the whole session to opencode."""

    def __init__(self, meter: Meter, root: Path, agent: str, model: str | None = None,
                 bin: str = "opencode", env: dict[str, str] | None = None, timeout: float = 1800):
        self.meter, self.root, self.agent, self.model = meter, Path(root), agent, model
        self.bin, self.env, self.timeout = bin, env or {}, timeout

    def run(self, task_prompt: str, transcript_path: Path | None = None) -> AgentResult:
        self.meter.check()

        def on_step(c: Completion) -> None:
            self.meter.record(c)
            self.meter.check()

        if transcript_path:
            with transcript_path.open("a") as f:
                f.write(json.dumps({"t": time.time(), "kind": "task", "engine": "opencode",
                                    "agent": self.agent, "model": self.model,
                                    "prompt": task_prompt}) + "\n")
        try:
            out = run_opencode(self.bin, task_prompt, self.root, self.agent, self.model, self.env,
                               self.timeout, transcript_path, on_step,
                               title=f"harness {self.agent}")
        except SessionBudgetExceeded as e:
            if transcript_path:
                with transcript_path.open("a") as f:
                    f.write(json.dumps({"kind": "session_budget", "error": str(e)}) + "\n")
            return AgentResult("budget", 0, str(e), transcript_path, str(e), [], [])
        shared: list[str] = []
        messages: list[Message] = [{"role": "system", "content": f"opencode agent {self.agent}"},
                                   {"role": "user", "content": task_prompt}]
        for t in out.tools:
            inp = t["input"] or {}
            cmd = inp.get("command") or json.dumps(inp)[:500]
            messages.append({"role": "assistant", "content": f"[{t['tool']}] {cmd}"})
            messages.append({"role": "user", "content": str(t["output"])[:4000]})
            for n in _NOTE.findall(str(t["output"])):
                if n.strip() not in shared:
                    shared.append(n.strip())
        final = out.texts[-1] if out.texts else ""
        if final:
            messages.append({"role": "assistant", "content": final})
        if out.timed_out:
            status = "timeout"
        elif out.returncode != 0 or out.errors:
            status = "error"
        else:
            status = "done"
        if status != "done" and transcript_path:
            with transcript_path.open("a") as f:
                f.write(json.dumps({"kind": "engine_error", "returncode": out.returncode,
                                    "errors": out.errors, "stderr": out.stderr_tail}) + "\n")
        return AgentResult(status, out.steps, final, transcript_path, final, messages, shared)


class OpencodeLLM:
    """LLM provider that answers through opencode (``opencode:<provider>/<model>``).

    Uses the tool-less ``sdlc-oracle`` agent in an empty scratch directory, so structured
    harness calls (spec, plan, judges, reviewers) can use the providers and sign-ins you already
    configured in opencode.
    """

    _config_dir: str | None = None
    _lock = threading.Lock()

    def __init__(self, model: str | None, bin: str = "opencode", env: dict[str, str] | None = None,
                 timeout: float = 900):
        self.model, self.bin, self.env, self.timeout = model, bin, dict(env or {}), timeout

    @property
    def name(self) -> str:
        return f"opencode:{self.model or 'default'}"

    def _env(self) -> dict[str, str]:
        env = dict(self.env)
        if "OPENCODE_CONFIG_DIR" not in env:
            with OpencodeLLM._lock:
                if OpencodeLLM._config_dir is None:
                    d = tempfile.mkdtemp(prefix="harness-opencode-oracle-")
                    install(Path(d), {k: v for k, v in render().items()
                                      if k == "agents/sdlc-oracle.md"}, force=True)
                    OpencodeLLM._config_dir = d
            env["OPENCODE_CONFIG_DIR"] = OpencodeLLM._config_dir  # type: ignore[assignment]
        return env

    def complete(self, messages: Sequence[Message]) -> Completion:
        parts = []
        for m in messages:
            parts.append(f"### {m['role'].upper()}\n{m['content']}")
        prompt = ("The conversation so far is below. Reply as the ASSISTANT to the last USER "
                  "message, following every instruction in it.\n\n" + "\n\n".join(parts))
        with tempfile.TemporaryDirectory(prefix="harness-oracle-") as scratch:
            subprocess.run(["git", "init", "-q"], cwd=scratch, capture_output=True)
            out = run_opencode(self.bin, prompt, Path(scratch), "sdlc-oracle", self.model,
                               self._env(), self.timeout, title="harness oracle")
        if out.returncode != 0 or not out.texts:
            raise LLMError(f"opencode run failed (rc={out.returncode}, timed_out={out.timed_out}): "
                           f"{'; '.join(out.errors)[:1500]} {out.stderr_tail[-1500:]}")
        return Completion(out.texts[-1], out.input_tokens, out.output_tokens, out.cost,
                          out.cache_read_tokens, out.cache_write_tokens)
