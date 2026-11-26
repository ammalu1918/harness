"""Executor agent: a minimal bash-only tool loop (mini-swe-agent style).

The model must answer each turn with exactly one ```bash block. The command runs
in the workspace, its output is returned as the next user message, and the loop
continues until the model runs ``echo HARNESS_TASK_DONE`` or a limit is hit.
Using plain text + bash instead of provider tool-calling keeps this portable
across every model and provider.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .budget import Meter, SessionBudgetExceeded
from .llm import Message
from .workspace import Workspace

DONE_MARKER = "HARNESS_TASK_DONE"
_BASH = re.compile(r"```(?:bash|sh|shell)\s*\n(.*?)```", re.DOTALL)
_NOTE = re.compile(r"^HARNESS_NOTE:\s*(.+)$", re.M)
_FORBIDDEN = re.compile(
    r"\bgit\s+(push|commit|rebase|merge|reset\s+--hard|checkout|switch|branch\s+-[dD]|stash)\b")

BUILDER_SYSTEM = f"""You are a senior software engineer working inside a git repository (the current directory).
You act ONLY by running shell commands.

Rules for every response:
- Think briefly, then give EXACTLY ONE ```bash fenced block containing the command(s) to run.
- Each block runs in a fresh non-interactive bash shell from the repo root (cd/env do not persist).
- No interactive programs (no vim, less, python REPL). Edit files with heredocs (cat <<'EOF' > path),
  sed, or small python scripts.
- Do NOT run git commit/push/checkout/reset/stash/merge. The harness manages version control.
- Keep output small: use head/tail/grep instead of dumping large files.
- Work incrementally and run the relevant tests before finishing.
- When the task is complete AND verified, respond with a block containing only:
```bash
echo {DONE_MARKER}
```
If you cannot complete the task, explain why and then run `echo {DONE_MARKER}`."""

PROBE_SYSTEM = f"""You are an independent QA engineer verifying someone else's change in a git repository
(the current directory). Be skeptical: the author's claims are not evidence; only command output is.
You act ONLY by running shell commands: exactly ONE ```bash block per response, fresh shell each time,
no interactive programs. Do NOT modify tracked source files and do NOT run git commands that change state.
You may create scratch files under /tmp.
Exercise the behaviour described by each acceptance criterion: run the tests, run the program, try edge cases.
When finished, write a short findings summary in prose (criterion by criterion, with evidence) and then
run `echo {DONE_MARKER}` in the same response."""


@dataclass
class AgentResult:
    status: str  # "done" | "step_limit" | "error"
    steps: int
    final_message: str
    transcript_path: Path | None = None
    notes: str = ""
    messages: list[Message] = field(default_factory=list)
    shared_notes: list[str] = field(default_factory=list)  # HARNESS_NOTE lines for the team


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return (f"{text[:half]}\n\n[... {len(text) - limit} characters elided ...]\n\n"
            f"{text[-half:]}")


@dataclass
class ExecutorAgent:
    llm: Meter
    workspace: Workspace
    system_prompt: str = BUILDER_SYSTEM
    max_steps: int = 40
    command_timeout: float = 300
    max_observation_chars: int = 8_000
    keep_full_observations: int = 6
    compact_trigger_chars: int = 120_000   # compact only when the context grows past this

    def run(self, task_prompt: str, transcript_path: Path | None = None) -> AgentResult:
        messages: list[Message] = [{"role": "system", "content": self.system_prompt},
                                   {"role": "user", "content": task_prompt}]
        log = transcript_path.open("a") if transcript_path else None

        def emit(kind: str, **data) -> None:
            if log:
                log.write(json.dumps({"t": time.time(), "kind": kind, **data}) + "\n")
                log.flush()

        emit("task", prompt=task_prompt, model=self.llm.name)
        shared: list[str] = []
        try:
            for step in range(1, self.max_steps + 1):
                if self._compact(messages):
                    emit("compacted", step=step, chars=sum(len(m["content"]) for m in messages))
                try:
                    reply = self.llm.complete(messages).text
                except SessionBudgetExceeded as e:
                    emit("session_budget", step=step, error=str(e))
                    return AgentResult("budget", step - 1, str(e), transcript_path, str(e),
                                       messages, shared)
                messages.append({"role": "assistant", "content": reply})
                blocks = _BASH.findall(reply)
                if len(blocks) != 1:
                    obs = (f"FORMAT ERROR: found {len(blocks)} ```bash blocks; respond with exactly one. "
                           f"To finish, run `echo {DONE_MARKER}`.")
                    emit("format_error", step=step, reply=reply)
                    messages.append({"role": "user", "content": obs})
                    continue
                cmd = blocks[0].strip()
                if _FORBIDDEN.search(cmd):
                    obs = "REFUSED: version-control state changes are managed by the harness."
                    emit("refused", step=step, command=cmd)
                    messages.append({"role": "user", "content": obs})
                    continue
                res = self.workspace.run(cmd, timeout=self.command_timeout)
                emit("step", step=step, reply=reply, command=cmd, returncode=res.returncode,
                     output=res.output[-20_000:])
                shared += [n.strip() for n in _NOTE.findall(res.output) if n.strip() not in shared]
                if res.output.strip().splitlines()[-1:] == [DONE_MARKER]:
                    notes = reply[: reply.find("```")].strip() if "```" in reply else reply
                    return AgentResult("done", step, reply, transcript_path, notes, messages, shared)
                obs = (f"<returncode>{res.returncode}</returncode>\n<output>\n"
                       f"{_truncate(res.output, self.max_observation_chars)}\n</output>")
                messages.append({"role": "user", "content": obs})
            return AgentResult("step_limit", self.max_steps, messages[-2]["content"],
                               transcript_path, "", messages, shared)
        finally:
            if log:
                log.close()

    def _compact(self, messages: list[Message]) -> bool:
        """Elide old observations, in one batch, only once the context passes a threshold.

        Rewriting history invalidates the provider's prompt cache from the first changed
        message onward, so we never trim a little every turn (which would defeat caching on
        every call); we trim a lot, rarely, and the prefix is stable in between.
        """
        if sum(len(m["content"]) for m in messages) < self.compact_trigger_chars:
            return False
        obs_idx = [i for i, m in enumerate(messages) if m["role"] == "user" and i > 1]
        changed = False
        for i in obs_idx[:-self.keep_full_observations]:
            if not messages[i]["content"].startswith("[elided]"):
                messages[i] = {"role": "user",
                               "content": "[elided] " + _truncate(messages[i]["content"], 300)}
                changed = True
        return changed


def transcript_digest(messages: list[Message], limit: int = 15_000) -> str:
    """Compact text rendering of an agent session for downstream judges."""
    parts = []
    for m in messages[2:]:
        tag = "AGENT" if m["role"] == "assistant" else "OUTPUT"
        parts.append(f"[{tag}]\n{_truncate(m['content'], 2500)}")
    text = "\n\n".join(parts)
    return text[-limit:]


DEVELOPER_ADDENDUM = """
You are one of several developer agents working IN PARALLEL on different tasks, each in its own
checkout; your work will be merged with theirs. Therefore:
- Stay strictly within your task's scope. No drive-by refactors, renames, or reformatting.
- Prefer adding new code over rewriting shared code; keep edits to shared files minimal.
- To tell teammates about a decision or caveat that affects them (an interface you created, a
  helper they should reuse, a known limitation), print a line: echo "HARNESS_NOTE: <one sentence>"."""

INTEGRATOR_SYSTEM = BUILDER_SYSTEM + """

You are the integration engineer. A merge of a teammate's branch produced conflicts in the working
tree (files contain <<<<<<< / ======= / >>>>>>> markers). Resolve every conflict so that BOTH sides'
intended behaviour is preserved, remove all markers, and run the tests. Do not run git commands
that change state (the harness will commit the merge)."""
