"""Risk-tiered merge gates.

docs  -> only documentation changed: tests may be skipped, auto-merge allowed
low   -> ordinary change: auto-merge allowed if policy says so
high  -> touches a high-blast-radius path or is very large: human approval required
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatch
from typing import Literal

DEFAULT_HIGH_RISK = [
    "*auth*", "*login*", "*session*", "*permission*", "*acl*", "*rbac*",
    "*payment*", "*billing*", "*invoice*", "*stripe*",
    "*migration*", "*migrations/*", "*.sql", "*schema*",
    "*.tf", "*.tfvars", "infra/*", "terraform/*", "k8s/*", "helm/*", "*Dockerfile*",
    "docker-compose*", ".github/workflows/*", ".gitlab-ci*", "*secret*", "*.pem", "*.key",
    "*crypto*", "*security*",
]
DEFAULT_DOCS = ["openspec/*", "*.md", "*.rst", "*.txt", "docs/*", "LICENSE*", "CHANGELOG*"]


@dataclass
class GatePolicy:
    high_risk: list[str] = field(default_factory=lambda: list(DEFAULT_HIGH_RISK))
    docs: list[str] = field(default_factory=lambda: list(DEFAULT_DOCS))
    max_low_risk_lines: int = 400
    auto_merge: Literal["never", "docs", "low"] = "never"
    # Branches the harness must never merge into, by any route (local merge, `approve --merge`,
    # GitHub auto-merge). Merging into them is always a human action on the pull request.
    protected_branches: list[str] = field(default_factory=list)

    def is_protected(self, branch: str | None) -> bool:
        from fnmatch import fnmatch
        return bool(branch) and any(fnmatch(branch, p) for p in self.protected_branches)


@dataclass
class RiskAssessment:
    tier: Literal["docs", "low", "high"]
    reasons: list[str]

    def needs_human(self) -> bool:
        return self.tier == "high"


def _match(path: str, patterns: list[str]) -> str | None:
    low = path.lower()
    for p in patterns:
        if fnmatch(low, p.lower()) or fnmatch(low.rsplit("/", 1)[-1], p.lower()):
            return p
    return None


def is_docs_only(files: list[str], policy: GatePolicy) -> bool:
    return bool(files) and all(_match(f, policy.docs) for f in files)


def assess(files: list[str], lines_changed: int, policy: GatePolicy) -> RiskAssessment:
    reasons = []
    for f in files:
        p = _match(f, policy.high_risk)
        if p:
            reasons.append(f"{f} matches high-risk pattern {p!r}")
    if lines_changed > policy.max_low_risk_lines:
        reasons.append(f"{lines_changed} lines changed (> {policy.max_low_risk_lines})")
    if reasons:
        return RiskAssessment("high", reasons)
    if is_docs_only(files, policy):
        return RiskAssessment("docs", ["documentation-only change"])
    return RiskAssessment("low", ["no high-risk paths touched"])


def may_auto_merge(risk: RiskAssessment, policy: GatePolicy) -> bool:
    if risk.tier == "high" or policy.auto_merge == "never":
        return False
    if policy.auto_merge == "docs":
        return risk.tier == "docs"
    return True
