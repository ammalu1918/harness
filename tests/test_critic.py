"""Pre-PR critic: evidence-backed findings, confirmation, independent judging, regression re-checks."""
from __future__ import annotations

import base64
import json
from pathlib import Path

from harness import Config, Harness, ScriptedLLM

from .test_harness import DONE, EVAL_OK, PLAN, REVIEW_OK, SPEC, TEST_CMD, bash, j, repo, sh  # noqa: F401


def write_files(files: dict[str, str]) -> str:
    """Shell command that writes files exactly (base64 avoids quoting problems)."""
    cmds = []
    for path, content in files.items():
        b64 = base64.b64encode(content.encode()).decode()
        d = str(Path(path).parent)
        cmds.append((f"mkdir -p {d} && " if d != "." else "") + f"echo {b64} | base64 -d > {path}")
    return " && ".join(cmds)


def finding(title, severity, path, desc="", expected="", actual=""):
    return {"title": title, "severity": severity, "description": desc or title, "expected": expected,
            "actual": actual, "repro_path": path, "repro_command": f"python -m pytest -q -p no:cacheprovider {path}"}


NEG_TEST = "from calc import add\n\ndef test_negative():\n    assert add(-2, 3) == 1\n"
FLOAT_TEST = "from calc import add\n\ndef test_float():\n    assert add(0.1, 0.2) == 0.3\n"
BIG_TEST = "from calc import add\n\ndef test_big():\n    assert add(10**20, 1) == 10**20 + 1\n"
BOTH_NEG_TEST = "from calc import add\n\ndef test_both_negative():\n    assert add(-1, -1) == -2\n"

CRITIC_C0 = bash(write_files({
    "test_critic_neg.py": NEG_TEST, "test_critic_float.py": FLOAT_TEST,
    "test_critic_big.py": BIG_TEST, "test_critic_both.py": BOTH_NEG_TEST,
    ".harness-critic/findings.json": json.dumps({"notes": "probed signs, floats, big ints", "findings": [
        finding("big ints overflow", "minor", "test_critic_big.py"),           # passes -> dropped
        finding("float sums inexact", "major", "test_critic_float.py"),        # judge rejects
        finding("negative numbers wrong", "blocker", "test_critic_neg.py", expected="1", actual="5"),
        finding("two negatives wrong", "minor", "test_critic_both.py"),        # valid but minor
    ]})}) + " && python -m pytest -q -p no:cacheprovider test_critic_neg.py || true")
CRITIC_EMPTY = bash(write_files({".harness-critic/findings.json": json.dumps({"findings": [], "notes": "fixes hold"})}))

PLAUSIBLE_BUT_WRONG = bash("sed -i 's/a - b/abs(a) + abs(b)/' calc.py && " + TEST_CMD)   # add(2,3)==5 passes


def make(repo: Path, llms: dict, **cfg) -> Harness:
    c = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0, **cfg)
    c.critic.enabled = True
    return Harness(repo, c, llms=llms, log=lambda m: None)


def test_critic_catches_bug_that_passed_tests_eval_and_review(repo: Path):
    judge = ScriptedLLM([j({"verdicts": [
        {"index": 0, "valid": True, "reason": "add must handle negatives"},
        {"index": 1, "valid": False, "reason": "float rounding is not in the spec"},
        {"index": 2, "valid": True, "reason": "wrong sum"}]})])
    builder = ScriptedLLM([
        PLAUSIBLE_BUT_WRONG, DONE,
        bash("sed -i 's/abs(a) + abs(b)/a + b/' calc.py && " + write_files({"test_critic_neg.py": NEG_TEST})
             + " && " + TEST_CMD), DONE])
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": builder,
            "evaluator": ScriptedLLM([j(EVAL_OK), j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK), j(REVIEW_OK)]),
            "critic": ScriptedLLM([CRITIC_C0, DONE, CRITIC_EMPTY, DONE]), "critic_judge": judge}
    h = make(repo, llms)
    st = h.start("fix add")
    assert st.status == "succeeded", st.error

    c0 = json.loads((h.run_dir / "critique_0.json").read_text())
    assert [f["title"] for f in c0["blocking"]] == ["negative numbers wrong"]
    assert [f["title"] for f in c0["minor"]] == ["two negatives wrong"]
    assert [f["title"] for f in c0["rejected"]] == ["float sums inexact"]
    assert [f["title"] for f in c0["unconfirmed"]] == ["big ints overflow"]
    assert c0["unconfirmed"][0]["reason"] == "repro test passes"
    # The judge is a separate role and saw the harness's own re-run output.
    assert "assert 5 == 1" in judge.calls[0][-1]["content"]
    # The developer got the failing test to fix and keep.
    fix_prompt = builder.calls[2][1]["content"]
    assert "[critic] negative numbers wrong" in fix_prompt and "def test_negative" in fix_prompt
    # Next cycle: the saved test was re-run at the new HEAD and now passes.
    c1 = json.loads((h.run_dir / "critique_1.json").read_text())
    assert c1["still_open"] == [] and c1["blocking"] == []
    ev = [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]
    assert any(e["kind"] == "critic_recheck" and e["still_open"] == 0 for e in ev)
    # Branch: fixed code + the regression test the developer kept; none of the critic's scratch files.
    files = sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch).split()
    assert "a + b" in sh(repo, "git", "show", f"{st.branch}:calc.py")
    assert "test_critic_neg.py" in files and "test_critic_float.py" not in files
    assert ".harness-critic/findings.json" not in files
    assert len(sh(repo, "git", "worktree", "list").splitlines()) == 1    # scratch checkouts removed
    # The PR summary reports the critique, including the non-blocking minor finding.
    summary = (h.run_dir / "summary.md").read_text()
    assert "## Critic" in summary and "minor: two negatives wrong" in summary
    assert st.usage["by_stage"]["critique"]["calls"] >= 4


def test_unfixed_finding_stays_open_until_rework_limit(repo: Path):
    one = bash(write_files({"test_critic_neg.py": NEG_TEST, ".harness-critic/findings.json": json.dumps(
        {"findings": [finding("negative numbers wrong", "blocker", "test_critic_neg.py")]})}))
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]),
            "builder": ScriptedLLM([PLAUSIBLE_BUT_WRONG, DONE, bash("echo 'looks fine to me'"), DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK), j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK), j(REVIEW_OK)]),
            "critic": ScriptedLLM([one, DONE, CRITIC_EMPTY, DONE]),
            "critic_judge": ScriptedLLM([j({"verdicts": [{"index": 0, "valid": True, "reason": "bug"}]})])}
    h = make(repo, llms, rework_cycles=1)
    st = h.start("fix add")
    assert st.status == "failed" and "critic still failing" in st.error
    c1 = json.loads((h.run_dir / "critique_1.json").read_text())
    # The developer did not keep the test, so the harness restored the critic's copy and it still fails.
    assert [f["title"] for f in c1["still_open"]] == ["negative numbers wrong"]


def test_invalid_findings_file_does_not_block(repo: Path):
    from .test_harness import FIX
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)]),
            "critic": ScriptedLLM([bash(write_files({".harness-critic/findings.json": "{not json"})), DONE]),
            "critic_judge": ScriptedLLM([])}
    h = make(repo, llms)
    st = h.start("fix add")
    assert st.status == "succeeded", st.error
    ev = [json.loads(l)["kind"] for l in (h.run_dir / "events.jsonl").read_text().splitlines()]
    assert "critic_report_invalid" in ev and ev.index("critique") < ev.index("gate")
