"""Push + pull requests: a real bare git remote and a recording stand-in for the `gh` CLI."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.pr import compare_url

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, bash, j, repo, sh  # noqa: F401

FAKE_GH = r'''#!PYTHON
import json, os, sys
args = sys.argv[1:]
log, state_path = os.environ["FAKE_GH_LOG"], os.environ["FAKE_GH_STATE"]
state = json.load(open(state_path)) if os.path.exists(state_path) else {}
body = None
if "--body-file" in args:
    body = open(args[args.index("--body-file") + 1]).read()
with open(log, "a") as f:
    f.write(json.dumps({"args": args, "body": body}) + "\n")
if args[:1] == ["--version"]:
    print("gh version 2.80.0 (2026-11-01)"); sys.exit(0)
if args[:2] == ["auth", "status"]:
    sys.exit(0)
if args[:2] == ["pr", "view"]:
    url = state.get(args[2])
    if url: print(url); sys.exit(0)
    print("no pull requests found", file=sys.stderr); sys.exit(1)
if args[:2] == ["pr", "create"]:
    head = args[args.index("--head") + 1]
    url = f"https://github.com/acme/app/pull/{len(state) + 1}"
    state[head] = url
    json.dump(state, open(state_path, "w"))
    print("Creating pull request..."); print(url); sys.exit(0)
if args[:2] in (["pr", "edit"], ["pr", "ready"], ["pr", "merge"]):
    sys.exit(0)
print("unexpected", args, file=sys.stderr); sys.exit(2)
'''


@pytest.fixture
def gh(tmp_path: Path, monkeypatch) -> dict:
    script = tmp_path / "fake-gh"
    script.write_text(FAKE_GH.replace("#!PYTHON", f"#!{sys.executable}"))
    script.chmod(0o755)
    log, state = tmp_path / "gh.log", tmp_path / "gh.json"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    monkeypatch.setenv("FAKE_GH_STATE", str(state))

    def calls() -> list[dict]:
        return [json.loads(l) for l in log.read_text().splitlines()] if log.exists() else []
    return {"bin": str(script), "calls": calls}


@pytest.fixture
def remote(repo: Path, tmp_path: Path) -> Path:
    bare = tmp_path / "origin.git"
    sh(tmp_path, "git", "init", "-q", "--bare", str(bare))
    sh(repo, "git", "remote", "add", "origin", str(bare))
    sh(repo, "git", "push", "-q", "origin", "main")
    return bare


def make(repo: Path, fake: dict, llms: dict, **pr) -> Harness:
    cfg = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0)
    cfg.pr.enabled, cfg.pr.gh = True, fake["bin"]
    for k, v in pr.items():
        setattr(cfg.pr, k, v)
    return Harness(repo, cfg, llms=llms, log=lambda m: None)


def llms_ok(builder=None):
    return {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM(builder or [FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}


def test_low_risk_run_pushes_and_opens_pr(repo: Path, remote: Path, gh: dict):
    h = make(repo, gh, llms_ok(), labels=["sdlc-harness"], reviewers=["acme/backend"])
    st = h.start("fix add")
    assert st.status == "succeeded" and st.outcome == "pr_opened", (st.error, st.pr_error)
    assert st.pr_url == "https://github.com/acme/app/pull/1"
    # The branch is on the remote; main was not merged locally; the user is back on main.
    assert st.branch in sh(remote, "git", "branch", "--list")
    assert "a - b" in (repo / "calc.py").read_text()
    assert sh(repo, "git", "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    create = [c for c in gh["calls"]() if c["args"][:2] == ["pr", "create"]][0]
    a = create["args"]
    assert a[a.index("--head") + 1] == st.branch and a[a.index("--base") + 1] == "main"
    assert "--draft" not in a and ["--label", "sdlc-harness"] == a[a.index("--label"):a.index("--label") + 2]
    assert "acme/backend" in a and "## Acceptance criteria" in create["body"] and st.id in create["body"]


def test_high_risk_opens_draft_then_ready_on_approve(repo: Path, remote: Path, gh: dict):
    builder = [bash("printf 'def check():\\n    return True\\n' > auth.py && sed -i 's/a - b/a + b/' calc.py"), DONE]
    h = make(repo, gh, llms_ok(builder))
    st = h.start("add auth helper")
    assert st.status == "awaiting_approval" and st.pr_url, st.pr_error
    first = [c["args"] for c in gh["calls"]() if c["args"][:2] == ["pr", "create"]]
    assert len(first) == 1 and "--draft" in first[0]
    assert sh(repo, "git", "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    st = Harness(repo, h.cfg, log=lambda m: None).approve(st.id)
    assert st.outcome == "pr_opened" and st.status == "succeeded"
    verbs = [c["args"][:2] for c in gh["calls"]()]
    assert verbs.count(["pr", "create"]) == 1                # updated, never duplicated
    assert ["pr", "edit"] in verbs and ["pr", "ready"] in verbs


def test_auto_merge_goes_through_github_not_local_merge(repo: Path, remote: Path, gh: dict):
    h = make(repo, gh, llms_ok(), github_auto_merge=True)
    h.cfg.gates.auto_merge = "low"
    st = h.start("fix add")
    assert st.outcome == "pr_opened"
    merge = [c["args"] for c in gh["calls"]() if c["args"][:2] == ["pr", "merge"]]
    assert merge == [["pr", "merge", st.branch, "--auto", "--squash"]]
    assert "a - b" in (repo / "calc.py").read_text()        # nothing merged locally


def test_missing_remote_does_not_fail_the_run(repo: Path, gh: dict):
    st = make(repo, gh, llms_ok()).start("fix add")
    assert st.status == "succeeded" and st.outcome == "ready_for_pr"
    assert st.pr_url is None and "no git remote named 'origin'" in st.pr_error


def test_missing_gh_still_pushes(repo: Path, remote: Path, gh: dict):
    st = make(repo, gh, llms_ok(), gh="/nonexistent/gh").start("fix add")
    assert st.outcome == "ready_for_pr" and "`gh` not found" in st.pr_error
    assert st.branch in sh(remote, "git", "branch", "--list")


def test_harness_pr_command_for_a_finished_run(repo: Path, remote: Path, gh: dict, capsys):
    from harness.cli import main
    h = make(repo, gh, llms_ok())
    h.cfg.pr.enabled = False
    st = h.start("fix add")
    assert st.outcome == "ready_for_pr" and not gh["calls"]()
    (repo / "harness.toml").write_text(f'[pr]\ngh = "{gh["bin"]}"\n')
    sh(repo, "git", "add", "harness.toml")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "cfg")
    assert main(["--repo", str(repo), "pr"]) == 0
    assert "https://github.com/acme/app/pull/1" in capsys.readouterr().out
    assert main(["--repo", str(repo), "pr", st.id]) == 0      # second time: update, not a new PR
    assert [c["args"][:2] for c in gh["calls"]()].count(["pr", "create"]) == 1
    assert main(["--repo", str(repo), "status"]) == 0
    assert "pr: https://github.com/acme/app/pull/1" in capsys.readouterr().out


@pytest.mark.parametrize("url,expected", [
    ("git@github.com:acme/app.git", "https://github.com/acme/app/compare/main...harness/x?expand=1"),
    ("https://github.com/acme/app.git", "https://github.com/acme/app/compare/main...harness/x?expand=1"),
    ("https://token@github.com/acme/app", "https://github.com/acme/app/compare/main...harness/x?expand=1"),
    ("ssh://git@github.com/acme/app.git", "https://github.com/acme/app/compare/main...harness/x?expand=1"),
    ("git@gitlab.com:acme/app.git", None),
    (None, None),
])
def test_compare_url(url, expected):
    assert compare_url(url, "main", "harness/x") == expected


def test_doctor_checks_remote_and_gh(repo: Path, remote: Path, gh: dict, monkeypatch):
    from harness.onboarding import doctor
    (repo / "harness.toml").write_text(f'[pr]\nenabled = true\ngh = "{gh["bin"]}"\n')
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    checks = {c.what: c for c in doctor(repo)}
    assert checks["remote origin"].level == "ok" and checks["gh"].level == "ok"
    assert "authenticated" in checks["gh"].detail
