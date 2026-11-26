"""Team (multi-agent) mode: parallel worktree builders, integration, escalation, panels."""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.team import TeamConfig

from .test_harness import DONE, EVAL_OK, REVIEW_OK, TEST_CMD, bash, j, sh

SPEC = {"title": "Extend lib", "summary": "Add helpers.", "requirements": ["helpers exist"],
        "acceptance_criteria": ["helpers return the right values"]}


def task(tid, title, verify=None):
    return {"id": tid, "title": title, "description": f"Do: {title}", "verify": verify or TEST_CMD}


def add_fn(module: str, fn: str, value: int, note: str = "") -> str:
    cmd = (f"printf 'def {fn}():\\n    return {value}\\n' >> {module}.py && "
           f"printf 'from {module} import {fn}\\ndef test_{fn}():\\n    assert {fn}() == {value}\\n' "
           f"> test_{fn}.py")
    if note:
        cmd += f' && echo "HARNESS_NOTE: {note}"'
    return bash(cmd + " && " + TEST_CMD)


class Dev:
    """Thread-safe scripted developer: picks the command by the task title in its prompt."""

    def __init__(self, commands: dict[str, list[str]]):
        self.commands = {k: list(v) for k, v in commands.items()}
        self.prompts: dict[str, list[str]] = {}
        self.lock = threading.Lock()

    def __call__(self, messages):
        first, last = messages[1]["content"], messages[-1]["content"]
        m = re.search(r"# YOUR TASK: (.+)", first) or re.search(r"# YOUR TASK\n(.+)", first)
        title = m.group(1).strip()
        key = next(k for k in self.commands if k in title)
        if len(messages) == 2:
            with self.lock:
                self.prompts.setdefault(key, []).append(first)
                queue = self.commands[key]
                return queue.pop(0) if len(queue) > 1 else queue[0]
        return DONE


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    for mod in "abc":
        (r / f"{mod}.py").write_text(f"def f{mod}():\n    return 0\n")
        (r / f"test_{mod}.py").write_text(f"from {mod} import f{mod}\n\ndef test_f{mod}():\n    assert f{mod}() == 0\n")
    (r / "shared.py").write_text("BASE = 0\n")
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def make(repo: Path, llms: dict, team: dict | None = None, **cfg) -> Harness:
    t = TeamConfig(enabled=True, max_parallel=3, reviewers=["correctness"], release_notes=False,
                   worktree_root=str(repo.parent / "wt"))
    for k, v in (team or {}).items():
        setattr(t, k, v)
    base = dict(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0, team=t)
    base.update(cfg)
    return Harness(repo, Config(**base), llms=llms, log=lambda m: None)


def events(h: Harness) -> list[dict]:
    return [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]


def test_parallel_build_with_dependency_and_notes(repo: Path):
    plan = {"approach": "x", "test_command": TEST_CMD,
            "tasks": [task("ta", "add fa2"), task("tb", "add fb2"), task("tc", "add fc2"),
                      task("td", "add double")]}
    graph = {"rationale": "td uses fa2", "tasks": [{"key": "td", "depends_on": ["ta"]}]}
    dev = Dev({"add fa2": [add_fn("a", "fa2", 2, "a.fa2() returns 2; reuse it")],
               "add fb2": [bash("sleep 0.5 && " + add_fn("b", "fb2", 3).split("```bash\n")[1].split("\n```")[0])],
               "add fc2": [bash("sleep 0.5 && " + add_fn("c", "fc2", 4).split("```bash\n")[1].split("\n```")[0])],
               "add double": [add_fn("a", "double", 4)]})
    llms = {"product_manager": ScriptedLLM([j(SPEC)]), "architect": ScriptedLLM([j(plan), j(graph)]),
            "developer": ScriptedLLM(dev), "qa": ScriptedLLM([j(EVAL_OK)]),
            "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms)
    st = h.start("add helpers")
    assert st.status == "succeeded", st.error

    ev = events(h)
    assert max(e.get("running", 0) for e in ev if e["kind"] == "task") >= 3  # ta, tb, tc together
    order = [(e["kind"], e.get("id")) for e in ev if e["kind"] in ("task", "task_done")]
    assert order.index(("task_done", "ta")) < order.index(("task", "td"))   # dependency respected
    assert any(e["kind"] == "task_graph" and e["waves"] == 2 for e in ev)
    # The teammate's note reached the dependent task's prompt.
    assert "a.fa2() returns 2; reuse it" in dev.prompts["add double"][0]
    # Everything merged onto the run branch; each task is a merge commit.
    files = sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch).split()
    assert {"test_fa2.py", "test_fb2.py", "test_fc2.py", "test_double.py"} <= set(files)
    merges = sh(repo, "git", "log", "--merges", "--format=%s", st.branch).splitlines()
    assert len(merges) == 4
    # Worktrees and worker branches are cleaned up.
    assert "--" not in sh(repo, "git", "branch", "--list")
    assert len(sh(repo, "git", "worktree", "list").splitlines()) == 1


def test_merge_conflict_resolved_by_integrator(repo: Path):
    plan = {"approach": "x", "test_command": TEST_CMD,
            "tasks": [task("t1", "set X"), task("t2", "set Y")]}
    dev = Dev({"set X": [bash("echo 'X = 1' >> shared.py")],
               "set Y": [bash("sleep 0.3 && echo 'Y = 2' >> shared.py")]})
    integrator = ScriptedLLM([bash("printf 'BASE = 0\\nX = 1\\nY = 2\\n' > shared.py"), DONE])
    llms = {"product_manager": ScriptedLLM([j(SPEC)]),
            "architect": ScriptedLLM([j(plan), j({"rationale": "independent", "tasks": []})]),
            "developer": ScriptedLLM(dev), "integrator": integrator,
            "qa": ScriptedLLM([j(EVAL_OK)]), "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms)
    st = h.start("set X and Y")
    assert st.status == "succeeded", st.error
    assert any(e["kind"] == "merge_conflict" for e in events(h))
    assert sh(repo, "git", "show", f"{st.branch}:shared.py") == "BASE = 0\nX = 1\nY = 2\n"
    assert "Conflicted files" in integrator.calls[0][1]["content"]
    board = (h.run_dir / "blackboard.jsonl").read_text()
    assert "Resolved merge conflicts" in board


def test_escalation_splits_failing_task(repo: Path):
    plan = {"approach": "x", "test_command": TEST_CMD,
            "tasks": [task("big", "big feature", verify="python -c 'import a; a.part1; a.part2'")]}
    esc = {"action": "split", "diagnosis": "too big", "guidance": "",
           "subtasks": [{"title": "part one", "description": "add part1"},
                        {"title": "part two", "description": "add part2"}]}
    dev = Dev({"big feature": [bash("true")],
               "part one": [bash("echo 'part1 = 1' >> a.py")],
               "part two": [bash("echo 'part2 = 2' >> a.py")]})
    llms = {"product_manager": ScriptedLLM([j(SPEC)]),
            "architect": ScriptedLLM([j(plan), j({"rationale": "", "tasks": []})]),
            "developer": ScriptedLLM(dev), "tech_lead": ScriptedLLM([j(esc)]),
            "qa": ScriptedLLM([j(EVAL_OK)]), "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms, task_attempts=2)
    st = h.start("big feature")
    assert st.status == "succeeded", st.error
    assert [k for k in st.team["subtasks"]] == ["big"]
    assert {"big.s1", "big.s2", "big"} <= set(st.team["done"])
    assert any(e["kind"] == "escalation" and e["action"] == "split" for e in events(h))
    a = sh(repo, "git", "show", f"{st.branch}:a.py")
    assert "part1 = 1" in a and "part2 = 2" in a
    order = [e.get("id") for e in events(h) if e["kind"] == "task_done"]
    assert order == ["big.s1", "big.s2", "big"]  # subtasks in order, then the parent


def test_panels_debate_triage_and_release_notes(repo: Path):
    plan = {"approach": "x", "test_command": TEST_CMD, "tasks": [task("ta", "add fa2")]}
    fail_eval = {"passed": False, "criteria": [{"criterion": SPEC["acceptance_criteria"][0], "met": False,
                                                "evidence": "unsure"}], "bugs": ["maybe wrong"]}
    two_blockers = {"verdict": "request_changes", "summary": "issues", "findings": [
        {"severity": "blocker", "file": "a.py", "issue": "fa2 lacks a docstring", "suggestion": "add one"},
        {"severity": "major", "file": "a.py", "issue": "use quantum types", "suggestion": ""}]}
    triage = {"decisions": [{"index": 0, "accept": True, "reason": "real"},
                            {"index": 1, "accept": False, "reason": "nonsense"}]}
    notes = {"title": "Add fa2", "summary": "Adds fa2.", "highlights": ["fa2"], "risk": "low",
             "testing": "unit tests", "rollback": "revert the merge"}
    dev = Dev({"add fa2": [add_fn("a", "fa2", 2)], "Address review": [bash("sed -i '1i # docs' a.py")]})
    llms = {
        "product_manager": ScriptedLLM([j(SPEC)]),
        "architect": ScriptedLLM([j(plan), j(plan), j({"rationale": "", "tasks": []}),
                                  j({"rationale": "", "tasks": []})]),
        "plan_judge_0": ScriptedLLM([j({"approved": False, "issues": ["vague"]}), j({"approved": True})]),
        "plan_judge_1": ScriptedLLM([j({"approved": True}), j({"approved": True})]),
        "plan_judge_2": ScriptedLLM([j({"approved": False, "issues": ["no tests"]}), j({"approved": True})]),
        "developer": ScriptedLLM(dev),
        "qa_judge_0": ScriptedLLM([j(EVAL_OK), j(EVAL_OK), j(EVAL_OK)]),
        "qa_judge_1": ScriptedLLM([j(fail_eval), j(EVAL_OK), j(EVAL_OK)]),  # convinced in debate
        "security_reviewer": ScriptedLLM([j(two_blockers), j(REVIEW_OK)]),
        "tests_reviewer": ScriptedLLM([j(REVIEW_OK), j(REVIEW_OK)]),
        "tech_lead": ScriptedLLM([j(triage)]),
        "release_manager": ScriptedLLM([j(notes)]),
    }
    h = make(repo, llms, plan_revisions=2,
             team={"plan_review_panel": ["m:0", "m:1", "m:2"], "evaluation_panel": ["m:a", "m:b"],
                   "reviewers": ["security", "tests"], "release_notes": True})
    st = h.start("add fa2")
    assert st.status == "succeeded", st.error
    d = h.run_dir
    # Plan review: 1/3 approve -> rejected with pooled issues; then 3/3.
    p0 = json.loads((d / "plan_review_0_panel.json").read_text())
    assert p0["approvals"] == 1 and not json.loads((d / "plan_review_0.json").read_text())["approved"]
    assert "(plan_judge_2) no tests" in llms["architect"].calls[1][-1]["content"]
    # Evaluation: judges disagreed, debated, converged.
    e0 = json.loads((d / "evaluation_0_panel.json").read_text())
    assert e0["rounds"] == 2 and e0["agreed"]
    assert "Judge A: PASS" in llms["qa_judge_1"].calls[1][-1]["content"]
    # Review: two blocking findings, triage kept one; only that one became rework.
    r0 = json.loads((d / "review_0.json").read_text())
    assert [f["issue"] for f in r0["accepted"]] == ["fa2 lacks a docstring"]
    assert st.rework_cycle == 1 and "docstring" in st.extra_tasks[0]["description"]
    assert "quantum" not in st.extra_tasks[0]["description"]
    # Release notes are in the PR summary.
    assert "Rollback" in (d / "summary.md").read_text()


def test_openspec_team_parallel_ticks_and_archives(repo: Path):
    from .test_openspec import BIN, CDIR, PROPOSAL, SPEC_GOOD
    if not BIN:
        pytest.skip("OpenSpec CLI not installed")
    tasks_md = bash(f"""cat > {CDIR}/tasks.md <<'EOF'
# Tasks

## 1. Helpers

- [ ] 1.1 Add fa2 to a.py with a test and verify it passes
- [ ] 1.2 Add fb2 to b.py with a test and verify it passes
EOF""")
    author = ScriptedLLM([bash(PROPOSAL), DONE, bash(SPEC_GOOD), DONE, DONE, tasks_md, DONE])
    dev = Dev({"1.1": [add_fn("a", "fa2", 2)], "1.2": [add_fn("b", "fb2", 3)]})
    llms = {"product_manager": author, "architect": author,
            "developer": ScriptedLLM(dev),
            "qa": ScriptedLLM([j({"passed": True, "bugs": [], "criteria": [  # one per scenario
                {"criterion": "x", "met": True, "evidence": "test"},
                {"criterion": "y", "met": True, "evidence": "test"}]})]),
            "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
    # architect also builds the graph: give it a separate client
    llms["architect"] = ScriptedLLM(lambda m: (j({"rationale": "independent", "tasks": []})
                                               if "scheduling work" in m[0]["content"] else author.complete(m).text))
    h = make(repo, llms, spec_mode="openspec", openspec_bin=BIN)
    h.cfg.gates.auto_merge = "low"
    st = h.start("add is broken, fix it")
    assert st.status == "succeeded", st.error
    assert max(e.get("running", 0) for e in events(h) if e["kind"] == "task") == 2
    archived = repo / "openspec/changes/archive" / st.archived_as / "tasks.md"
    assert archived.read_text().count("- [x]") == 2
    assert (repo / "test_fa2.py").exists() and (repo / "test_fb2.py").exists()
