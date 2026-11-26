"""Multi-agent decision procedures: parallel panels, quorum voting, and debate.

* Plan review panel - several reviewers (possibly different models) vote; approval needs a quorum.
* Evaluation panel  - several judges grade every acceptance criterion independently; if they
                      disagree they see each other's reasoning (anonymised) and may revise, for up
                      to ``debate_rounds`` rounds; each criterion then passes only with a quorum.
* Review panel      - specialist reviewers (security, tests, ...) review in parallel; findings
                      are pooled for the tech lead's triage.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Sequence, TypeVar

from . import stages
from .budget import Meter
from .team import REVIEWER_FOCUS

T = TypeVar("T")
R = TypeVar("R")

Panel = Sequence[tuple[str, Meter]]


def parallel(fn: Callable[[T], R], items: Sequence[T], max_workers: int = 8) -> list[R]:
    if len(items) <= 1:
        return [fn(i) for i in items]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as pool:
        return list(pool.map(fn, items))


# ---------------------------------------------------------------- early stopping
def _need(n: int, quorum: str) -> int:
    """Votes required out of ``n`` for a yes under ``quorum``."""
    if quorum == "unanimous":
        return n
    if quorum == "any":
        return 1
    return n // 2 + 1


def _decided(yes: int, no: int, n: int, quorum: str) -> bool:
    need = _need(n, quorum)
    return yes >= need or no > n - need


def _polled(panel: Panel, ask: Callable[[int], R], decided: Callable[[dict[int, R]], bool],
            early_stop: bool, first_batch: int) -> dict[int, R]:
    """Poll panel members in batches until the outcome cannot change (or all have voted)."""
    results: dict[int, R] = {}
    order = list(range(len(panel)))
    batch = len(order) if not early_stop else max(1, first_batch)
    while len(results) < len(order):
        todo = [i for i in order if i not in results][:batch]
        for i, r in zip(todo, parallel(ask, todo)):
            results[i] = r
        if early_stop and decided(results):
            break
        batch = 1
    return results


# ---------------------------------------------------------------- plan review
def plan_review(panel: Panel, review_fn: Callable[[Meter], stages.PlanReview],
                quorum: str, early_stop: bool = True) -> tuple[stages.PlanReview, dict]:
    n = len(panel)

    def decided(res: dict[int, stages.PlanReview]) -> bool:
        yes = sum(r.approved for r in res.values())
        return _decided(yes, len(res) - yes, n, quorum)

    res = _polled(panel, lambda i: review_fn(panel[i][1]), decided, early_stop, _need(n, quorum))
    approvals = sum(r.approved for r in res.values())
    approved = approvals >= _need(n, quorum)
    issues: list[str] = []
    for i, r in sorted(res.items()):
        if not r.approved:
            issues += [f"({panel[i][0]}) {x}" for x in r.issues if x not in issues]
    detail = {"quorum": quorum, "approvals": approvals, "panel": n, "polled": len(res),
              "skipped": n - len(res),
              "votes": {panel[i][0]: r.model_dump() for i, r in sorted(res.items())}}
    return stages.PlanReview(approved=approved, issues=[] if approved else issues), detail


# ---------------------------------------------------------------- evaluation
def _criterion_votes(spec: stages.Spec, ev: stages.Evaluation) -> list[tuple[bool, str]]:
    by_text = {c.criterion.strip(): c for c in ev.criteria}
    out = []
    for i, crit in enumerate(spec.acceptance_criteria):
        c = by_text.get(crit.strip()) or (ev.criteria[i] if i < len(ev.criteria) else None)
        out.append((bool(c and c.met), c.evidence if c else "not assessed"))
    return out


def _agree(spec: stages.Spec, evals: list[stages.Evaluation]) -> bool:
    vectors = {(e.passed, tuple(v for v, _ in _criterion_votes(spec, e))) for e in evals}
    return len(vectors) == 1


def _debate_context(spec: stages.Spec, evals: list[stages.Evaluation], me: int) -> str:
    parts = []
    for j, e in enumerate(evals):
        if j == me:
            continue
        lines = [f"## Judge {chr(65 + j)}: {'PASS' if e.passed else 'FAIL'}"]
        for crit, (met, evid) in zip(spec.acceptance_criteria, _criterion_votes(spec, e)):
            lines.append(f"- {'MET' if met else 'NOT MET'}: {crit} — {evid}")
        if e.bugs:
            lines.append("Bugs: " + "; ".join(e.bugs))
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def evaluate(panel: Panel, spec: stages.Spec, diff: str, report: str, qa: str, quorum: str,
             debate_rounds: int, early_stop: bool = True) -> tuple[stages.Evaluation, dict]:
    n = len(panel)

    def decided(res: dict[int, stages.Evaluation]) -> bool:
        # Only stop early when every judge so far agrees completely and they already form a
        # quorum on every criterion: a remaining judge could not change any outcome by voting,
        # and a unanimous majority leaves no disagreement to debate.
        evs = list(res.values())
        if not _agree(spec, evs):
            return False
        votes = [v for v, _ in _criterion_votes(spec, evs[0])] + [evs[0].passed]
        return all(_decided(len(evs) * v, len(evs) * (not v), n, quorum) for v in votes)

    res = _polled(panel, lambda i: stages.evaluate(panel[i][1], spec, diff, report, qa),
                  decided, early_stop, _need(n, quorum))
    polled = sorted(res)
    evals = [res[i] for i in polled]
    history = [[e.model_dump() for e in evals]]
    for _ in range(debate_rounds):
        if len(evals) < 2 or _agree(spec, evals):
            break
        prev = evals
        evals = parallel(lambda k: stages.evaluate(panel[polled[k]][1], spec, diff, report, qa,
                                                   debate=_debate_context(spec, prev, k)),
                         list(range(len(polled))))
        history.append([e.model_dump() for e in evals])

    votes = [_criterion_votes(spec, e) for e in evals]
    need = _need(n, quorum)
    criteria = []
    for i, crit in enumerate(spec.acceptance_criteria):
        yes = sum(v[i][0] for v in votes)
        evidence = " | ".join(f"{chr(65 + j)}: {'met' if v[i][0] else 'not met'} ({v[i][1][:200]})"
                              for j, v in enumerate(votes))
        criteria.append(stages.CriterionResult(criterion=crit, met=yes >= need,
                                               evidence=f"{yes}/{len(evals)} judges — {evidence}"))
    bugs: list[str] = []
    for e in evals:
        if not e.passed:
            bugs += [b for b in e.bugs if b not in bugs]
    passed = all(c.met for c in criteria) and sum(e.passed for e in evals) >= need
    detail = {"quorum": quorum, "panel": [name for name, _ in panel],
              "polled": [panel[i][0] for i in polled], "skipped": n - len(polled),
              "rounds": len(history), "agreed": _agree(spec, evals), "history": history}
    return stages.Evaluation(passed=passed, criteria=criteria, bugs=[] if passed else bugs), detail


# ---------------------------------------------------------------- specialist review
def review_panel(panel: Panel, spec: stages.Spec, diff: str,
                 prior: list[str] | None = None,
                 guidance: dict[str, str] | None = None) -> list[tuple[str, stages.Review]]:
    def run(item: tuple[str, Meter]) -> stages.Review:
        name, meter = item
        return stages.review_code(meter, spec, diff, focus=REVIEWER_FOCUS.get(name, name),
                                  prior=prior, guidance=(guidance or {}).get(name, ""))
    return list(zip([n for n, _ in panel], parallel(run, panel)))
