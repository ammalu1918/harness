"""Configuration: defaults <- <repo>/harness.toml <- CLI overrides."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .gates import DEFAULT_DOCS, DEFAULT_HIGH_RISK, GatePolicy
from .pr import PRConfig
from .team import ALL_ROLES, TeamConfig, fallback_role

ROLES = ("planner", "plan_reviewer", "builder", "evaluator", "reviewer")


DEFAULT_DIFF_EXCLUDE = [
    "*.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "go.sum", "Cargo.lock",
    "poetry.lock", "uv.lock", "*.min.js", "*.min.css", "*.map", "*.snap", "*.pb.go", "*_pb2.py",
    "dist/*", "vendor/*", "node_modules/*", "*.svg", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.ico",
    "*.pdf", "*.woff", "*.woff2", "*.ttf",
]


@dataclass
class CostConfig:
    # Coding sessions start on the first (cheapest) model and move up one rung per failed
    # verification; tests and gates decide what is accepted, so quality is preserved.
    developer_ladder: list[str] = field(default_factory=list)
    session_cap_usd: float | None = None     # one agent session; exceeding fails the attempt
    soft_limit_usd: float | None = None      # pause for human approval at a stage boundary
    early_stop_panels: bool = True           # stop polling judges once the vote is decided
    incremental_review: bool = True          # rework cycles re-review only the new changes
    diff_exclude: list[str] = field(default_factory=lambda: list(DEFAULT_DIFF_EXCLUDE))
    prompt_cache: bool = True                # Anthropic cache_control breakpoints
    compact_trigger_chars: int = 120_000     # agent context size that triggers batch compaction


@dataclass
class CriticConfig:
    enabled: bool = False             # `harness init` turns it on
    max_steps: int = 30               # critic agent session length
    max_findings: int = 5             # most severe first
    block_on: list[str] = field(default_factory=lambda: ["blocker", "major"])
    validate: bool = True             # independent judge filters findings before rework


@dataclass
class OpencodeConfig:
    bin: str = "opencode"
    model: str | None = None                       # provider/model for every opencode session
    models: dict[str, str] = field(default_factory=dict)  # per harness role, provider/model
    env: dict[str, str] = field(default_factory=dict)     # extra env for opencode processes
    timeout: float = 1800                          # seconds per opencode session


# Defaults: everything through GitHub Copilot via opencode (no API key needed, just
# `opencode auth login`), with the stronger model on the roles that plan, lead and attack.
DEFAULT_MODEL = "opencode:github-copilot/claude-haiku-5.5"
STRONG_MODEL = "opencode:github-copilot/claude-sonnet-5.5"
STRONG_ROLES = ("architect", "critic", "tech_lead")


def default_role_models() -> dict[str, str]:
    return {r: STRONG_MODEL for r in STRONG_ROLES}


@dataclass
class Config:
    # model spec per role; falls back to default_model
    default_model: str = DEFAULT_MODEL
    models: dict[str, str] = field(default_factory=default_role_models)
    pricing: dict[str, tuple[float, float]] = field(default_factory=dict)

    test_command: str | None = None
    setup_command: str | None = None
    instructions: list[str] = field(default_factory=lambda: ["AGENTS.md", "CLAUDE.md"])

    workspace: str = "local"          # local | docker
    docker_image: str = "python:3.12-slim"
    docker_network: str = "none"

    max_cost_usd: float | None = 25.0
    max_calls: int | None = 600
    builder_max_steps: int = 40
    probe_max_steps: int = 15        # 0 disables the hands-on QA session
    task_attempts: int = 3
    rework_cycles: int = 2
    plan_revisions: int = 2
    command_timeout: float = 300
    test_timeout: float = 900

    gates: GatePolicy = field(default_factory=GatePolicy)
    team: TeamConfig = field(default_factory=TeamConfig)

    # Agent engine for agentic sessions: "bash" (built-in loop) or "opencode" (opencode run)
    engine: str = "bash"
    opencode: OpencodeConfig = field(default_factory=OpencodeConfig)
    cost: CostConfig = field(default_factory=CostConfig)
    critic: CriticConfig = field(default_factory=CriticConfig)
    pr: PRConfig = field(default_factory=PRConfig)
    skills: bool = True               # [skills] enabled: give agents the repo's SKILL.md packs
    sign_commits: bool = False        # [git] sign_commits: only if signing never prompts
    git_timeout: float = 300

    # OpenSpec mode: planning artifacts are an OpenSpec change (proposal/specs/design/tasks)
    spec_mode: str = "native"          # native | openspec
    openspec_bin: str = "openspec"     # e.g. "npx -y @fission-ai/openspec@latest"
    openspec_init: bool = True         # run `openspec init` if the repo has no openspec/
    openspec_archive: bool = True      # archive the change (update main specs) when accepted
    approve_proposal: bool = False     # pause for human approval after the proposal is written
    author_max_steps: int = 25
    validate_fix_attempts: int = 2

    def model_for(self, role: str) -> str:
        r: str | None = role
        while r:
            if r in self.models:
                return self.models[r]
            r = fallback_role(r)
        return self.default_model

    @classmethod
    def load(cls, repo: Path, overrides: dict | None = None) -> "Config":
        cfg = cls()
        path = repo / "harness.toml"
        if path.exists():
            cfg._apply_toml(tomllib.loads(path.read_text()))
        for k, v in (overrides or {}).items():
            if v is None:
                continue
            if k == "default_model" and v != DEFAULT_MODEL and cfg.models == default_role_models():
                cfg.models = {}
            if k == "models":
                cfg.models.update(v)
            elif k == "auto_merge":
                cfg.gates.auto_merge = v
            elif k == "pr":
                for pk, pv in v.items():
                    if pv is not None:
                        setattr(cfg.pr, pk, pv)
            elif k == "critic":
                for ck, cv in v.items():
                    if cv is not None:
                        setattr(cfg.critic, ck, cv)
            elif k == "cost":
                for ck, cv in v.items():
                    if cv is not None:
                        setattr(cfg.cost, ck, cv)
            elif k == "opencode":
                for ok_, ov in v.items():
                    if ov is not None:
                        setattr(cfg.opencode, ok_, ov)
            elif k == "team":
                for tk, tv in v.items():
                    if tv is not None:
                        setattr(cfg.team, tk, tv)
            else:
                setattr(cfg, k, v)
        return cfg

    def _apply_toml(self, d: dict) -> None:
        m = d.get("models", {})
        if "default" in m:
            self.default_model = m["default"]
            if m["default"] != DEFAULT_MODEL:
                # The built-in Sonnet pins belong to the built-in Copilot default; a different
                # default applies to every role unless a role is set explicitly below.
                self.models = {}
        self.models.update({r: m[r] for r in ROLES + ALL_ROLES if r in m})
        self.pricing.update({k: tuple(v) for k, v in d.get("pricing", {}).items()})
        p = d.get("project", {})
        self.test_command = p.get("test_command", self.test_command)
        self.setup_command = p.get("setup_command", self.setup_command)
        self.instructions = p.get("instructions", self.instructions)
        w = d.get("workspace", {})
        self.workspace = w.get("kind", self.workspace)
        self.docker_image = w.get("image", self.docker_image)
        self.docker_network = w.get("network", self.docker_network)
        for k, v in d.get("limits", {}).items():
            if hasattr(self, k):
                setattr(self, k, v)
        o = d.get("openspec", {})
        if o.get("enabled"):
            self.spec_mode = "openspec"
        for k_toml, k in (("bin", "openspec_bin"), ("init", "openspec_init"),
                          ("archive", "openspec_archive"), ("approve_proposal", "approve_proposal"),
                          ("author_max_steps", "author_max_steps"),
                          ("validate_fix_attempts", "validate_fix_attempts")):
            if k_toml in o:
                setattr(self, k, o[k_toml])
        self.skills = d.get("skills", {}).get("enabled", self.skills)
        g_ = d.get("git", {})
        self.sign_commits = g_.get("sign_commits", self.sign_commits)
        self.git_timeout = g_.get("timeout", self.git_timeout)
        for k, v in d.get("pr", {}).items():
            if hasattr(self.pr, k):
                setattr(self.pr, k, v)
        for k, v in d.get("critic", {}).items():
            if hasattr(self.critic, k):
                setattr(self.critic, k, v)
        for k, v in d.get("cost", {}).items():
            if hasattr(self.cost, k):
                setattr(self.cost, k, v)
        oc = d.get("opencode", {})
        if oc.get("enabled"):
            self.engine = "opencode"
        for k in ("bin", "model", "models", "env", "timeout"):
            if k in oc:
                setattr(self.opencode, k, oc[k])
        for k, v in d.get("team", {}).items():
            if hasattr(self.team, k):
                setattr(self.team, k, v)
        g = d.get("gates", {})
        self.gates = GatePolicy(
            high_risk=g.get("high_risk", list(DEFAULT_HIGH_RISK)) + g.get("extra_high_risk", []),
            docs=g.get("docs", list(DEFAULT_DOCS)),
            max_low_risk_lines=g.get("max_low_risk_lines", 400),
            auto_merge=g.get("auto_merge", "never"),
            protected_branches=g.get("protected_branches", []),
        )
