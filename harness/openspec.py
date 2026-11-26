"""Wrapper around the OpenSpec CLI (https://github.com/Fission-AI/OpenSpec), tested with 2.1.x.

The harness drives OpenSpec purely through its JSON CLI surface, so it follows whatever
workflow schema the project uses (the default ``spec-driven`` schema is
proposal -> specs -> design -> tasks, but custom schemas work too):

    openspec new change <id> --json
    openspec status --change <id> --json                  artifact graph + readiness
    openspec instructions <artifact> --change <id> --json instruction/template/context/rules
    openspec instructions apply --change <id> --json      parsed tasks.md checkboxes + progress
    openspec validate <id> --strict --json --no-interactive
    openspec show <id> --type change --json --deltas-only requirements + scenarios
    openspec archive <id> --yes --json                    merge deltas into openspec/specs
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class OpenSpecError(RuntimeError):
    pass


@dataclass
class ValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def report(self) -> str:
        return "\n".join([f"ERROR: {e}" for e in self.errors] + [f"WARNING: {w}" for w in self.warnings])


@dataclass
class ApplyTask:
    id: str
    description: str
    done: bool
    source_path: str
    line: int


def change_id_from(text: str, n: int = 40) -> str:
    """kebab-case change id, starting with a letter (OpenSpec naming)."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:n].strip("-")
    if not slug or not slug[0].isalpha():
        slug = "change-" + slug
    return slug.strip("-")


class OpenSpec:
    def __init__(self, repo: Path, binary: str = "openspec"):
        self.repo = Path(repo)
        self.cmd = shlex.split(binary)
        self.env = {**os.environ, "OPENSPEC_TELEMETRY": "0", "DO_NOT_TRACK": "1",
                    "CI": "1", "NO_COLOR": "1"}

    # ------------------------------------------------------------ plumbing
    def _run(self, *args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
        try:
            p = subprocess.run([*self.cmd, *args], cwd=self.repo, env=self.env, text=True,
                               capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except FileNotFoundError as e:
            raise OpenSpecError(
                f"OpenSpec CLI not found ({self.cmd[0]}). Install it with "
                "`npm install -g @fission-ai/openspec` or set openspec_bin.") from e
        if check and p.returncode != 0:
            raise OpenSpecError(f"openspec {' '.join(args)} failed ({p.returncode}):\n"
                                f"{(p.stderr or p.stdout).strip()[-3000:]}")
        return p

    def _json(self, *args: str, check: bool = True) -> dict:
        p = self._run(*args, "--json", check=check)
        out = p.stdout.strip()
        start = out.find("{")
        if start == -1:
            raise OpenSpecError(f"openspec {' '.join(args)}: no JSON in output:\n"
                                f"{(p.stdout + p.stderr)[-2000:]}")
        return json.loads(out[start:])

    # ------------------------------------------------------------ API
    def version(self) -> str:
        return self._run("--version").stdout.strip()

    def is_initialized(self) -> bool:
        return (self.repo / "openspec").is_dir()

    def init(self) -> None:
        self._run("init", "--tools", "none", "--no-animation", "--scope", "project", ".",
                  timeout=300)

    def change_dir(self, change: str) -> Path:
        return self.repo / "openspec" / "changes" / change

    def change_exists(self, change: str) -> bool:
        return self.change_dir(change).is_dir()

    def new_change(self, change: str, description: str = "") -> dict:
        args = ["new", "change", change]
        if description:
            args += ["--description", description[:500]]
        return self._json(*args)

    def status(self, change: str) -> dict:
        return self._json("status", "--change", change)

    def instructions(self, artifact: str, change: str) -> dict:
        return self._json("instructions", artifact, "--change", change)

    def apply_info(self, change: str) -> dict:
        return self._json("instructions", "apply", "--change", change)

    def tasks(self, change: str) -> list[ApplyTask]:
        return [ApplyTask(t["id"], t["description"], bool(t["done"]), t["sourcePath"], int(t["line"]))
                for t in self.apply_info(change).get("tasks", [])]

    def validate(self, change: str) -> ValidationResult:
        d = self._json("validate", change, "--type", "change", "--strict", "--no-interactive",
                       check=False)
        items = d.get("items") or []
        if not items:
            return ValidationResult(False, [f"validation produced no result: {json.dumps(d)[:500]}"])
        it = items[0]
        errs = [f"{i.get('path', '')}: {i['message']}" for i in it.get("issues", [])
                if i.get("level") == "ERROR"]
        warns = [f"{i.get('path', '')}: {i['message']}" for i in it.get("issues", [])
                 if i.get("level") != "ERROR"]
        return ValidationResult(bool(it.get("valid")) and not errs, errs, warns)

    def deltas(self, change: str) -> list[dict]:
        d = self._json("show", change, "--type", "change", "--deltas-only", "--no-interactive")
        return d.get("deltas", [])

    def list_specs(self) -> list[dict]:
        return self._json("list", "--specs").get("specs", [])

    def archive(self, change: str, skip_specs: bool = False) -> dict:
        args = ["archive", change, "--yes"]
        if skip_specs:
            args.append("--skip-specs")
        return self._json(*args)

    # ------------------------------------------------------------ helpers
    @staticmethod
    def tick(task: ApplyTask) -> None:
        """Mark one tasks.md checkbox done, in place."""
        p = Path(task.source_path)
        lines = p.read_text().splitlines(keepends=True)
        i = task.line - 1
        if not (0 <= i < len(lines)) or not re.match(r"\s*- \[[^\]]*\]", lines[i]):
            raise OpenSpecError(f"tasks.md line {task.line} is not a checkbox: {lines[i:i+1]}")
        lines[i] = re.sub(r"- \[[^\]]*\]", "- [x]", lines[i], count=1)
        p.write_text("".join(lines))

    @staticmethod
    def append_tasks(tasks_md: Path, heading: str, items: list[str]) -> None:
        """Append a new numbered task group, e.g. for rework findings."""
        text = tasks_md.read_text() if tasks_md.exists() else "# Tasks\n"
        nums = [int(m) for m in re.findall(r"^##\s+(\d+)\.", text, re.M)]
        n = (max(nums) if nums else 0) + 1
        body = "\n".join(f"- [ ] {n}.{i} {item.strip().replace(chr(10), ' ')}"
                         for i, item in enumerate(items, 1))
        tasks_md.write_text(text.rstrip("\n") + f"\n\n## {n}. {heading}\n\n{body}\n")
