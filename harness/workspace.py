"""Execution environments the agents run shell commands in.

``LocalWorkspace`` runs commands directly on the host in the repo directory.
It is convenient but NOT a sandbox. ``DockerWorkspace`` mounts the repo into a
container and runs every command via ``docker exec``; prefer it for real work.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass
class CmdResult:
    command: str
    returncode: int
    output: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Workspace(Protocol):
    root: Path

    def run(self, command: str, timeout: float = 300) -> CmdResult: ...
    def close(self) -> None: ...


_SAFE_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER", "SHELL",
                  "VIRTUAL_ENV", "PYTHONPATH")


def _decode(b: bytes | str | None) -> str:
    if b is None:
        return ""
    return b if isinstance(b, str) else b.decode(errors="replace")


class LocalWorkspace:
    """Runs commands on the host. API keys are stripped from the environment."""

    def __init__(self, root: str | Path, extra_env: dict[str, str] | None = None):
        self.root = Path(root).resolve()
        env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS}
        env.update({"PAGER": "cat", "GIT_PAGER": "cat", "PIP_PROGRESS_BAR": "off",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "TQDM_DISABLE": "1", "CI": "1"})
        env.update(extra_env or {})
        self.env = env

    def run(self, command: str, timeout: float = 300) -> CmdResult:
        try:
            p = subprocess.run(["bash", "-c", command], cwd=self.root, env=self.env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, timeout=timeout)
            return CmdResult(command, p.returncode, _decode(p.stdout))
        except subprocess.TimeoutExpired as e:
            return CmdResult(command, 124, _decode(e.output) + f"\n[timed out after {timeout}s]",
                             timed_out=True)

    def close(self) -> None:
        pass


class DockerWorkspace:
    """Repo bind-mounted at /workspace inside a long-lived container."""

    def __init__(self, root: str | Path, image: str = "python:3.12-slim",
                 network: str = "none", setup: str | None = None,
                 extra_env: dict[str, str] | None = None):
        self.root = Path(root).resolve()
        self.name = f"harness-{uuid.uuid4().hex[:10]}"
        cmd = ["docker", "run", "-d", "--rm", "--name", self.name,
               "-v", f"{self.root}:/workspace", "-w", "/workspace",
               "--network", network, "-e", "CI=1", "-e", "PAGER=cat", "-e", "GIT_PAGER=cat",
               "-e", "PYTHONDONTWRITEBYTECODE=1"]
        for k, v in (extra_env or {}).items():
            cmd += ["-e", f"{k}={v}"]
        cmd += [image, "sleep", "infinity"]
        subprocess.run(cmd, check=True, capture_output=True)
        # Let git inside the container operate on the bind mount.
        self.run("git config --global --add safe.directory /workspace || true")
        if setup:
            r = self.run(setup, timeout=1800)
            if not r.ok:
                self.close()
                raise RuntimeError(f"workspace setup failed:\n{r.output[-4000:]}")

    def run(self, command: str, timeout: float = 300) -> CmdResult:
        wrapped = f"timeout {int(timeout)} bash -c {shlex.quote(command)}"
        try:
            p = subprocess.run(["docker", "exec", self.name, "bash", "-c", wrapped],
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               stdin=subprocess.DEVNULL, timeout=timeout + 30)
            out = _decode(p.stdout)
            if p.returncode == 124:
                return CmdResult(command, 124, out + f"\n[timed out after {timeout}s]", True)
            return CmdResult(command, p.returncode, out)
        except subprocess.TimeoutExpired as e:
            return CmdResult(command, 124, _decode(e.output) + "\n[timed out]", True)

    def close(self) -> None:
        subprocess.run(["docker", "rm", "-f", self.name], capture_output=True)


def make_workspace(kind: str, root: Path, image: str | None = None,
                   setup: str | None = None, network: str = "none") -> Workspace:
    if kind == "local":
        if setup:
            ws = LocalWorkspace(root)
            r = ws.run(setup, timeout=1800)
            if not r.ok:
                raise RuntimeError(f"workspace setup failed:\n{r.output[-4000:]}")
            return ws
        return LocalWorkspace(root)
    if kind == "docker":
        return DockerWorkspace(root, image=image or "python:3.12-slim", setup=setup,
                               network=network)
    raise ValueError(f"unknown workspace kind {kind!r}")
