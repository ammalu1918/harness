"""Token and cost optimisations: caching-friendly context, ladders, caps, gates, early stopping."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.agent import DONE_MARKER, ExecutorAgent
from harness.budget import Budget, Meter
from harness.config import CostConfig
from harness.consensus import evaluate as panel_evaluate, plan_review as panel_plan_review
from harness.llm import Completion
from harness.stages import Evaluation, PlanReview, Spec
from harness.team import TeamConfig
from harness.workspace import LocalWorkspace

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, bash, j, repo, sh  # noqa: F401


class Priced(ScriptedLLM):
    """ScriptedLLM that charges a fixed price per call."""

    def __init__(self, script, price: float, name: str = "priced"):
        super().__init__(script, name)
        self.price = price

    def complete(self, messages):
        c = super().complete(messages)
        return Completion(c.text, 1000, 100, self.price, cache_read_tokens=500)


def make(repo: Path, llms: dict, cost: dict | None = None, **cfg) -> Harness:
    c = CostConfig()
    for k, v in (cost or {}).items():
        setattr(c, k, v)
    base = dict(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0, cost=c)
    base.update(cfg)
    return Harness(repo, Config(**base), llms=llms, log=lambda m: None)


def events(h: Harness) -> list[dict]:
    return [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]


# ---------------------------------------------------------------- caching-friendly context
def test_agent_context_prefix_stays_stable_until_one_batch_compaction(tmp_path: Path):
    seen: list[list[dict]] = []

    def script(messages):
        seen.append([dict(m) for m in messages])
        return bash("python -c \"print('x' * 3000)\"") if len(seen) < 12 else DONE

    agent = ExecutorAgent(Meter(ScriptedLLM(script), Budget(), "builder"), LocalWorkspace(tmp_path),
                          max_steps=20, keep_full_observations=2)
    agent.compact_trigger_chars = 20_000
    agent.run("go")
    rewrites = 0
    for prev, cur in zip(seen, seen[1:]):
        if cur[:len(prev)] != prev:      # history was rewritten -> provider cache invalidated
            rewrites += 1
    # The old per-step trimming rewrote history on every step once past the window (~9 of 11
    # steps here); batch compaction rewrites it only when the threshold is crossed.
    assert 1 <= rewrites <= 2 and len(seen) == 12
    assert max(sum(len(m["content"]) for m in msgs) for msgs in seen) < 20_000 + 4_000


# ---------------------------------------------------------------- model ladder
def test_ladder_starts_cheap_and_escalates_on_failed_verification(repo: Path):
    cheap = Priced([DONE], 0.01, "cheap:model")          # does nothing -> tests fail
    strong = Priced([FIX, DONE], 0.10, "strong:model")   # fixes it
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "evaluator": ScriptedLLM([j(EVAL_OK)]),
            "reviewer": ScriptedLLM([j(REVIEW_OK)]),
            "ladder:cheap:model": cheap, "ladder:strong:model": strong}
    h = make(repo, llms, {"developer_ladder": ["cheap:model", "strong:model"]})
    st = h.start("fix add")
    assert st.status == "succeeded", st.error
    tasks = [e for e in events(h) if e["kind"] == "task"]
    assert [t["model"] for t in tasks] == ["cheap:model", "strong:model"]
    assert set(st.usage["by_model"]) >= {"cheap:model", "strong:model"}
    assert st.usage["by_task"]["t1-fix-add"]["calls"] == 3
    # The strong rung got the cheap attempt's failure as feedback.
    assert "Verification failed" in strong.calls[0][1]["content"]


def test_session_cap_ends_attempt_not_run(tmp_path: Path):
    llm = Priced(lambda m: bash("echo working"), 0.4)
    meter = Meter(llm, Budget(), "builder", session_cap_usd=1.0)
    res = ExecutorAgent(meter, LocalWorkspace(tmp_path), max_steps=50).run("go")
    assert res.status == "budget" and len(llm.calls) == 3   # 0.4 * 3 >= 1.0


# ---------------------------------------------------------------- soft budget gate
def test_soft_budget_pauses_for_approval_then_continues(repo: Path):
    llms = {"planner": Priced([j(SPEC), j(PLAN)], 1.0), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    h = make(repo, llms, {"soft_limit_usd": 0.5})
    st = h.start("fix add")
    assert st.status == "awaiting_approval" and st.pending_gate == "budget"
    assert st.stage == "plan"            # paused at the first stage boundary past the limit
    st = h.approve(st.id, budget=10.0)
    assert st.status == "succeeded", st.error
    assert st.soft_limit_usd == 10.0
    assert any(e["kind"] == "budget_raised" for e in events(h))


# ---------------------------------------------------------------- early-stopping panels
def _meter(script):
    return Meter(ScriptedLLM(script), Budget(), "j")


def test_plan_panel_stops_when_majority_is_decided():
    yes = j({"approved": True, "issues": []})
    no = j({"approved": False, "issues": ["missing tests"]})
    from harness import stages
    panel = [("a", _meter([yes])), ("b", _meter([yes])), ("c", _meter([]))]  # c must not be called
    review, detail = panel_plan_review(panel, lambda m: stages.review_plan(
        m, Spec(**SPEC), stages.Plan(**PLAN)), "majority")
    assert review.approved and detail["skipped"] == 1
    panel = [("a", _meter([yes])), ("b", _meter([no])), ("c", _meter([no]))]
    review, detail = panel_plan_review(panel, lambda m: stages.review_plan(
        m, Spec(**SPEC), stages.Plan(**PLAN)), "majority")
    assert not review.approved and detail["skipped"] == 0 and "(b) missing tests" in review.issues
    # Disabled: everyone votes.
    panel = [("a", _meter([yes])), ("b", _meter([yes])), ("c", _meter([yes]))]
    _, detail = panel_plan_review(panel, lambda m: stages.review_plan(
        m, Spec(**SPEC), stages.Plan(**PLAN)), "majority", early_stop=False)
    assert detail["skipped"] == 0


def test_evaluation_panel_skips_judge_when_first_two_agree():
    spec = Spec(**SPEC)
    panel = [("a", _meter([j(EVAL_OK)])), ("b", _meter([j(EVAL_OK)])), ("c", _meter([]))]
    ev, detail = panel_evaluate(panel, spec, "diff", "tests ok", "", "majority", 1)
    assert ev.passed and detail["skipped"] == 1 and detail["rounds"] == 1
    fail = {"passed": False, "criteria": [{"criterion": spec.acceptance_criteria[0], "met": False,
                                           "evidence": "no"}], "bugs": ["b"]}
    panel = [("a", _meter([j(EVAL_OK), j(EVAL_OK)])), ("b", _meter([j(fail), j(EVAL_OK)])),
             ("c", _meter([j(EVAL_OK), j(EVAL_OK)]))]
    ev, detail = panel_evaluate(panel, spec, "diff", "tests ok", "", "majority", 1)
    assert detail["skipped"] == 0 and detail["rounds"] == 2 and ev.passed  # disagreement -> full panel + debate


# ---------------------------------------------------------------- incremental review + noise filter
def test_rework_rereview_sees_only_new_changes_and_prior_findings(repo: Path):
    blocker = {"verdict": "request_changes", "summary": "x", "findings": [
        {"severity": "blocker", "file": "calc.py", "issue": "add lacks a docstring", "suggestion": "add one"}]}
    reviewer = ScriptedLLM([j(blocker), j(REVIEW_OK)])
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]),
            "builder": ScriptedLLM([FIX, DONE, bash("sed -i '1a\\    \"\"\"Sum.\"\"\"' calc.py && "
                                                    "printf '{\"lock\": 1}\\n' > package-lock.json"), DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK), j(EVAL_OK)]), "reviewer": reviewer}
    st = make(repo, llms).start("fix add")
    assert st.status == "succeeded", st.error
    first, second = reviewer.calls[0][-1]["content"], reviewer.calls[1][-1]["content"]
    assert "-    return a - b" in first and "# Re-review" not in first
    assert "# Re-review" in second and "add lacks a docstring" in second
    assert "-    return a - b" not in second and '"""Sum."""' in second   # only the fix commit
    assert '{"lock": 1}' not in second and "omitted from this diff: package-lock.json" in second
    assert len(second) < len(first) + 600


# ---------------------------------------------------------------- skipped calls + reporting
def test_team_single_task_skips_architect_graph_call(repo: Path):
    t = TeamConfig(enabled=True, reviewers=["correctness"], release_notes=False,
                   worktree_root=str(repo.parent / "wt"))
    llms = {"product_manager": ScriptedLLM([j(SPEC)]), "architect": ScriptedLLM([j(PLAN)]),  # no graph call
            "developer": ScriptedLLM([FIX, DONE]), "qa": ScriptedLLM([j(EVAL_OK)]),
            "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = make(repo, llms, team=t).start("fix add")
    assert st.status == "succeeded", st.error
    assert len(llms["architect"].calls) == 1


def test_usage_buckets_and_cost_report(repo: Path, capsys):
    from harness.cli import main
    llms = {"planner": Priced([j(SPEC), j(PLAN)], 0.02), "builder": Priced([FIX, DONE], 0.05),
            "evaluator": Priced([j(EVAL_OK)], 0.03), "reviewer": Priced([j(REVIEW_OK)], 0.04)}
    st = make(repo, llms).start("fix add")
    assert st.status == "succeeded", st.error
    u = st.usage
    assert u["cost_usd"] == pytest.approx(0.04 + 0.10 + 0.03 + 0.04)
    assert set(u["by_stage"]) == {"spec", "plan", "build", "evaluate", "review"}
    assert u["cache_read_tokens"] == 500 * 6 and 0 < u["cache_hit_rate"] < 1
    assert main(["--repo", str(repo), "cost"]) == 0
    out = capsys.readouterr().out
    assert "by role" in out and "by stage" in out and "hit rate" in out and "builder" in out
