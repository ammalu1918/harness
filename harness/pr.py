"""Push run branches and open pull requests (GitHub via the `gh` CLI).

Flow with ``[pr] enabled = true``:
    gate: low risk          -> push, open PR (and enable GitHub auto-merge if allowed + configured)
    gate: needs a human     -> push, open a DRAFT PR (review it on GitHub); `harness approve` marks it ready
    re-runs / rework        -> push again; the existing PR is updated, never duplicated
Without ``gh`` the branch is still pushed and a compare URL is printed to open the PR by hand.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from . import gitops


class PRError(RuntimeError):
    pass


@dataclass
class PRConfig:
    enabled: bool = False              # push + open PRs automatically at the gate
    remote: str = "origin"
    base: str | None = None            # default: the branch the run started from
    draft_for_approval: bool = True    # high-risk runs open as draft PRs
    github_auto_merge: bool = False    # when the gate allows auto-merge, enable GitHub auto-merge
    merge_method: str = "squash"       # squash | merge | rebase
    labels: list[str] = field(default_factory=list)
    reviewers: list[str] = field(default_factory=list)
    gh: str = "gh"
    timeout: float = 180


def _env() -> dict[str, str]:
    return {**os.environ, "GH_PROMPT_DISABLED": "1", "GIT_TERMINAL_PROMPT": "0", "NO_COLOR": "1",
            "GH_NO_UPDATE_NOTIFIER": "1"}


def remote_url(repo: Path, remote: str) -> str | None:
    r = gitops.run(repo, "remote", "get-url", remote)
    return r.stdout.strip() if r.returncode == 0 else None


def compare_url(url: str | None, base: str, branch: str) -> str | None:
    """https://github.com/<owner>/<repo>/compare/<base>...<branch>?expand=1 for GitHub remotes."""
    if not url:
        return None
    m = re.match(r"^(?:git@|ssh://git@|https://(?:[^@/]+@)?)([^:/]+)[:/](.+?)(?:\.git)?/?$", url)
    if not m or "github" not in m.group(1):
        return None
    return f"https://{m.group(1)}/{m.group(2)}/compare/{base}...{branch}?expand=1"


def push(repo: Path, remote: str, branch: str) -> None:
    if not remote_url(repo, remote):
        raise PRError(f"no git remote named {remote!r}. Add one first: "
                      f"git remote add {remote} <url>  (or set [pr] remote)")
    r = gitops.run(repo, "push", "--no-verify", "--force-with-lease", "-u", remote,
                   f"{branch}:refs/heads/{branch}", timeout=300)
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip()
        hint = ""
        if re.search(r"could not read Username|Authentication failed|Permission denied|terminal prompts disabled",
                     msg, re.I):
            hint = (" git needs credentials it can use without a prompt: run `gh auth login` "
                    "(then `gh auth setup-git`), or use an SSH remote with a loaded key.")
        raise PRError(f"git push to {remote} failed: {msg[-800:]}.{hint}")


class GitHub:
    def __init__(self, repo: Path, cfg: PRConfig):
        self.repo, self.cfg = repo, cfg

    def _gh(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        try:
            r = subprocess.run([*shlex.split(self.cfg.gh), *args], cwd=self.repo, env=_env(),
                               capture_output=True, text=True, stdin=subprocess.DEVNULL,
                               timeout=self.cfg.timeout)
        except FileNotFoundError as e:
            raise PRError("GitHub CLI `gh` not found: install it (https://cli.github.com, e.g. "
                          "`brew install gh`) and run `gh auth login`") from e
        except subprocess.TimeoutExpired as e:
            raise PRError(f"gh {' '.join(args[:2])} timed out after {self.cfg.timeout:.0f}s") from e
        if check and r.returncode != 0:
            msg = (r.stderr or r.stdout).strip()
            hint = " Run `gh auth login`." if re.search(r"auth|login|token", msg, re.I) else ""
            raise PRError(f"gh {' '.join(args[:2])} failed: {msg[-800:]}{hint}")
        return r

    def find(self, branch: str) -> str | None:
        r = self._gh("pr", "view", branch, "--json", "url,state", "-q",
                     'select(.state == "OPEN") | .url', check=False)
        url = r.stdout.strip()
        return url if r.returncode == 0 and url.startswith("http") else None

    def open_or_update(self, branch: str, base: str, title: str, body: Path, draft: bool) -> tuple[str, bool]:
        existing = self.find(branch)
        if existing:
            self._gh("pr", "edit", branch, "--title", title, "--body-file", str(body))
            return existing, False
        args = ["pr", "create", "--head", branch, "--base", base, "--title", title, "--body-file", str(body)]
        if draft:
            args.append("--draft")
        for label in self.cfg.labels:
            args += ["--label", label]
        for reviewer in self.cfg.reviewers:
            args += ["--reviewer", reviewer]
        out = self._gh(*args).stdout
        urls = re.findall(r"https?://\S+", out)
        if not urls:
            raise PRError(f"gh pr create gave no URL: {out[-500:]}")
        return urls[-1], True

    def ready(self, branch: str) -> None:
        self._gh("pr", "ready", branch, check=False)   # no-op if it is already ready

    def auto_merge(self, branch: str) -> None:
        method = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}.get(
            self.cfg.merge_method, "--squash")
        self._gh("pr", "merge", branch, "--auto", method)


class PRStages:
    """Mixin for ``Harness``: push the run branch and open or update its pull request."""

    def _pr_body(self) -> Path:
        st = self.state
        summary = self.run_dir / "summary.md"
        text = summary.read_text() if summary.exists() else f"# {st.intent[:200]}\n"
        text += f"\n\n<sub>Opened by sdlc-harness, run `{st.id}`.</sub>\n"
        if len(text) > 60_000:  # GitHub's body limit is 65,536 characters
            text = text[:60_000] + f"\n\n[truncated; full summary in .harness/runs/{st.id}/summary.md]\n"
        p = self.run_dir / "pr_body.md"
        p.write_text(text)
        return p

    def _pr_title(self) -> str:
        try:
            title = self._spec().title
        except (OSError, ValueError):
            title = self.state.intent.strip().splitlines()[0]
        if self.state.change_id:
            title = f"{title} ({self.state.change_id})" if self.state.change_id not in title else title
        return title[:200]

    def _ship_pr(self, draft: bool, auto_merge: bool = False) -> str | None:
        """Push and open/update the PR. Never fails the run; records pr_error instead."""
        st, cfg = self.state, self.cfg.pr
        base = cfg.base or st.base_branch
        try:
            with self._git_lock:
                push(self.repo, cfg.remote, st.branch)
            self._event("pushed", remote=cfg.remote, branch=st.branch)
            gh = GitHub(self.repo, cfg)
            url, created = gh.open_or_update(st.branch, base, self._pr_title(), self._pr_body(), draft)
            if not draft:
                gh.ready(st.branch)
            if auto_merge:
                gh.auto_merge(st.branch)
            st.pr_url, st.pr_error = url, None
            self._event("pr_opened" if created else "pr_updated", url=url, draft=draft,
                        auto_merge=auto_merge)
            return url
        except (PRError, gitops.GitError) as e:
            st.pr_error = str(e)
            fallback = compare_url(remote_url(self.repo, cfg.remote), base, st.branch)
            self._event("pr_failed", error=str(e)[:500], compare_url=fallback)
            if fallback and "push" not in str(e):
                st.pr_error += f"  Open it by hand: {fallback}"
            return None
