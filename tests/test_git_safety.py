"""git must never block on input: signing passphrases, hooks, nested repositories."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM, gitops
from harness.onboarding import init_project

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, j, repo, sh  # noqa: F401


@pytest.fixture
def signing_git(tmp_path: Path, monkeypatch) -> Path:
    """A global git config that signs every commit with a 'gpg' that waits for a passphrase."""
    gpg = tmp_path / "fake-gpg"
    gpg.write_text("#!/bin/bash\nread -r pass < /dev/tty 2>/dev/null || sleep 3600\n")
    gpg.chmod(0o755)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "pre-commit").write_text("#!/bin/bash\nread -r answer < /dev/tty 2>/dev/null || sleep 3600\n")
    (hooks / "pre-commit").chmod(0o755)
    cfg = tmp_path / "gitconfig"
    cfg.write_text(f"[commit]\n\tgpgsign = true\n[gpg]\n\tprogram = {gpg}\n[core]\n\thooksPath = {hooks}\n"
                   "[user]\n\tname = Dev\n\temail = dev@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    yield cfg
    gitops.SIGN_COMMITS, gitops.TIMEOUT = False, 300.0


def test_init_commit_does_not_hang_on_signing_or_hooks(tmp_path: Path, signing_git: Path):
    lines: list[str] = []
    t0 = time.time()
    init_project(tmp_path / "app", commit=True, say=lines.append)
    assert time.time() - t0 < 20
    assert "committed setup" in lines and any("unsigned" in l for l in lines)
    log = sh(tmp_path / "app", "git", "log", "--format=%an %s")
    assert log.strip() == "Dev chore: set up sdlc-harness"      # the user's own identity


def test_full_run_commits_and_merges_without_hanging(repo: Path, signing_git: Path):
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    cfg = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0)
    cfg.gates.auto_merge = "low"
    t0 = time.time()
    st = Harness(repo, cfg, llms=llms, log=lambda m: None).start("fix add")
    assert st.status == "succeeded" and st.outcome == "merged", st.error
    assert time.time() - t0 < 60


def test_signing_that_prompts_times_out_with_a_clear_hint(tmp_path: Path, signing_git: Path):
    r = tmp_path / "r"
    init_project(r, commit=True)
    gitops.SIGN_COMMITS, gitops.TIMEOUT = True, 3
    (r / "x.txt").write_text("x")
    with pytest.raises(gitops.GitError, match="passphrase"):
        gitops.commit_all(r, "will hang without the timeout")


def test_folder_inside_another_repo(tmp_path: Path):
    outer = tmp_path / "outer"
    (outer / "new").mkdir(parents=True)
    sh(outer, "git", "init", "-q")
    lines = init_project(outer / "new")
    assert any("separate repository" in l for l in lines)
    assert Path(sh(outer / "new", "git", "rev-parse", "--show-toplevel").strip()) == (outer / "new").resolve()
    (outer / "pkg").mkdir()
    (outer / "pkg" / "a.py").write_text("x = 1\n")
    sh(outer, "git", "add", "pkg")
    sh(outer, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c")
    with pytest.raises(RuntimeError, match="subfolder of the git repository"):
        init_project(outer / "pkg")
