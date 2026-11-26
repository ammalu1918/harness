"""Protected branches: the harness never merges into them, whatever else is configured."""
from __future__ import annotations

from pathlib import Path

from harness import Config, Harness, ScriptedLLM
from harness.onboarding import init_project

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, bash, j, repo, sh  # noqa: F401
from .test_pr import gh, remote  # noqa: F401


def llms(builder=None):
    return {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM(builder or [FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}


def cfg(**gates) -> Config:
    c = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0)
    c.gates.protected_branches = ["main"]
    for k, v in gates.items():
        setattr(c.gates, k, v)
    return c


def events(h):
    import json
    return [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]


def test_auto_merge_never_touches_a_protected_branch(repo: Path):
    h = Harness(repo, cfg(auto_merge="low"), llms=llms(), log=lambda m: None)
    st = h.start("fix add")
    assert st.status == "succeeded" and st.outcome == "ready_for_pr"
    assert "a - b" in sh(repo, "git", "show", "main:calc.py")             # main untouched
    assert any(e["kind"] == "merge_blocked" and e["branch"] == "main" for e in events(h))


def test_approve_with_merge_is_refused_for_protected_branch(repo: Path):
    builder = [bash("printf 'def check():\\n    return True\\n' > auth.py && sed -i 's/a - b/a + b/' calc.py"), DONE]
    h = Harness(repo, cfg(), llms=llms(builder), log=lambda m: None)
    st = h.start("add auth helper")
    assert st.status == "awaiting_approval"
    st = Harness(repo, cfg(), log=lambda m: None).approve(st.id, merge=True)
    assert st.status == "succeeded" and st.outcome == "ready_for_pr"
    assert "auth.py" not in sh(repo, "git", "ls-tree", "--name-only", "main")


def test_no_github_auto_merge_into_protected_branch(repo: Path, remote: Path, gh: dict):
    c = cfg(auto_merge="low")
    c.pr.enabled, c.pr.gh, c.pr.github_auto_merge = True, gh["bin"], True
    st = Harness(repo, c, llms=llms(), log=lambda m: None).start("fix add")
    assert st.outcome == "pr_opened"
    assert not [x for x in gh["calls"]() if x["args"][:2] == ["pr", "merge"]]


def test_unprotected_branches_still_follow_the_gate(repo: Path):
    sh(repo, "git", "checkout", "-q", "-b", "develop")
    h = Harness(repo, cfg(auto_merge="low"), llms=llms(), log=lambda m: None)
    assert h.start("fix add").outcome == "merged"                          # develop is not protected


def test_init_protects_main_and_master(tmp_path: Path):
    init_project(tmp_path / "p")
    c = Config.load(tmp_path / "p")
    assert c.gates.protected_branches == ["main", "master"] and c.gates.is_protected("main")
