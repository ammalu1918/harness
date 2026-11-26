"""Project onboarding: `harness init` (scaffold) and `harness doctor` (preflight checks)."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import gitops

PRESETS = ("solo", "team", "enterprise")


# ---------------------------------------------------------------- stack detection
@dataclass
class Stack:
    name: str
    test_command: str | None
    setup_command: str | None
    docker_image: str


def detect_stack(repo: Path) -> Stack:
    def has(*names: str) -> bool:
        return any((repo / n).exists() for n in names)

    if has("pyproject.toml", "setup.py", "setup.cfg", "requirements.txt", "pytest.ini"):
        setup = None
        if has("pyproject.toml", "setup.py"):
            setup = "pip install -e ."
            text = (repo / "pyproject.toml").read_text() if has("pyproject.toml") else ""
            if "[project.optional-dependencies]" in text and "dev" in text:
                setup = "pip install -e '.[dev]'"
        elif has("requirements.txt"):
            setup = "pip install -r requirements.txt"
        return Stack("python", "python -m pytest -q", setup, "python:3.12")
    if has("package.json"):
        try:
            pkg = json.loads((repo / "package.json").read_text())
        except json.JSONDecodeError:
            pkg = {}
        runner = "pnpm" if has("pnpm-lock.yaml") else "yarn" if has("yarn.lock") else "npm"
        install = {"pnpm": "pnpm install --frozen-lockfile", "yarn": "yarn install --frozen-lockfile",
                   "npm": "npm ci" if has("package-lock.json") else "npm install"}[runner]
        test = f"{runner} test" if (pkg.get("scripts") or {}).get("test") else None
        return Stack("node", test, install, "node:22")
    if has("go.mod"):
        return Stack("go", "go test ./...", "go mod download", "golang:1.23")
    if has("Cargo.toml"):
        return Stack("rust", "cargo test", "cargo fetch", "rust:1")
    if has("pom.xml"):
        return Stack("java-maven", "mvn -q test", None, "maven:3-eclipse-temurin-21")
    if has("build.gradle", "build.gradle.kts"):
        return Stack("java-gradle", "./gradlew test", None, "gradle:jdk21")
    if has("Makefile") and "test:" in (repo / "Makefile").read_text(errors="replace"):
        return Stack("make", "make test", None, "ubuntu:24.04")
    return Stack("new", None, None, "python:3.12")


# ---------------------------------------------------------------- harness.toml
def render_config(preset: str, stack: Stack, model: str | None, openspec: bool, opencode: bool,
                  team: bool, pr: bool = False) -> str:
    from .config import DEFAULT_MODEL, STRONG_MODEL
    model = model or DEFAULT_MODEL
    team = team or preset in ("team", "enterprise")
    q = lambda v: json.dumps(v)  # noqa: E731  TOML-compatible basic strings
    test = f"test_command  = {q(stack.test_command)}" if stack.test_command else \
        "# test_command = \"...\"    # not detected; for a new project the planner proposes one"
    setup = f"setup_command = {q(stack.setup_command)}" if stack.setup_command else \
        "# setup_command = \"...\""
    cap, soft, hard = {"solo": (2, 10, 25), "team": (3, 20, 50), "enterprise": (5, 50, 150)}[preset]
    auto_merge = "never" if preset == "enterprise" else "docs"
    lines = [
        f"# sdlc-harness configuration (preset: {preset}, detected stack: {stack.name}).",
        "# Every key is optional; see the README for the full reference. CLI flags override this file.",
        "",
        "[models]",
        f"default = {q(model)}",
        *([f"architect = {q(STRONG_MODEL)}   # stronger model where judgement matters",
           f"critic    = {q(STRONG_MODEL)}",
           f"tech_lead = {q(STRONG_MODEL)}   # the lead: plan review, triage, escalations"]
          if model == DEFAULT_MODEL else
          ["# Spend on judgement, save on boilerplate (uncomment to tune):",
           "# architect = \"...\"", "# critic    = \"...\"", "# tech_lead = \"...\""]),
        "",
        "[pricing]   # USD per million tokens [input, output(, cache_write, cache_read)]; enables cost budgets",
        "# \"claude-sonnet-5-5\" = [2.0, 10.0, 2.5, 0.10]   # check current prices at platform.claude.com",
        "",
        "[project]",
        test,
        setup,
        "",
        "[workspace]",
        f"kind  = {q('docker' if preset == 'enterprise' else 'local')}   # local runs agent commands on this machine; docker isolates them",
        f"image = {q(stack.docker_image)}",
        "network = \"none\"",
        "",
        "[limits]",
        f"max_cost_usd   = {hard}",
        "task_attempts  = 3",
        "rework_cycles  = 2",
        "plan_revisions = 2",
        "",
        "[cost]",
        "# developer_ladder = [\"anthropic:claude-haiku-5-5\", \"anthropic:claude-sonnet-5-5\", \"anthropic:claude-opus-5-5\"]",
        f"session_cap_usd = {cap}",
        f"soft_limit_usd  = {soft}",
        "",
        "[gates]",
        f"auto_merge = {q(auto_merge)}   # never | docs | low (never applies to protected branches)",
        "protected_branches = [\"main\", \"master\"]   # the harness never merges into these: you merge the PR",
        "# extra_high_risk = [\"src/billing/*\"]",
        "",
        "[pr]       # push the run branch and open a pull request (GitHub, needs `gh auth login`)",
        f"enabled = {str(pr).lower()}",
        "draft_for_approval = true   # high-risk runs open as draft PRs; `harness approve` marks them ready",
        "github_auto_merge  = false  # when the gate allows auto-merge, enable GitHub auto-merge instead",
        "# labels    = [\"sdlc-harness\"]",
        "# reviewers = [\"your-team\"]",
        "",
        "[critic]   # attacks the finished change before the PR; findings must come with a failing test",
        "enabled = true",
        f"max_findings = {3 if preset == 'solo' else 5}",
        "block_on = [\"blocker\", \"major\"]",
        "",
        "[openspec]",
        f"enabled = {str(openspec).lower()}",
        f"approve_proposal = {str(openspec and preset != 'solo').lower()}",
        "",
        "[team]",
        f"enabled = {str(team).lower()}",
        f"max_parallel = {3 if team else 1}",
        "reviewers = [\"correctness\", \"security\", \"tests\"" +
        (", \"performance\", \"architecture\"]" if preset == "enterprise" else "]"),
        "# evaluation_panel = [\"anthropic:claude-opus-5-5\", \"openai:gpt-5.6\"]",
        "",
        "[opencode]",
        f"enabled = {str(opencode or model.startswith('opencode:')).lower()}"
        + ("   # models come through opencode, so agent sessions run there too"
           if model.startswith("opencode:") and not opencode else ""),
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- CI workflow
GITHUB_WORKFLOW = """\
# Runs the sdlc-harness from the Actions tab and opens a pull request with the result.
# Required secret: ANTHROPIC_API_KEY (and/or OPENAI_API_KEY, matching harness.toml).
# The pull request review is the human gate: high-risk runs are opened as draft PRs.
name: sdlc-harness
on:
  workflow_dispatch:
    inputs:
      intent:
        description: "What should be built or changed?"
        required: true
      change:
        description: "Or: an existing OpenSpec change id to implement"
        required: false
permissions:
  contents: write
  pull-requests: write
concurrency:
  group: sdlc-harness-${{ github.ref }}
jobs:
  harness:
    runs-on: ubuntu-latest
    timeout-minutes: 120
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - uses: actions/setup-node@v4
        with: { node-version: "22" }
      - name: Install harness
        run: |
          pip install __HARNESS_SOURCE__
          enabled() { python -c "import tomllib,sys;c=tomllib.load(open('harness.toml','rb'));sys.exit(0 if c.get('$1',{}).get('enabled') else 1)"; }
          if enabled openspec; then npm install -g @fission-ai/openspec; fi
          if enabled opencode; then npm install -g opencode-ai; fi
      - name: Project setup
        run: __SETUP__
      - name: Run harness (pushes the branch and opens the PR)
        env:
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
          OPENAI_API_KEY: ${{ secrets.OPENAI_API_KEY }}
          GH_TOKEN: ${{ github.token }}
          INTENT: ${{ inputs.intent }}
          CHANGE: ${{ inputs.change }}
        run: |
          git config user.name "sdlc-harness"
          git config user.email "sdlc-harness@users.noreply.github.com"
          if [ -n "$CHANGE" ]; then
            harness run --change "$CHANGE" --no-input --pr
          else
            harness run "$INTENT" --no-input --pr
          fi
          harness status
          harness cost || true
      - name: Upload run artifacts
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: harness-run
          path: .harness/runs/
          include-hidden-files: true
"""


def render_workflow(harness_source: str, setup: str | None) -> str:
    return (GITHUB_WORKFLOW.replace("__HARNESS_SOURCE__", harness_source)
            .replace("__SETUP__", setup or "echo 'no setup command'"))


# ---------------------------------------------------------------- init
def _git(repo: Path, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return gitops.run(repo, *args, timeout=timeout)


def init_project(repo: Path, preset: str = "solo", model: str | None = None,
                 openspec: bool = False, opencode: bool = False, team: bool = False,
                 ci: str | None = None, harness_source: str = "sdlc-harness",
                 openspec_bin: str = "openspec", force: bool = False,
                 commit: bool = False, say: Callable[[str], None] | None = None,
                 pr: bool = False, agents_md: bool = False) -> list[str]:
    """Scaffold a repository for the harness. Returns human-readable log lines.

    ``say`` receives each line as it happens, so slow steps are visible instead of looking hung.
    """
    repo = repo.resolve()
    repo.mkdir(parents=True, exist_ok=True)

    class _Log(list):
        def append(self, line: str) -> None:  # type: ignore[override]
            super().append(line)
            if say:
                say(line)
    log: list[str] = _Log()

    top = _git(repo, "rev-parse", "--show-toplevel")
    inside = top.returncode == 0
    if inside and Path(top.stdout.strip()).resolve() != repo:
        parent = top.stdout.strip()
        if _git(repo, "ls-files", ".").stdout.strip():
            raise RuntimeError(f"{repo} is a subfolder of the git repository at {parent}. "
                               f"Run `harness init` from {parent} instead.")
        log.append(f"note: this folder is inside the git repository at {parent}; "
                   "creating a separate repository here")
        inside = False
    if not inside:
        r = _git(repo, "init", "-q", "-b", "main")
        if r.returncode != 0:  # git < 2.28 has no -b
            _git(repo, "init", "-q")
            _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
        log.append("initialised git repository (branch main)")
    stack = detect_stack(repo)
    log.append(f"detected stack: {stack.name}"
               + (f" (tests: `{stack.test_command}`)" if stack.test_command else ""))

    cfg = repo / "harness.toml"
    if cfg.exists() and not force:
        log.append("harness.toml exists; kept (use --force to regenerate)")
    else:
        cfg.write_text(render_config(preset, stack, model, openspec, opencode, team, pr))
        log.append(f"wrote harness.toml (preset {preset})")

    gi = repo / ".gitignore"
    existing = gi.read_text() if gi.exists() else ""
    if ".harness/" not in existing.splitlines():
        gi.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n")
                      + "# sdlc-harness run artifacts\n.harness/\n")
        log.append("added .harness/ to .gitignore")

    if openspec:
        if (repo / "openspec").is_dir():
            log.append("openspec/ already present")
        else:
            log.append("running `openspec init` (can take up to a minute the first time)...")
            try:
                subprocess.run([*shlex.split(openspec_bin), "init", "--tools", "none", "--no-animation",
                                "--scope", "project", "."], cwd=repo, check=True, capture_output=True,
                               text=True, stdin=subprocess.DEVNULL, timeout=120,
                               env={**os.environ, "OPENSPEC_TELEMETRY": "0", "CI": "1"})
                log.append("initialised OpenSpec (openspec/)")
            except (OSError, subprocess.SubprocessError) as e:
                log.append(f"WARNING: could not run `openspec init` ({e}); the harness will run it "
                           "on the first run, or install it: npm i -g @fission-ai/openspec")

    if opencode:
        from .config import Config
        from .opencode import install
        from .orchestrator import Harness
        if _git(repo, "rev-parse", "HEAD").returncode != 0:
            pass  # Harness() only needs a repo, not a commit
        h = Harness(repo, Config.load(repo), log=lambda m: None)
        written, skipped = install(repo / ".opencode", h._opencode_files(), force=force)
        log.append(f"installed opencode team: {len(written)} files"
                   + (f", {len(skipped)} kept" if skipped else ""))

    from .skills import add_harness_section, project_instructions
    if agents_md:
        log.append(add_harness_section(repo))
    else:
        found = project_instructions(repo).files
        if found:
            log.append(f"found {', '.join(found)}: every agent will receive it as project rules")

    if ci == "github":
        wf = repo / ".github" / "workflows" / "sdlc-harness.yml"
        if wf.exists() and not force:
            log.append(f"{wf.relative_to(repo)} exists; kept")
        else:
            wf.parent.mkdir(parents=True, exist_ok=True)
            wf.write_text(render_workflow(harness_source, stack.setup_command))
            log.append(f"wrote {wf.relative_to(repo)} (add secret ANTHROPIC_API_KEY in repo settings)")

    if commit:
        log.append("committing...")
        _git(repo, "add", "-A")
        if _git(repo, "diff", "--cached", "--quiet").returncode != 0:
            from .config import Config
            sign = Config.load(repo).sign_commits
            has_identity = bool(_git(repo, "config", "user.email").stdout.strip()
                                and _git(repo, "config", "user.name").stdout.strip())
            # Your identity if git has one; never wait on a signing prompt or a hook.
            args = (["-c", f"commit.gpgsign={str(sign).lower()}"] if has_identity
                    else gitops.ident())
            try:
                r = _git(repo, *args, "commit", "-q", "--no-verify", "-m", "chore: set up sdlc-harness")
            except gitops.GitError as e:
                raise RuntimeError(f"committing the setup failed: {e}") from e
            if r.returncode != 0:
                log.append(f"commit failed: {r.stderr.strip()}  (commit the files yourself)")
            else:
                log.append("committed setup")
                wants_sign = _git(repo, "config", "--bool", "commit.gpgsign").stdout.strip() == "true"
                if wants_sign and not sign:
                    log.append("note: that commit is unsigned (your git config asks for signed commits; "
                               "the harness never waits on a passphrase). Sign it if you need to: "
                               "git commit --amend --no-edit -S")
        else:
            log.append("nothing to commit")
    return log


# ---------------------------------------------------------------- doctor
@dataclass
class Check:
    level: str  # ok | warn | fail
    what: str
    detail: str = ""

    def __str__(self) -> str:
        mark = {"ok": "✓", "warn": "!", "fail": "✗"}[self.level]
        return f"  {mark} {self.what}" + (f": {self.detail}" if self.detail else "")


def _version(cmd: list[str]) -> str | None:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        return (p.stdout or p.stderr).strip().splitlines()[0] if p.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, IndexError):
        return None


def doctor(repo: Path, run_tests: bool = False) -> list[Check]:
    from .config import ROLES, Config
    from .team import ALL_ROLES
    out: list[Check] = []
    v = sys.version_info
    out.append(Check("ok" if v >= (3, 11) else "fail", "python", f"{v.major}.{v.minor}"))
    gv = _version(["git", "--version"])
    out.append(Check("ok" if gv else "fail", "git", gv or "not found"))
    if _git(repo, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
        out.append(Check("fail", "repository", f"{repo} is not a git repository (run `harness init`)"))
        return out
    if _git(repo, "rev-parse", "HEAD").returncode != 0:
        out.append(Check("fail", "repository", "no commits yet: commit harness.toml first"))
    elif _git(repo, "status", "--porcelain").stdout.strip():
        out.append(Check("warn", "repository", "uncommitted changes: runs need a clean working tree"))
    else:
        out.append(Check("ok", "repository", "clean"))
    top = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    if top and Path(top).resolve() != repo.resolve():
        out.append(Check("warn", "repository", f"this is a subfolder of {top}; run the harness from there"))
    if _git(repo, "config", "--bool", "commit.gpgsign").stdout.strip() == "true":
        out.append(Check("ok", "commit signing",
                         "your git signs commits; harness commits are unsigned so it never waits on a "
                         "passphrase ([git] sign_commits = true to sign, only if signing never prompts)"))
    hooks = _git(repo, "config", "core.hooksPath").stdout.strip()
    if hooks:
        out.append(Check("ok", "git hooks", f"core.hooksPath={hooks}; harness commits skip hooks (--no-verify)"))

    cfg_path = repo / "harness.toml"
    if not cfg_path.exists():
        out.append(Check("warn", "harness.toml", "missing; defaults apply (run `harness init`)"))
    else:
        try:
            tomllib.loads(cfg_path.read_text())
            out.append(Check("ok", "harness.toml", "parses"))
        except tomllib.TOMLDecodeError as e:
            out.append(Check("fail", "harness.toml", str(e)))
            return out
    cfg = Config.load(repo)

    specs = {cfg.model_for(r) for r in ROLES + ALL_ROLES} | set(cfg.cost.developer_ladder) \
        | set(cfg.team.evaluation_panel) | set(cfg.team.plan_review_panel)
    providers = {s.partition(":")[0] for s in specs}
    keys = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY",
            "openai-compat": "OPENAI_COMPAT_API_KEY"}
    for p in sorted(providers):
        if p in keys:
            ok = bool(os.environ.get(keys[p]))
            level = "ok" if ok else ("warn" if p == "openai-compat" else "fail")
            out.append(Check(level, f"provider {p}", f"{keys[p]} {'set' if ok else 'not set'}"))
        elif p == "litellm":
            try:
                import litellm  # type: ignore  # noqa: F401
                out.append(Check("ok", "provider litellm", "installed"))
            except ImportError:
                out.append(Check("fail", "provider litellm", "pip install 'sdlc-harness[litellm]'"))
        elif p == "opencode":
            pass  # checked with the engine below
        else:
            out.append(Check("fail", f"provider {p}", "unknown provider prefix"))
    unpriced = sorted({s.partition(":")[2].split("|")[-1] for s in specs
                       if s.partition(":")[0] in ("anthropic", "openai")} - set(cfg.pricing))
    if unpriced and cfg.max_cost_usd:
        out.append(Check("warn", "pricing", f"no [pricing] for {', '.join(unpriced)}: cost budgets "
                                            "count them as $0 (max_calls still applies)"))

    if cfg.engine == "opencode" or "opencode" in providers:
        ov = _version([*shlex.split(cfg.opencode.bin), "--version"])
        out.append(Check("ok" if ov else "fail", "opencode", ov or "not found: npm i -g opencode-ai"))
        if (repo / ".opencode/agents/sdlc-developer.md").exists():
            out.append(Check("ok", "opencode agents", "installed in .opencode/"))
        else:
            out.append(Check("ok", "opencode agents", "generated per run (or `harness opencode init`)"))
    if cfg.spec_mode == "openspec":
        osv = _version([*shlex.split(cfg.openspec_bin), "--version"])
        out.append(Check("ok" if osv else "fail", "openspec",
                         osv or "not found: npm i -g @fission-ai/openspec (Node >= 20.19)"))
        if not (repo / "openspec").is_dir():
            out.append(Check("ok" if cfg.openspec_init else "fail", "openspec/",
                             "will be initialised on first run" if cfg.openspec_init else "missing"))
    if cfg.workspace == "docker":
        dv = _version(["docker", "info", "--format", "{{.ServerVersion}}"])
        out.append(Check("ok" if dv else "fail", "docker", f"server {dv}" if dv else "daemon not reachable"))
    else:
        out.append(Check("warn", "workspace", "local: agent commands run directly on this machine "
                                               "(use kind = \"docker\" to isolate)"))

    if cfg.pr.enabled:
        from .pr import remote_url
        url = remote_url(repo, cfg.pr.remote)
        out.append(Check("ok" if url else "fail", f"remote {cfg.pr.remote}", url or
                         f"missing: git remote add {cfg.pr.remote} <url>"))
        ghv = _version([*shlex.split(cfg.pr.gh), "--version"])
        if not ghv:
            out.append(Check("fail", "gh", "GitHub CLI not found: brew install gh, then gh auth login"))
        else:
            auth = subprocess.run([*shlex.split(cfg.pr.gh), "auth", "status"], capture_output=True,
                                  text=True, stdin=subprocess.DEVNULL, timeout=60)
            out.append(Check("ok" if auth.returncode == 0 else "fail", "gh",
                             ghv.split("(")[0].strip() + ("; authenticated" if auth.returncode == 0
                                                          else "; not logged in: gh auth login")))
    from .skills import INSTRUCTIONS_LIMIT, project_instructions
    ins = project_instructions(repo, cfg.instructions)
    if ins.files:
        out.append(Check("warn" if ins.truncated else "ok", "project instructions",
                         f"{', '.join(ins.files)} given to every agent"
                         + (f" (over {INSTRUCTIONS_LIMIT} chars: truncated; move detail into skills)"
                            if ins.truncated else "")))
    else:
        out.append(Check("ok", "project instructions", "no AGENTS.md (optional: always-on rules for every agent)"))
    if cfg.skills:
        from .skills import load as load_skills
        found = load_skills(repo)
        if not found:
            out.append(Check("warn", "skills", "none yet: `harness skills init` drafts them from this repo"))
        else:
            todos = sum(s.todos for s in found)
            out.append(Check("warn" if todos else "ok", "skills",
                             f"{len(found)} ({', '.join(s.id for s in found)})"
                             + (f"; {todos} TODO(verify) left to check" if todos else "")))
    if cfg.test_command:
        if run_tests:
            p = subprocess.run(["bash", "-c", cfg.test_command], cwd=repo, capture_output=True,
                               text=True, timeout=cfg.test_timeout, stdin=subprocess.DEVNULL)
            out.append(Check("ok" if p.returncode == 0 else "fail", "test suite",
                             f"`{cfg.test_command}` exit {p.returncode}" +
                             ("" if p.returncode == 0 else " (runs need a green baseline)")))
        else:
            out.append(Check("ok", "test command", f"`{cfg.test_command}` (check with --run-tests)"))
    else:
        out.append(Check("warn", "test command", "not set: verification relies on per-task checks "
                                                  "and the planner's proposed command"))
    return out
