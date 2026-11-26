"""Pre-PR critic: an adversarial, evidence-backed attack on the finished change.

Runs after code review and before the gate (the point where a PR is opened):

    1. regression check: every confirmed finding from an earlier critique has a saved failing test;
       the harness re-runs it against the new HEAD (no LLM) and keeps it open if it still fails
    2. the critic agent works in a throwaway detached worktree, hunting for real defects
       (edge cases, error paths, spec gaps, regressions, concurrency, security). For each one it
       must write a minimal test that FAILS and record it in .harness-critic/findings.json
    3. the harness re-runs each repro command itself: findings whose test does not fail are dropped
    4. an independent judge (not the critic) rejects findings whose test asserts behaviour the spec
       does not require, or whose failure comes from a broken test rather than the code
    5. confirmed, valid findings at blocking severity go back as rework, with the failing test
       attached as a regression test; minor ones are reported in the PR summary

The critic never touches the run branch; its tests reach the code only through the developers.
"""
from __future__ import annotations

import json
import shutil
import tempfile
import uuid
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from . import gitops, stages
from .agent import DONE_MARKER, BUILDER_SYSTEM
from .structured import call_structured
from .workspace import make_workspace

FINDINGS_FILE = ".harness-critic/findings.json"
SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2}


class CriticFinding(BaseModel):
    title: str
    severity: str = Field(pattern="^(blocker|major|minor)$")
    description: str
    expected: str = ""
    actual: str = ""
    repro_path: str = Field(description="Path of the failing test file, relative to the repo root")
    repro_command: str = Field(description="Command that runs ONLY that test; must exit non-zero")


class CriticReport(BaseModel):
    findings: list[CriticFinding] = []
    notes: str = ""


class FindingVerdict(BaseModel):
    index: int
    valid: bool
    reason: str


class FindingValidation(BaseModel):
    verdicts: list[FindingVerdict]


CRITIC_SYSTEM = BUILDER_SYSTEM + f"""

You are the CRITIC: a skeptical senior engineer whose job is to find real defects in a finished
change before it becomes a pull request. You are working in a throwaway copy of the repository.
Do not fix anything. Hunt for defects that matter: wrong results, unhandled edge cases (empty,
zero, negative, None/null, unicode, very large inputs), error handling, behaviour the spec requires
but the code misses, regressions in existing behaviour, concurrency and resource leaks, security.

Every finding MUST be proven by a minimal automated test that FAILS against the current code,
written in the project's test style. Run it and confirm it fails for the right reason (an
assertion about behaviour, not an import error or a broken test). Do not report style issues,
speculative concerns, or behaviour the spec does not require.

When done, write {FINDINGS_FILE} with this JSON shape (an empty list if you found nothing real):
{{"findings": [{{"title": "...", "severity": "blocker|major|minor", "description": "...",
  "expected": "...", "actual": "...", "repro_path": "tests/test_critic_x.py",
  "repro_command": "python -m pytest -q tests/test_critic_x.py"}}], "notes": "what you checked"}}
then run `echo {DONE_MARKER}`."""

CRITIC_JUDGE_SYSTEM = """You validate a critic's findings before they are sent back to developers.
Each finding comes with a test the harness has re-run and confirmed failing. Mark a finding VALID
only if the behaviour its test asserts is required by the spec or is unambiguously correct
behaviour for this code (e.g. a crash, wrong arithmetic, data loss, a security hole). Mark it
INVALID if the test asserts behaviour the spec does not ask for, encodes a debatable preference,
or fails because the test itself is broken (import/syntax/fixture errors). One-line reason each."""


class CriticStages:
    """Mixin for ``Harness``."""

    def _after_review(self) -> str:
        return "critique" if self.cfg.critic.enabled else "gate"

    # ------------------------------------------------------------ scratch worktree
    def _scratch(self) -> Path:
        root = Path(self.team.worktree_root or Path(tempfile.gettempdir()) / "sdlc-harness-worktrees")
        path = root / f"{self.state.id}-critic-{uuid.uuid4().hex[:6]}"
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._git_lock:
            gitops.git(self.repo, "worktree", "add", "-q", "--detach", str(path), "HEAD")
        return path

    def _drop_scratch(self, path: Path) -> None:
        with self._git_lock:
            gitops.git(self.repo, "worktree", "remove", "--force", str(path), check=False)
            shutil.rmtree(path, ignore_errors=True)
            gitops.git(self.repo, "worktree", "prune", check=False)

    def _ws_for(self, path: Path):
        return (self._ws_factory or (lambda root: make_workspace(
            self.cfg.workspace, root, self.cfg.docker_image, self.cfg.setup_command,
            self.cfg.docker_network)))(path)

    # ------------------------------------------------------------ stage
    def _stage_critique(self) -> None:
        st = self.state
        cycle = st.rework_cycle
        out_dir = self.run_dir / "critic" / f"c{cycle}"
        out_dir.mkdir(parents=True, exist_ok=True)
        scratch = self._scratch()
        ws = self._ws_for(scratch)
        try:
            still_open = self._recheck(ws, scratch)
            report, raw = self._run_critic(ws, scratch, cycle)
            confirmed, unconfirmed = self._confirm(ws, scratch, report.findings, out_dir)
            verdicts = self._judge_findings(confirmed)
        finally:
            ws.close()
            self._drop_scratch(scratch)

        valid = [f for f, v in zip(confirmed, verdicts) if v.valid]
        rejected = [(f, v) for f, v in zip(confirmed, verdicts) if not v.valid]
        blocking = [f for f in valid if f["severity"] in self.cfg.critic.block_on] + still_open
        minor = [f for f in valid if f["severity"] not in self.cfg.critic.block_on]
        record = {"cycle": cycle, "notes": report.notes, "still_open": still_open,
                  "blocking": blocking, "minor": minor,
                  "rejected": [{**f, "reason": v.reason} for f, v in rejected],
                  "unconfirmed": unconfirmed, "agent_status": raw}
        self._write(f"critique_{cycle}.json", json.dumps(record, indent=2))
        self._write(f"critique_{cycle}.md", self._critique_md(record))
        st.critic_findings = blocking
        self._event("critique", blocking=len(blocking), minor=len(minor), rejected=len(rejected),
                    unconfirmed=len(unconfirmed), still_open=len(still_open))
        if blocking:
            items = []
            for f in blocking:
                items.append(f"[critic] {f['title']}: expected {f.get('expected') or '?'}, got "
                             f"{f.get('actual') or '?'}. Failing test {f['repro_path']} "
                             f"(`{f['repro_command']}`): make it pass and keep it as a regression test.")
            self._rework("critic", items)
        else:
            self._goto("gate")

    def _recheck(self, ws, scratch: Path) -> list[dict]:
        """Re-run earlier confirmed findings' tests at the new HEAD; return those still failing."""
        open_ = []
        for f in self.state.critic_findings or []:
            target = scratch / f["repro_path"]
            if not target.exists():  # the developers did not keep it: restore the critic's copy
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f["repro_content"])
            r = ws.run(f["repro_command"], timeout=self.cfg.test_timeout)
            if not r.ok:
                open_.append({**f, "recheck_output": r.output[-2000:]})
        if self.state.critic_findings:
            self._event("critic_recheck", previous=len(self.state.critic_findings), still_open=len(open_))
        return open_

    def _run_critic(self, ws, scratch: Path, cycle: int) -> tuple[CriticReport, str]:
        st, spec = self.state, self._spec()
        diff, prior = self._review_diff()
        prompt = (f"# Change under attack\n{spec.title}: {spec.summary}\n\n"
                  f"# Acceptance criteria\n" + "\n".join(f"- {c}" for c in spec.acceptance_criteria) +
                  (f"\n\n# Test suite\n`{st.test_command}`" if st.test_command else "") +
                  (f"\n\n# This is critique cycle {cycle}: the diff below contains only the fixes since "
                   "the last critique. Attack the fixes and anything they touch."
                   if prior is not None else "") +
                  f"\n\n# Diff\n```diff\n{diff}\n```\n\n"
                  f"Find real defects. At most {self.cfg.critic.max_findings} findings, most severe first."
                  + self._skills("critic", session=True))
        meter = self._meter("critic")
        agent = self._make_agent(meter, ws, CRITIC_SYSTEM, self.cfg.critic.max_steps,
                                 self.cfg.command_timeout)
        res = agent.run(prompt, self.run_dir / f"critic_{cycle}.jsonl")
        path = scratch / FINDINGS_FILE
        try:
            report = CriticReport.model_validate_json(path.read_text()) if path.exists() else CriticReport()
        except (ValidationError, ValueError) as e:
            self._event("critic_report_invalid", error=str(e)[:300])
            report = CriticReport(notes=f"findings file invalid: {e}")
        report.findings = sorted(report.findings, key=lambda f: SEVERITY_ORDER[f.severity]
                                 )[: self.cfg.critic.max_findings]
        return report, res.status

    def _confirm(self, ws, scratch: Path, findings: list[CriticFinding],
                 out_dir: Path) -> tuple[list[dict], list[dict]]:
        confirmed, unconfirmed = [], []
        for i, f in enumerate(findings):
            src = (scratch / f.repro_path).resolve()
            inside = str(src).startswith(str(scratch.resolve()))
            content = src.read_text(errors="replace") if inside and src.is_file() else ""
            if not content:
                unconfirmed.append({**f.model_dump(), "reason": "repro test file not found"})
                continue
            r = ws.run(f.repro_command, timeout=self.cfg.test_timeout)
            if r.ok:
                unconfirmed.append({**f.model_dump(), "reason": "repro test passes"})
                continue
            saved = out_dir / f"{i}_{Path(f.repro_path).name}"
            saved.write_text(content)
            confirmed.append({**f.model_dump(), "repro_content": content,
                              "repro_output": r.output[-3000:], "saved_as": str(saved)})
        return confirmed, unconfirmed

    def _judge_findings(self, confirmed: list[dict]) -> list[FindingVerdict]:
        if not confirmed or not self.cfg.critic.validate:
            return [FindingVerdict(index=i, valid=True, reason="not validated")
                    for i in range(len(confirmed))]
        listing = "\n\n".join(
            f"## [{i}] ({f['severity']}) {f['title']}\n{f['description']}\nExpected: {f['expected']}\n"
            f"Actual: {f['actual']}\nTest `{f['repro_path']}`:\n```\n{f['repro_content'][:3000]}\n```\n"
            f"Re-run output (failing):\n```\n{f['repro_output'][-1500:]}\n```"
            for i, f in enumerate(confirmed))
        v = call_structured(self._meter("critic_judge"), CRITIC_JUDGE_SYSTEM,
                            f"# Spec\n{stages.spec_md(self._spec())}\n\n# Findings\n{listing}",
                            FindingValidation)
        by = {x.index: x for x in v.verdicts}
        return [by.get(i) or FindingVerdict(index=i, valid=True, reason="no verdict; kept")
                for i in range(len(confirmed))]

    def _critique_md(self, r: dict) -> str:
        def items(fs, extra=""):
            return "".join(f"- **{f['severity']}** {f['title']} — `{f['repro_path']}`"
                           f"{(' — ' + f[extra]) if extra and f.get(extra) else ''}\n" for f in fs) or "- (none)\n"
        return (f"# Critique (cycle {r['cycle']})\n\n{r['notes']}\n\n## Blocking (sent back to developers)\n"
                f"{items(r['blocking'])}\n## Minor (reported, not blocking)\n{items(r['minor'])}\n"
                f"## Rejected by the judge\n{items(r['rejected'], 'reason')}\n"
                f"## Not reproduced (dropped)\n{items(r['unconfirmed'], 'reason')}")

    def _critic_context(self, text: str) -> str:
        """Failing tests to fix, for build prompts of critic rework tasks."""
        fs = self.state.critic_findings or []
        if not fs or "critic" not in text.lower():
            return ""
        parts = ["\n# Critic's failing tests (make them pass; add them to the suite as regression tests)"]
        for f in fs:
            parts.append(f"## {f['title']}\nFile `{f['repro_path']}`, run `{f['repro_command']}`\n"
                         f"```\n{f['repro_content'][:4000]}\n```")
        return "\n".join(parts) + "\n"
