"""Stage schemas, prompts, and markdown renderers.

Each stage produces a validated, version-controllable artifact that the next stage reads:
    intent.md -> spec.json/.md -> plan.json/.md -> (build) -> evaluation.json -> review.json/.md
"""
from __future__ import annotations

import json
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .budget import Meter
from .structured import call_structured


# ---------------------------------------------------------------- schemas
class Spec(BaseModel):
    title: str
    summary: str
    requirements: list[str]
    acceptance_criteria: list[str] = Field(min_length=1,
        description="Concrete, testable statements that define done.")
    constraints: list[str] = []
    out_of_scope: list[str] = []
    open_questions: list[str] = Field(default=[],
        description="Ambiguities. Resolve them with a stated assumption where possible.")
    assumptions: list[str] = []


class Task(BaseModel):
    id: str = Field(description="Short slug like 't1-add-parser'.")
    title: str
    description: str = Field(description="What to change and why, precise enough to implement.")
    files: list[str] = Field(default=[], description="Files expected to change or be created.")
    verify: str | None = Field(default=None,
        description="Shell command that exits 0 when this task is done (usually a targeted test).")

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        v = re.sub(r"[^a-zA-Z0-9_-]+", "-", v.strip()).strip("-")
        return v or "task"


class Plan(BaseModel):
    approach: str
    test_command: str | None = Field(default=None,
        description="Command that runs the project's full test suite, exit 0 on success.")
    tasks: list[Task] = Field(min_length=1, description="Ordered, each independently verifiable.")


class PlanReview(BaseModel):
    approved: bool
    issues: list[str] = []


class CriterionResult(BaseModel):
    criterion: str
    met: bool
    evidence: str


class Evaluation(BaseModel):
    passed: bool
    criteria: list[CriterionResult]
    bugs: list[str] = Field(default=[], description="Specific, reproducible defects to fix.")


class Finding(BaseModel):
    severity: Literal["blocker", "major", "minor", "nit"]
    file: str | None = None
    issue: str
    suggestion: str = ""


class Review(BaseModel):
    verdict: Literal["approve", "request_changes"]
    summary: str
    findings: list[Finding] = []

    def blocking(self) -> list[Finding]:
        return [f for f in self.findings if f.severity in ("blocker", "major")]


# ---------------------------------------------------------------- prompts
SPEC_SYSTEM = """You are a staff engineer turning a request into a precise, testable specification.
Ground it in the actual repository. Keep scope tight to what was asked; list anything else as out of scope.
Acceptance criteria must be observable and checkable by running code or tests."""

PLAN_SYSTEM = """You are a tech lead writing an implementation plan for an autonomous coding agent.
Break the work into a small number of ordered tasks (usually 1-6), each independently verifiable with a
shell command. Prefer adding or updating automated tests as part of each task. Name concrete files.
Identify the command that runs the project's test suite."""

PLAN_REVIEW_SYSTEM = """You are an adversarial reviewer of implementation plans. Check the plan against the
spec for: missing requirements, untestable tasks, wrong ordering, risky or unnecessary changes, and
verify commands that could pass without the work being done. Approve only if the plan would satisfy
every acceptance criterion. Be concrete; do not nitpick style."""

EVAL_SYSTEM = """You are an independent, skeptical evaluator. Decide whether a change satisfies each
acceptance criterion using ONLY the evidence provided (test output, QA session, diff). Claims by the
author are not evidence. If evidence for a criterion is missing, mark it not met. Report concrete bugs."""

REVIEW_SYSTEM = """You are a meticulous code reviewer. Review the diff for correctness, security,
error handling, maintainability, test quality, and consistency with the spec. Use severities:
blocker (must fix: bugs, security, data loss), major (should fix before merge), minor, nit.
Approve if there are no blocker/major findings."""


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) or "- (none)"


def repo_context(files: list[str], readme: str) -> str:
    return (f"## Repository files\n```\n" + "\n".join(files) + "\n```\n\n"
            f"## README (excerpt)\n{readme[:4000] or '(none)'}")


def write_spec(llm: Meter, intent: str, context: str) -> Spec:
    return call_structured(llm, SPEC_SYSTEM,
                           f"# Request\n{intent}\n\n{context}\n\nWrite the specification.", Spec)


def write_plan(llm: Meter, spec: Spec, context: str, test_hint: str | None,
               feedback: list[str] | None = None) -> Plan:
    user = f"# Spec\n{spec_md(spec)}\n\n{context}\n"
    if test_hint:
        user += f"\nThe project's configured test command is: `{test_hint}`\n"
    if feedback:
        user += f"\n# Reviewer issues with your previous plan (address all)\n{_bullets(feedback)}\n"
    return call_structured(llm, PLAN_SYSTEM, user + "\nWrite the plan.", Plan)


def review_plan(llm: Meter, spec: Spec, plan: Plan) -> PlanReview:
    return call_structured(llm, PLAN_REVIEW_SYSTEM,
                           f"# Spec\n{spec_md(spec)}\n\n# Plan\n{plan_md(plan)}", PlanReview)


def review_change(llm: Meter, intent: str, change_text: str) -> PlanReview:
    """Adversarial review of a whole OpenSpec change (proposal, delta specs, design, tasks)."""
    return call_structured(llm, PLAN_REVIEW_SYSTEM + (
        "\nThis is an OpenSpec change. Also check: every requirement in the delta specs has "
        "testable scenarios; the scenarios cover the request; tasks.md covers every requirement, "
        "each task states how it is verified, and tests are not deferred to a final group."),
        f"# Original request\n{intent}\n\n# OpenSpec change files\n{change_text}", PlanReview)


class TestCommand(BaseModel):
    test_command: str | None = Field(description="Shell command that runs the full test suite "
                                                 "from the repo root, or null if there are no tests.")


def detect_test_command(llm: Meter, context: str) -> str | None:
    return call_structured(llm, "You identify how a repository runs its automated tests.",
                           f"{context}\n\nWhat command runs this project's test suite?",
                           TestCommand).test_command


def evaluate(llm: Meter, spec: Spec, diff: str, test_report: str, qa_notes: str,
             debate: str = "") -> Evaluation:
    user = (f"# Acceptance criteria (assess each one, in this order, using this exact text)\n"
            f"{_bullets(spec.acceptance_criteria)}\n\n"
            f"# Test suite result\n{test_report}\n\n"
            f"# Independent QA session\n{qa_notes or '(no QA session)'}\n\n"
            f"# Diff\n```diff\n{diff}\n```")
    if debate:
        user += ("\n\n# Other judges' assessments\nThey may be wrong. Re-check the evidence yourself; "
                 "change your verdict only if their reasoning is supported by the evidence.\n" + debate)
    return call_structured(llm, EVAL_SYSTEM, user, Evaluation)


def review_code(llm: Meter, spec: Spec, diff: str, focus: str | None = None,
                prior: list[str] | None = None, guidance: str = "") -> Review:
    system = REVIEW_SYSTEM
    if focus:
        system += (f"\n\nYou are a specialist on a review panel. Focus ONLY on: {focus}. "
                   "Other specialists cover other areas; do not report issues outside your focus.")
    user = f"# Spec\n{spec_md(spec)}\n\n" + (f"{guidance}\n\n" if guidance else "")
    if prior is not None:
        user += ("# Re-review\nThe code was reviewed before; the diff below contains ONLY the changes "
                 "made since then, to address these accepted findings:\n" + _bullets(prior) +
                 "\n\nVerify each finding in your focus area is properly fixed (report any that is "
                 "not as a blocker) and review the new changes. Code outside this diff was already "
                 "reviewed and approved.\n\n# Incremental diff\n")
    else:
        user += "# Diff\n"
    return call_structured(llm, system, user + f"```diff\n{diff}\n```", Review)


def build_prompt(spec: Spec, plan: Plan, task: Task, done: list[str],
                 feedback: str | None) -> str:
    p = (f"# Overall goal\n{spec.title}: {spec.summary}\n\n"
         f"# Acceptance criteria (whole change)\n{_bullets(spec.acceptance_criteria)}\n\n"
         f"# Approach\n{plan.approach}\n\n"
         f"# Already completed tasks\n{_bullets(done)}\n\n"
         f"# YOUR TASK: {task.title}\n{task.description}\n")
    if task.files:
        p += f"\nLikely files: {', '.join(task.files)}\n"
    if task.verify:
        p += f"\nThe harness will verify with: `{task.verify}`\n"
    if plan.test_command:
        p += f"Full test suite: `{plan.test_command}` (must keep passing)\n"
    if feedback:
        p += f"\n# Feedback from the previous attempt (fix these)\n{feedback}\n"
    return p


# ---------------------------------------------------------------- renderers
def spec_md(s: Spec) -> str:
    return (f"# {s.title}\n\n{s.summary}\n\n## Requirements\n{_bullets(s.requirements)}\n\n"
            f"## Acceptance criteria\n{_bullets(s.acceptance_criteria)}\n\n"
            f"## Constraints\n{_bullets(s.constraints)}\n\n## Out of scope\n{_bullets(s.out_of_scope)}\n\n"
            f"## Assumptions\n{_bullets(s.assumptions)}\n\n## Open questions\n{_bullets(s.open_questions)}\n")


def plan_md(p: Plan) -> str:
    out = [f"# Plan\n\n{p.approach}\n\nTest command: `{p.test_command or 'n/a'}`\n"]
    for i, t in enumerate(p.tasks, 1):
        out.append(f"## {i}. {t.title} (`{t.id}`)\n{t.description}\n\n"
                   f"Files: {', '.join(t.files) or 'n/a'}  \nVerify: `{t.verify or 'n/a'}`\n")
    return "\n".join(out)


def evaluation_md(e: Evaluation) -> str:
    rows = "\n".join(f"| {'✅' if c.met else '❌'} | {c.criterion} | {c.evidence} |" for c in e.criteria)
    return (f"# Evaluation: {'PASSED' if e.passed else 'FAILED'}\n\n| | Criterion | Evidence |\n|---|---|---|\n"
            f"{rows}\n\n## Bugs\n{_bullets(e.bugs)}\n")


def review_md(r: Review) -> str:
    f = "\n".join(f"- **{x.severity}** {('`'+x.file+'` ') if x.file else ''}{x.issue}"
                  f"{(' — ' + x.suggestion) if x.suggestion else ''}" for x in r.findings)
    return f"# Review: {r.verdict}\n\n{r.summary}\n\n## Findings\n{f or '- (none)'}\n"


# ---------------------------------------------------------------- team-mode schemas
class TaskDeps(BaseModel):
    key: str
    depends_on: list[str] = []


class TaskGraph(BaseModel):
    rationale: str = ""
    tasks: list[TaskDeps]


class SubTask(BaseModel):
    title: str
    description: str


class Escalation(BaseModel):
    action: Literal["retry", "split", "abort"]
    diagnosis: str
    guidance: str = Field(default="", description="Concrete direction for the next attempt.")
    subtasks: list[SubTask] = Field(default=[], description="For split: 2-4 ordered smaller tasks.")


class TriageDecision(BaseModel):
    index: int
    accept: bool
    reason: str


class Triage(BaseModel):
    decisions: list[TriageDecision]


class ReleaseNotes(BaseModel):
    title: str
    summary: str
    highlights: list[str]
    risk: str
    testing: str
    rollback: str


ARCHITECT_GRAPH_SYSTEM = """You are a software architect scheduling work for a team of developers who
work IN PARALLEL in separate checkouts whose results are merged. Order two tasks (B depends_on A)
when B needs A's output, when they are likely to edit the same files or the same functions, or when
B's verification needs A's work. Otherwise leave them independent to maximise safe parallelism.
Never create cycles. Use exactly the given task keys."""

ESCALATION_SYSTEM = """You are the tech lead coordinating an agent team. A developer agent has
repeatedly failed a task. Diagnose why from the evidence and choose:
- retry: the task is right but the approach was wrong; give precise guidance.
- split: the task is too large or tangled; give 2-4 smaller ordered subtasks that together complete it.
- abort: the task cannot be done as specified (contradictory, missing access, out of scope)."""

TRIAGE_SYSTEM = """You are the tech lead triaging code-review findings from several specialist
reviewers before they go back to developers. Accept a finding if it is real, relevant to this
change, and worth fixing before merge. Reject false positives, duplicates of an accepted finding,
pure style preferences, and issues outside the change's scope. Give a one-line reason for each."""

RELEASE_SYSTEM = """You are a release manager writing the pull-request / release notes for a change.
Be concise and factual; base everything on the provided spec, task list, diff stat, evaluation, and
review. State the risk honestly and give a concrete rollback step."""


def task_graph(llm: Meter, items: list[dict]) -> TaskGraph:
    listing = "\n".join(f"- key `{i['key']}`: {i['title']}\n  {i['description'][:600]}"
                        + (f"\n  files: {', '.join(i['files'])}" if i.get("files") else "")
                        for i in items)
    return call_structured(llm, ARCHITECT_GRAPH_SYSTEM, f"# Tasks (in proposed order)\n{listing}",
                           TaskGraph)


def escalate(llm: Meter, task_title: str, task_desc: str, attempts: int, report: str,
             notes: str) -> Escalation:
    return call_structured(llm, ESCALATION_SYSTEM, (
        f"# Task\n{task_title}\n{task_desc}\n\n# Attempts so far: {attempts}\n\n"
        f"# Last failure\n{report[-6000:]}\n\n# Team notes\n{notes or '(none)'}"), Escalation)


def triage(llm: Meter, spec: Spec, findings: list[dict]) -> Triage:
    listing = "\n".join(f"[{i}] ({f['reviewer']}, {f['severity']}) {f.get('file') or ''} "
                        f"{f['issue']} {('— ' + f['suggestion']) if f.get('suggestion') else ''}"
                        for i, f in enumerate(findings))
    return call_structured(llm, TRIAGE_SYSTEM,
                           f"# Spec\n{spec_md(spec)}\n\n# Findings\n{listing}", Triage)


def release_notes(llm: Meter, spec: Spec, tasks: list[str], diffstat: str, evaluation: str,
                  review: str, guidance: str = "") -> ReleaseNotes:
    return call_structured(llm, RELEASE_SYSTEM, (
        f"# Spec\n{spec_md(spec)}\n\n# Tasks\n" + "\n".join(f"- {t}" for t in tasks) +
        f"\n\n# Diff stat\n```\n{diffstat}\n```\n\n# Evaluation\n{evaluation}\n\n# Review\n{review}"
        + (f"\n\n{guidance}" if guidance else "")), ReleaseNotes)


def release_notes_md(r: ReleaseNotes) -> str:
    return (f"# {r.title}\n\n{r.summary}\n\n## Highlights\n{_bullets(r.highlights)}\n\n"
            f"## Risk\n{r.risk}\n\n## Testing\n{r.testing}\n\n## Rollback\n{r.rollback}\n")


def dump(model: BaseModel) -> str:
    return json.dumps(model.model_dump(), indent=2)
