"""Offline end-to-end tests using scripted models against a real temp git repo."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.agent import DONE_MARKER, ExecutorAgent
from harness.budget import Budget, Meter
from harness.gates import GatePolicy, assess, may_auto_merge
from harness.workspace import LocalWorkspace

TEST_CMD = "python -m pytest -q -p no:cacheprovider"


# ---------------------------------------------------------------- helpers
def sh(repo: Path, *cmd: str) -> str:
    return subprocess.run(cmd, cwd=repo, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    (r / "README.md").write_text("# calc\nTiny calculator.\n")
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def j(obj) -> str:
    return f"Here you go.\n```json\n{json.dumps(obj)}\n```"


def bash(cmd: str, note: str = "") -> str:
    return f"{note}\n```bash\n{cmd}\n```"


SPEC = {"title": "Fix add", "summary": "add() subtracts instead of adding.",
        "requirements": ["add returns the sum"], "acceptance_criteria": ["add(2, 3) == 5"]}
PLAN = {"approach": "Fix operator.", "test_command": TEST_CMD,
        "tasks": [{"id": "t1 fix add", "title": "Fix add", "description": "Use +.",
                   "files": ["calc.py"], "verify": TEST_CMD}]}
EVAL_OK = {"passed": True, "criteria": [{"criterion": "add(2, 3) == 5", "met": True,
                                         "evidence": "pytest passed"}], "bugs": []}
REVIEW_OK = {"verdict": "approve", "summary": "LGTM", "findings": []}
FIX = bash("sed -i 's/a - b/a + b/' calc.py && " + TEST_CMD)
DONE = bash(f"echo {DONE_MARKER}", "Done.")


def make(repo: Path, llms: dict, **cfg) -> Harness:
    base = dict(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0)
    base.update(cfg)
    return Harness(repo, Config(**base), llms=llms, log=lambda m: None)


# ---------------------------------------------------------------- e2e
def test_happy_path_with_plan_revision_and_qa(repo: Path):
    llms = {
        "planner": ScriptedLLM([j(SPEC), j(PLAN), j(PLAN)]),
        "plan_reviewer": ScriptedLLM([j({"approved": False, "issues": ["add a test"]}),
                                      j({"approved": True, "issues": []})]),
        "builder": ScriptedLLM([FIX, DONE]),
        "evaluator": ScriptedLLM([bash("python -c 'from calc import add; print(add(2,3))'"),
                                  bash(f"echo {DONE_MARKER}", "add(2,3) printed 5. Criterion met."),
                                  j(EVAL_OK)]),
        "reviewer": ScriptedLLM([j(REVIEW_OK)]),
    }
    h = make(repo, llms, plan_revisions=2, probe_max_steps=5)
    st = h.start("add() is broken, fix it")

    assert st.status == "succeeded", st.error
    assert st.outcome == "ready_for_pr"
    assert st.branch.startswith("harness/")
    # Change is committed on the run branch, base is untouched.
    assert "a + b" in sh(repo, "git", "show", f"{st.branch}:calc.py")
    assert "a - b" in sh(repo, "git", "show", "main:calc.py")
    assert sh(repo, "git", "status", "--porcelain") == ""
    # Artifacts.
    d = h.run_dir
    for f in ("intent.md", "spec.md", "plan.md", "plan_review_0.json", "plan_review_1.json",
              "evaluation_0.md", "review_0.md", "gate.json", "summary.md", "events.jsonl",
              "build/t1-fix-add-a1.jsonl", "qa_0.jsonl"):
        assert (d / f).exists(), f
    # Plan reviewer feedback reached the planner.
    assert "add a test" in llms["planner"].calls[2][-1]["content"]
    # QA notes reached the judge.
    assert "add(2,3) printed 5" in llms["evaluator"].calls[-1][-1]["content"]
    assert st.usage["calls"] == 11  # planner 3, plan_reviewer 2, builder 2, evaluator 3, reviewer 1
    # Artifacts never get committed.
    assert ".harness" not in sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch)


def test_auto_merge_low_risk(repo: Path):
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms)
    h.cfg.gates.auto_merge = "low"
    st = h.start("fix add")
    assert st.status == "succeeded" and st.outcome == "merged"
    assert sh(repo, "git", "rev-parse", "--abbrev-ref", "HEAD").strip() == "main"
    assert "a + b" in (repo / "calc.py").read_text()


def test_review_blocker_triggers_rework(repo: Path):
    blocker = {"verdict": "request_changes", "summary": "missing edge case",
               "findings": [{"severity": "blocker", "file": "calc.py",
                             "issue": "no docstring for add", "suggestion": "add one"}]}
    llms = {
        "planner": ScriptedLLM([j(SPEC), j(PLAN)]),
        "builder": ScriptedLLM([FIX, DONE,
                                bash("sed -i '1a\\    \"\"\"Return a + b.\"\"\"' calc.py"), DONE]),
        "evaluator": ScriptedLLM([j(EVAL_OK), j(EVAL_OK)]),
        "reviewer": ScriptedLLM([j(blocker), j(REVIEW_OK)]),
    }
    h = make(repo, llms)
    st = h.start("fix add")
    assert st.status == "succeeded", st.error
    assert st.rework_cycle == 1
    assert st.extra_tasks[0]["id"] == "fix-1-review"
    assert "no docstring" in llms["builder"].calls[2][1]["content"]
    assert "Return a + b" in sh(repo, "git", "show", f"{st.branch}:calc.py")
    assert len(sh(repo, "git", "log", "--oneline", f"main..{st.branch}").splitlines()) == 2


def test_judge_cannot_override_failing_tests(repo: Path, tmp_path: Path):
    """The LLM judge says pass, but the real suite fails at evaluation -> run fails."""
    flaky = f"test -f {tmp_path}/ran && exit 1; touch {tmp_path}/ran"  # passes once, then fails
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]),
            "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]),
            "reviewer": ScriptedLLM([])}
    h = make(repo, llms, rework_cycles=0, test_command=flaky)
    st = h.start("fix add")
    assert st.status == "failed"
    ev = json.loads((h.run_dir / "evaluation_0.json").read_text())
    assert ev["passed"] is False and "Test suite fails" in ev["bugs"][0]


def test_high_risk_requires_approval_then_merge(repo: Path):
    plan = {**PLAN, "tasks": [{"id": "t1", "title": "Add auth helper", "description": "x",
                               "verify": TEST_CMD}]}
    llms = {"planner": ScriptedLLM([j(SPEC), j(plan)]),
            "builder": ScriptedLLM([bash("printf 'def check():\\n    return True\\n' > auth.py && "
                                         "sed -i 's/a - b/a + b/' calc.py"), DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms)
    h.cfg.gates.auto_merge = "low"
    st = h.start("add auth helper")
    assert st.status == "awaiting_approval"
    gate = json.loads((h.run_dir / "gate.json").read_text())
    assert gate["tier"] == "high" and any("auth.py" in r for r in gate["reasons"])

    h2 = Harness(repo, Config(), log=lambda m: None)
    st2 = h2.approve(st.id, merge=True)
    assert st2.status == "succeeded" and st2.outcome == "merged"
    assert (repo / "auth.py").exists()


def test_failed_task_is_resumable(repo: Path):
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]),
            "builder": ScriptedLLM([DONE, DONE])}  # does nothing twice
    h = make(repo, llms, task_attempts=2)
    st = h.start("fix add")
    assert st.status == "failed" and "failed verification" in st.error
    # Second attempt saw the failing test output as feedback.
    assert "assert" in llms["builder"].calls[1][1]["content"]

    llms2 = {"builder": ScriptedLLM([FIX, DONE]), "evaluator": ScriptedLLM([j(EVAL_OK)]),
             "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h2 = make(repo, llms2, task_attempts=2)
    st2 = h2.resume(st.id)
    assert st2.status == "succeeded", st2.error
    assert st2.usage["calls"] == 2 + 2 + 2 + 1 + 1  # usage carries across resume


def test_structured_output_retry(repo: Path):
    llms = {"planner": ScriptedLLM(["not json at all", j({"title": "x"}), j(SPEC), j(PLAN)]),
            "builder": ScriptedLLM([FIX, DONE]), "evaluator": ScriptedLLM([j(EVAL_OK)]),
            "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = make(repo, llms).start("fix add")
    assert st.status == "succeeded", st.error
    assert "invalid" in llms["planner"].calls[2][-1]["content"]


def test_budget_stop(repo: Path):
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX] * 50)}
    st = make(repo, llms, max_calls=5).start("fix add")
    assert st.status == "failed" and "BudgetExceeded" in st.error
    assert st.usage["calls"] == 5


def test_dirty_tree_refused(repo: Path):
    (repo / "calc.py").write_text("dirty\n")
    with pytest.raises(RuntimeError, match="uncommitted"):
        make(repo, {}).start("x")


# ---------------------------------------------------------------- units
def test_agent_refuses_git_and_handles_format_errors(tmp_path: Path):
    llm = ScriptedLLM(["no block here", bash("git commit -am x"), bash("echo hi"), DONE])
    agent = ExecutorAgent(Meter(llm, Budget(), "builder"), LocalWorkspace(tmp_path))
    res = agent.run("do it", tmp_path / "t.jsonl")
    assert res.status == "done" and res.steps == 4
    msgs = [m["content"] for m in res.messages if m["role"] == "user"]
    assert "FORMAT ERROR" in msgs[1] and "REFUSED" in msgs[2] and "hi" in msgs[3]
    kinds = [json.loads(l)["kind"] for l in (tmp_path / "t.jsonl").read_text().splitlines()]
    assert kinds == ["task", "format_error", "refused", "step", "step"]


def test_agent_step_limit(tmp_path: Path):
    llm = ScriptedLLM(lambda m: bash("echo working"))
    res = ExecutorAgent(Meter(llm, Budget(), "b"), LocalWorkspace(tmp_path), max_steps=3).run("x")
    assert res.status == "step_limit" and len(llm.calls) == 3


def test_gates():
    p = GatePolicy(auto_merge="docs")
    assert assess(["docs/guide.md", "README.md"], 10, p).tier == "docs"
    assert assess(["src/app.py"], 10, p).tier == "low"
    assert assess(["db/migrations/0001.py"], 10, p).tier == "high"
    assert assess(["src/app.py"], 1000, p).tier == "high"
    assert assess([".github/workflows/ci.yml"], 1, p).tier == "high"
    assert may_auto_merge(assess(["README.md"], 1, p), p)
    assert not may_auto_merge(assess(["src/app.py"], 1, p), p)


def test_cli_status(repo: Path, capsys):
    from harness.cli import main
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = make(repo, llms).start("fix add")
    assert main(["--repo", str(repo), "status"]) == 0
    assert st.id in capsys.readouterr().out
    assert main(["--repo", str(repo), "status", st.id]) == 0
    assert "Fix add" in capsys.readouterr().out
