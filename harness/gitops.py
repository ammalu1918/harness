"""Thin git helpers run on the host against the target repo."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path


class GitError(RuntimeError):
    pass


# The harness drives git without a terminal. Anything that waits for input (a commit-signing
# passphrase, an editor, a credential prompt, an interactive hook) would block forever, so
# prompts are disabled, stdin is closed and every call has a timeout.
SIGN_COMMITS = False          # harness-made commits are unsigned unless [git] sign_commits = true
TIMEOUT = 300.0
_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_EDITOR": "true", "GIT_SEQUENCE_EDITOR": "true",
        "GIT_ASKPASS": "", "SSH_ASKPASS": "", "GCM_INTERACTIVE": "never", "GIT_PAGER": "cat"}


def env() -> dict[str, str]:
    return {**os.environ, **_ENV}


def ident() -> list[str]:
    """Config flags for commits/merges the harness makes."""
    sign = "true" if SIGN_COMMITS else "false"
    return ["-c", "user.name=sdlc-harness", "-c", "user.email=harness@localhost",
            "-c", f"commit.gpgsign={sign}", "-c", f"tag.gpgsign={sign}"]


def run(repo: Path, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, env=env(), timeout=timeout or TIMEOUT)
    except subprocess.TimeoutExpired as e:
        hint = ""
        if args and args[0] in ("commit", "merge", "tag") or "commit" in args or "merge" in args:
            hint = (" It was probably waiting for input: a commit-signing passphrase (gpg/ssh), or a "
                    "git hook. Harness commits are unsigned by default; if you set "
                    "[git] sign_commits = true, make signing work without a prompt (e.g. a cached "
                    "gpg-agent), or turn it off.")
        raise GitError(f"git {' '.join(args)} timed out after {e.timeout:.0f}s.{hint}") from e


def git(repo: Path, *args: str, check: bool = True, timeout: float | None = None) -> str:
    p = run(repo, *args, timeout=timeout)
    if check and p.returncode != 0:
        raise GitError(f"git {' '.join(args)} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def ensure_repo(repo: Path) -> None:
    if git(repo, "rev-parse", "--is-inside-work-tree", check=False).strip() != "true":
        raise GitError(f"{repo} is not a git repository")


def current_branch(repo: Path) -> str:
    return git(repo, "rev-parse", "--abbrev-ref", "HEAD").strip()


def head_sha(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def is_clean(repo: Path) -> bool:
    return git(repo, "status", "--porcelain").strip() == ""


def exclude_path(repo: Path, pattern: str) -> None:
    """Add a pattern to .git/info/exclude (local-only ignore)."""
    gitdir = Path(git(repo, "rev-parse", "--git-dir").strip())
    if not gitdir.is_absolute():
        gitdir = repo / gitdir
    excl = gitdir / "info" / "exclude"
    excl.parent.mkdir(parents=True, exist_ok=True)
    existing = excl.read_text() if excl.exists() else ""
    if pattern not in existing.splitlines():
        excl.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n")
                        + pattern + "\n")


def checkout_new_branch(repo: Path, branch: str, base: str) -> None:
    git(repo, "checkout", "-B", branch, base)


def checkout(repo: Path, ref: str) -> None:
    git(repo, "checkout", ref)


def commit_all(repo: Path, message: str) -> str | None:
    """Stage everything and commit. Returns the new sha, or None if nothing changed."""
    git(repo, "add", "-A")
    if run(repo, "diff", "--cached", "--quiet").returncode == 0:
        return None
    git(repo, *ident(), "commit", "-q", "--no-verify", "-m", message)
    return head_sha(repo)


def changed_files(repo: Path, base: str) -> list[str]:
    out = git(repo, "diff", "--name-only", f"{base}...HEAD")
    return [l for l in out.splitlines() if l.strip()]


def diff(repo: Path, base: str, max_chars: int = 60_000, exclude: list[str] | None = None) -> str:
    spec = ["--", "."] + [f":(exclude){e}" for e in exclude] if exclude else []
    d = git(repo, "diff", f"{base}...HEAD", *spec)
    if len(d) > max_chars:
        d = d[:max_chars] + f"\n\n[diff truncated: {len(d)} chars total]"
    return d


def lines_changed(repo: Path, base: str) -> int:
    total = 0
    for line in git(repo, "diff", "--numstat", f"{base}...HEAD").splitlines():
        a, d, *_ = line.split("\t")
        total += (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
    return total


def diff_stat(repo: Path, base: str) -> str:
    return git(repo, "diff", "--stat", f"{base}...HEAD")


def merge(repo: Path, base: str, branch: str, message: str) -> None:
    git(repo, "checkout", base)
    git(repo, *ident(), "merge", "--no-ff", "--no-verify", "-m", message, branch)


def tracked_files(repo: Path, limit: int = 400) -> list[str]:
    files = git(repo, "ls-files").splitlines()
    return files[:limit] + ([f"... ({len(files) - limit} more files)"] if len(files) > limit else [])
