"""The agent team: roles, model routing, and team-mode configuration.

Role              Responsibility                                       Falls back to model of
----------------  ---------------------------------------------------  ----------------------
product_manager   spec / OpenSpec proposal + delta specs                planner
architect         plan / design + tasks, task dependency graph          planner
tech_lead         plan-review panel, review triage, escalations         plan_reviewer
developer         parallel builders (one task per worktree)             builder
integrator        merge-conflict resolution on the integration branch   builder
qa                hands-on QA session + evaluation judge panel          evaluator
<x>_reviewer      specialist code reviewers (security, tests, ...)      reviewer
release_manager   release notes / PR description                        reviewer

Every role can be given its own model in harness.toml [models], so a team can mix vendors.
"""
from __future__ import annotations

from dataclasses import dataclass, field

ROLE_FALLBACK = {
    "product_manager": "planner",
    "architect": "planner",
    "tech_lead": "plan_reviewer",
    "developer": "builder",
    "integrator": "builder",
    "qa": "evaluator",
    "release_manager": "reviewer",
    "critic": "reviewer",
    "critic_judge": "evaluator",   # independent of the critic: never grades its own findings
}

REVIEWER_FOCUS: dict[str, str] = {
    "correctness": "functional correctness against the spec, edge cases, error handling, regressions",
    "security": "injection, authn/authz, secrets, unsafe deserialization, path traversal, SSRF, "
                "dependency risk, data exposure, and missing input validation",
    "tests": "whether the tests actually exercise the new behaviour and its edge cases, weak or "
             "tautological assertions, missing negative tests, and flakiness",
    "performance": "algorithmic complexity, N+1 queries, unnecessary I/O, memory growth, blocking "
                   "calls on hot paths",
    "architecture": "fit with existing structure and conventions, coupling, duplication, naming, "
                    "API design, and maintainability",
}

ALL_ROLES = tuple(ROLE_FALLBACK) + tuple(f"{r}_reviewer" for r in REVIEWER_FOCUS)


def fallback_role(role: str) -> str | None:
    if role in ROLE_FALLBACK:
        return ROLE_FALLBACK[role]
    if role.endswith("_reviewer"):
        return "reviewer"
    return None


@dataclass
class TeamConfig:
    enabled: bool = False
    max_parallel: int = 3                     # concurrent developer agents
    reviewers: list[str] = field(default_factory=lambda: list(REVIEWER_FOCUS))
    triage: bool = True                       # tech lead filters reviewer findings
    plan_review_panel: list[str] = field(default_factory=list)   # model specs; [] = tech_lead model
    evaluation_panel: list[str] = field(default_factory=list)    # model specs; [] = qa model
    quorum: str = "majority"                  # majority | unanimous | any
    debate_rounds: int = 1                    # judges see each other's reasoning and may revise
    escalations: int = 1                      # coordinator interventions per task
    release_notes: bool = True
    worktree_root: str | None = None          # default: <tmp>/sdlc-harness-worktrees


def quorum_met(votes: int, n: int, quorum: str) -> bool:
    if n == 0:
        return False
    if quorum == "unanimous":
        return votes == n
    if quorum == "any":
        return votes >= 1
    return votes * 2 > n  # strict majority
