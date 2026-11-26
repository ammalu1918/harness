"""Project skills: SKILL.md knowledge packs that make every agent work the way *this* repo works.

Layout (read natively by opencode, tested with 1.19):
    .opencode/skills/<id>/SKILL.md
        ---
        name: <id>                       # required by opencode; must match the folder
        description: <when to use it>    # required; what the model sees when choosing skills
        metadata:
          sdlc-harness-roles: developer critic tests_reviewer
        ---
        <markdown instructions>

`harness skills init` drafts the standard set from evidence in the repository (build files, CI,
linters, representative code and tests, docs, commit history). Anything the drafter could not
confirm is marked ``TODO(verify):`` for a human to check. The harness then gives each role the
skills listed for it: full text in prompts for the built-in engine and structured stages, and a
pointer for opencode sessions (opencode advertises and loads skills itself).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, Field

from . import gitops
from .budget import Meter
from .structured import call_structured

DEFAULT_DIR = ".opencode/skills"
SEARCH_DIRS = (".opencode/skills", ".agents/skills", ".claude/skills")
ROLES_KEY = "sdlc-harness-roles"
GENERATED_MARK = "<!-- drafted by `harness skills init`; review the TODO(verify) items, then delete this line -->"

REVIEWERS = ["reviewer", "correctness_reviewer", "security_reviewer", "tests_reviewer",
             "performance_reviewer", "architecture_reviewer"]


@dataclass
class SkillSpec:
    id: str
    description: str
    roles: list[str]
    covers: str          # what the drafter must cover
    outline: list[str]   # headings for templates


CATALOG: dict[str, SkillSpec] = {s.id: s for s in [
    SkillSpec(
        "project-conventions",
        "This repository's coding conventions: layout, naming, error handling, logging, "
        "dependencies, and things never to do. Use before writing or reviewing any code here.",
        ["developer", "builder", "integrator", "critic", "architect", *REVIEWERS],
        "language/tool versions; directory layout and where new code goes; naming; error handling "
        "and wrapping; logging and config conventions; dependency rules; formatting/lint commands; "
        "patterns to copy (with real file paths); anti-patterns seen or forbidden",
        ["Toolchain", "Layout", "Naming", "Errors and logging", "Dependencies", "Lint and format",
         "Patterns to copy", "Never do"]),
    SkillSpec(
        "testing",
        "How tests are written and run in this repository: frameworks, layout, fixtures, mocks, "
        "fast single-test commands. Use when adding, fixing, or judging tests.",
        ["developer", "builder", "qa", "evaluator", "critic", "tests_reviewer", "architect"],
        "test framework and helpers; where tests live and naming; table-driven or fixture "
        "patterns; mocking/fakes and test doubles in use; integration vs unit split; commands to run "
        "everything, one package, one test; flaky or slow areas; what a good test here looks like",
        ["Run tests", "Layout and naming", "Patterns", "Fakes and mocks", "Integration tests",
         "Pitfalls"]),
    SkillSpec(
        "architecture",
        "Map of this system: components, boundaries, data flow, external dependencies, and key "
        "decisions. Use when planning changes, placing new code, or reviewing design.",
        ["architect", "planner", "product_manager", "developer", "builder", "critic",
         "architecture_reviewer", "reviewer"],
        "what the system does; entry points; main packages/modules and their responsibilities; "
        "request/data flow; external services, protocols and storage; configuration and deployment "
        "shape; boundaries not to cross; decisions already made and why",
        ["Purpose", "Entry points", "Components", "Data flow", "External dependencies",
         "Boundaries", "Decisions"]),
    SkillSpec(
        "security-checklist",
        "Security rules for this repository: trust boundaries, authn/authz, secrets, input "
        "validation, sensitive data. Use when writing or reviewing code that touches them.",
        ["security_reviewer", "reviewer", "critic", "developer", "builder"],
        "trust boundaries and untrusted inputs; authentication/authorization mechanisms; how secrets "
        "and credentials are loaded (never hard-coded); input validation and injection risks for "
        "the protocols used; sensitive data handling and logging redaction; dependency policy",
        ["Trust boundaries", "Authn and authz", "Secrets", "Input validation", "Sensitive data",
         "Review checklist"]),
    SkillSpec(
        "domain-glossary",
        "Business and domain vocabulary for this project and the rules behind it. Use when writing "
        "specs, acceptance criteria, or judging whether behaviour is correct.",
        ["product_manager", "planner", "architect", "qa", "evaluator", "critic"],
        "domain terms with precise meanings as used in code and docs; important business rules and "
        "invariants; units, formats and identifiers; terms easily confused",
        ["Terms", "Rules and invariants", "Formats and identifiers", "Easily confused"]),
    SkillSpec(
        "release",
        "How changes are released here: versioning, changelog, build and deploy steps, rollback. "
        "Use when writing release notes or PR descriptions.",
        ["release_manager"],
        "versioning scheme; changelog format; build/package/deploy steps and environments from "
        "CI config; feature flags; rollback procedure; who/what to notify",
        ["Versioning", "Changelog", "Build and deploy", "Rollback"]),
    SkillSpec(
        "openspec-authoring",
        "House style for OpenSpec changes in this repository: proposal scope, requirement and "
        "scenario style, task granularity. Use when writing or revising an OpenSpec change.",
        ["product_manager", "architect", "planner"],
        "how proposals here state why/what; capability naming matching existing specs; requirement "
        "wording (SHALL/MUST) and scenario style with WHEN/THEN; task size and verification "
        "wording; one short example scenario grounded in this domain",
        ["Proposals", "Capabilities", "Requirements and scenarios", "Tasks", "Example"]),
]}


class SkillDraft(BaseModel):
    description: str = Field(description="When to use this skill, 1-2 sentences, specific to this repo.")
    body: str = Field(description="The SKILL.md body in Markdown (no frontmatter).")
    todo_count: int = Field(default=0, description="How many TODO(verify) markers the body contains.")


DRAFT_SYSTEM = """You write SKILL.md files: concise instruction packs that AI coding agents load before
working in a specific repository. Write for an expert engineer who is new to THIS codebase.

Rules:
- Use only what the evidence shows. Cite real paths, packages, commands and identifiers.
- When you infer something or the evidence is incomplete, still write it, but prefix the line with
  `TODO(verify):` so a human checks it. Never invent facts silently.
- No generic advice a strong engineer already knows. Every line should be specific to this repo.
- Imperative, scannable Markdown: short sections, bullets, code blocks for commands. About 40-150 lines.
- No YAML frontmatter in the body; start with a `# ` title."""


@dataclass
class Skill:
    id: str
    description: str
    roles: list[str]
    body: str
    path: Path
    generated: bool = False

    @property
    def todos(self) -> int:
        return self.body.count("TODO(verify)")


# ---------------------------------------------------------------- SKILL.md I/O
def render(skill_id: str, description: str, roles: list[str], body: str, generated: bool) -> str:
    desc = " ".join(description.split())
    return ("---\n"
            f"name: {skill_id}\n"
            f"description: {_yaml_str(desc)}\n"
            "metadata:\n"
            f"  {ROLES_KEY}: {_yaml_str(' '.join(roles))}\n"
            "---\n"
            + (GENERATED_MARK + "\n\n" if generated else "")
            + body.strip() + "\n")


def _yaml_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return v


def parse(path: Path) -> Skill | None:
    text = path.read_text(errors="replace")
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?(.*)$", text, re.S)
    if not m:
        return None
    front, body = m.group(1), m.group(2)
    fields: dict[str, str] = {}
    for line in front.splitlines():
        km = re.match(r"^\s*([A-Za-z0-9_./-]+)\s*:\s*(.*)$", line)
        if km:
            fields[km.group(1)] = _unquote(km.group(2))
    sid = fields.get("name") or path.parent.name
    roles = fields.get(ROLES_KEY, "").replace(",", " ").split()
    return Skill(sid, fields.get("description", ""), roles, body.strip(), path,
                 generated=GENERATED_MARK in body)


def load(repo: Path) -> list[Skill]:
    seen: dict[str, Skill] = {}
    for d in SEARCH_DIRS:
        base = repo / d
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*/SKILL.md")):
            s = parse(p)
            if s and s.id not in seen:
                seen[s.id] = s
    return list(seen.values())


# ---------------------------------------------------------------- evidence
_BUILD_FILES = ["go.mod", "package.json", "pyproject.toml", "setup.cfg", "requirements.txt",
                "Cargo.toml", "pom.xml", "build.gradle", "build.gradle.kts", "Makefile",
                "Dockerfile", "docker-compose.yml", "docker-compose.yaml", ".golangci.yml",
                ".golangci.yaml", ".eslintrc.json", "eslint.config.js", "ruff.toml", ".pre-commit-config.yaml",
                "tsconfig.json", "CHANGELOG.md", "CONTRIBUTING.md", "ARCHITECTURE.md", "SECURITY.md",
                "AGENTS.md", "CLAUDE.md", "README.md", "harness.toml"]
_SRC_EXT = {".go", ".py", ".ts", ".tsx", ".js", ".rs", ".java", ".kt", ".rb", ".cs", ".swift", ".c", ".cc", ".cpp", ".h"}


def _is_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return bool(re.search(r"(_test\.|\.test\.|\.spec\.|^test_|Test\.java$|Tests?\.)", name)) or "/tests/" in f"/{path}"


def collect_evidence(repo: Path, max_chars: int = 70_000) -> str:
    files = gitops.git(repo, "ls-files", check=False).splitlines()
    parts = [f"# Repository: {repo.name}\n\n## Tracked files ({len(files)})\n```\n"
             + "\n".join(files[:300]) + ("\n..." if len(files) > 300 else "") + "\n```"]

    def add_file(rel: str, limit: int) -> None:
        p = repo / rel
        try:
            text = p.read_text(errors="replace")
        except (OSError, UnicodeDecodeError):
            return
        parts.append(f"## {rel}\n```\n{text[:limit]}{'... [truncated]' if len(text) > limit else ''}\n```")

    for rel in _BUILD_FILES:
        if rel in files or (repo / rel).exists():
            add_file(rel, 5000 if rel.endswith(".md") else 3000)
    for rel in [f for f in files if f.startswith(".github/workflows/") or f == ".gitlab-ci.yml"][:3]:
        add_file(rel, 2500)
    for rel in [f for f in files if f.startswith("docs/") and f.endswith(".md")][:4]:
        add_file(rel, 2000)
    for rel in [f for f in files if f.startswith("openspec/specs/") and f.endswith("spec.md")][:3]:
        add_file(rel, 2000)

    def sized(paths: list[str]) -> list[str]:
        out = []
        for f in paths:
            try:
                size = (repo / f).stat().st_size
            except OSError:
                continue
            if 400 < size < 40_000:
                out.append((abs(size - 6000), f))
        return [f for _, f in sorted(out)]
    src = [f for f in files if Path(f).suffix in _SRC_EXT and "vendor/" not in f and "node_modules/" not in f]
    tests = [f for f in src if _is_test(f)]
    code = [f for f in src if not _is_test(f)]
    # Spread samples across directories so one package doesn't dominate.
    picked, dirs = [], set()
    for f in sized(code):
        d = f.rsplit("/", 1)[0] if "/" in f else "."
        if d not in dirs:
            picked.append(f)
            dirs.add(d)
        if len(picked) == 5:
            break
    for f in picked:
        add_file(f, 3500)
    for f in sized(tests)[:3]:
        add_file(f, 3000)
    log = gitops.git(repo, "log", "-25", "--format=%s", check=False).strip()
    if log:
        parts.append(f"## Recent commit subjects\n```\n{log}\n```")
    text = "\n\n".join(parts)
    return text[:max_chars]


# ---------------------------------------------------------------- drafting
def template_body(spec: SkillSpec) -> str:
    lines = [f"# {spec.id.replace('-', ' ').title()}", "",
             f"<!-- Cover: {spec.covers}. Keep it specific to this repository. -->", ""]
    for h in spec.outline:
        lines += [f"## {h}", "", "- TODO(verify): ...", ""]
    return "\n".join(lines)


def draft(meter: Meter, spec: SkillSpec, evidence: str, test_command: str | None,
          instructions: Instructions | None = None) -> SkillDraft:
    user = (f"{evidence}\n\n"   # evidence first: identical across skills, so it caches
            + (f"# Existing project instructions\n{', '.join(instructions.files)} (shown above) is given to "
               "EVERY agent already. Do not repeat its content; add the deeper, role-specific detail it "
               "lacks, and refer to it where useful. If the skill would contradict it, follow "
               f"{instructions.files[0]} and add a `TODO(verify):` noting the conflict.\n\n"
               if instructions and instructions.files else "")
            + f"# Write the `{spec.id}` skill\n"
            f"Purpose: {spec.description}\n"
            f"It must cover: {spec.covers}.\n"
            f"Suggested sections: {', '.join(spec.outline)}.\n"
            + (f"The project's configured test command is `{test_command}`.\n" if test_command else ""))
    d = call_structured(meter, DRAFT_SYSTEM, user, SkillDraft)
    d.todo_count = d.body.count("TODO(verify)")
    return d


def write(repo: Path, spec: SkillSpec, description: str, body: str, generated: bool,
          directory: str = DEFAULT_DIR, force: bool = False) -> tuple[Path, bool]:
    path = repo / directory / spec.id / "SKILL.md"
    if path.exists() and not force:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(spec.id, description, spec.roles, body, generated))
    return path, True


def default_selection(openspec: bool) -> list[str]:
    return [s for s in CATALOG if s != "openspec-authoring" or openspec]


# ---------------------------------------------------------------- project instructions (AGENTS.md)
INSTRUCTION_FILES = ["AGENTS.md", "CLAUDE.md"]
INSTRUCTIONS_LIMIT = 12_000


@dataclass
class Instructions:
    files: list[str]
    text: str
    truncated: bool


def project_instructions(repo: Path, candidates: list[str] | None = None,
                         limit: int = INSTRUCTIONS_LIMIT) -> Instructions:
    """Always-on project rules (AGENTS.md, CLAUDE.md...), de-duplicated.

    A file that is a symlink to, an exact copy of, or a short pointer to (``@AGENTS.md``,
    "see AGENTS.md") a file already read is skipped.
    """
    files, chunks, seen = [], [], set()
    for name in candidates or INSTRUCTION_FILES:
        p = repo / name
        if not p.is_file():
            continue
        real = p.resolve()
        text = p.read_text(errors="replace").strip()
        if not text or real in seen or text in chunks:
            continue
        if files and len(text) < 400 and any(f in text for f in files):
            continue  # a pointer such as "@AGENTS.md"
        seen.add(real)
        files.append(name)
        chunks.append(text)
    joined = "\n\n".join(f"<!-- {f} -->\n{c}" if len(files) > 1 else c for f, c in zip(files, chunks))
    truncated = len(joined) > limit
    return Instructions(files, joined[:limit] + ("\n[... truncated]" if truncated else ""), truncated)


def instructions_block(ins: Instructions) -> str:
    if not ins.files:
        return ""
    return (f"\n# Project instructions (from {', '.join(ins.files)}; they apply to all work in this repo)\n"
            f"{ins.text}\n")


HARNESS_SECTION_BEGIN = "<!-- sdlc-harness:begin -->"
HARNESS_SECTION_END = "<!-- sdlc-harness:end -->"
HARNESS_SECTION = f"""{HARNESS_SECTION_BEGIN}
## SDLC harness

This repository uses sdlc-harness for agent-driven changes (spec, plan, build, review, critic, PR).

- Configuration is in `harness.toml`; run artifacts are in `.harness/` (git-ignored: never edit or commit them).
- Role-specific knowledge lives in `.opencode/skills/*/SKILL.md`. Keep skills consistent with this file:
  rules every agent needs belong here, deeper role-specific detail belongs in a skill.
- Harness changes arrive on `harness/<run-id>` branches, usually with a pull request. Review them like any other PR.
- Useful commands: `harness doctor`, `harness status`, `harness cost`, `harness skills list`.
{HARNESS_SECTION_END}"""


STANDALONE_SECTION = f"""{HARNESS_SECTION_BEGIN}
## SDLC pipeline (opencode)

Changes can be built by an agent team inside opencode: switch to the `sdlc-lead` agent and use
`/sdlc-grill <idea>`, `/sdlc-propose major|minor: <request>`, `/sdlc-build <change-id>`,
`/sdlc-fix <bug>`, `/sdlc-patch <change>`, `/sdlc-run <request>`, `/sdlc-status`, `/sdlc-review`,
`/sdlc-critique`, `/sdlc-approve <pr>`. Every change follows one track (major, minor, fix, patch):
see "Change tracks" in `.opencode/sdlc.md`.

- Pipeline settings (build/test/e2e commands, limits, reviewers, high-risk paths): `.opencode/sdlc.md`.
- How each stage works: the `sdlc-*` skills in `.opencode/skills/` (edit them to change the process;
  `.opencode/skills/README.md` lists which agent uses which skill). Rules every agent needs belong
  in this file.
- Work happens on `sdlc/<change-id>` branches and arrives as a pull request. Agents never merge;
  a human merges the PR on GitHub.
- Needs: opencode, git, gh, the project toolchain, and the openspec CLI for proposals.
{HARNESS_SECTION_END}"""


def add_harness_section(repo: Path, filename: str = "AGENTS.md", standalone: bool = False) -> str:
    """Append (or refresh) the marked harness section. Returns what happened."""
    section = STANDALONE_SECTION if standalone else HARNESS_SECTION
    p = repo / filename
    text = p.read_text() if p.exists() else ""
    if HARNESS_SECTION_BEGIN in text and HARNESS_SECTION_END in text:
        start = text.index(HARNESS_SECTION_BEGIN)
        end = text.index(HARNESS_SECTION_END) + len(HARNESS_SECTION_END)
        if text[start:end] == section:
            return f"{filename}: SDLC section already present"
        p.write_text(text[:start] + section + text[end:])
        return f"{filename}: refreshed the SDLC section"
    sep = "" if not text else ("\n" if text.endswith("\n") else "\n\n")
    p.write_text(text + sep + ("\n" if text else "") + section + "\n")
    return f"{filename}: {'added' if text else 'created with'} a short SDLC section"


# ---------------------------------------------------------------- use at run time
def for_role(skills: list[Skill], role: str, fallbacks: list[str],
             per_skill: int = 8000, total: int = 24_000) -> list[Skill]:
    wanted = {role, *fallbacks}
    return [s for s in skills if wanted & set(s.roles) or "*" in s.roles]


def prompt_block(skills: list[Skill], per_skill: int = 8000, total: int = 24_000) -> str:
    if not skills:
        return ""
    out, used = ["\n# Project skills (this repository's conventions; follow them)\n"], 0
    for s in skills:
        body = s.body.replace(GENERATED_MARK, "").strip()
        if len(body) > per_skill:
            body = body[:per_skill] + "\n[... truncated]"
        if used + len(body) > total:
            out.append(f"## {s.id}\n(omitted for length: {s.path})\n")
            continue
        used += len(body)
        out.append(f"## Skill: {s.id}\n{body}\n")
    return "\n".join(out)


def pointer_block(skills: list[Skill]) -> str:
    if not skills:
        return ""
    return ("\n# Project skills\nBefore starting, load these skills with the skill tool and follow them: "
            + ", ".join(f"`{s.id}`" for s in skills) + ".\n")
