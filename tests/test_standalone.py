"""Standalone opencode pipeline: no harness executable needed at run time."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from harness import Config
from harness.opencode import run_opencode
from harness.standalone import detect_settings, standalone_files

from .test_harness import sh

HARNESS_CALL = re.compile(r"\bharness (run|status|approve|resume|cost|init|pr|skills|doctor)\b|HARNESS_NOTE|\.harness-critic")


@pytest.fixture
def go_repo(tmp_path: Path) -> Path:
    r = tmp_path / "gw"
    (r / "internal/p").mkdir(parents=True)
    (r / "go.mod").write_text("module example.com/gw\n\ngo 1.23\n")
    (r / "internal/p/p.go").write_text("package p\n\nfunc F() int { return 1 }\n")
    (r / "Makefile").write_text("build:\n\tgo build ./...\nlint:\n\tgo vet ./...\ntest:\n\tgo test ./...\n"
                                "e2e:\n\t@echo e2e ok\n")
    (r / "harness.toml").write_text('[project]\ntest_command = "go test ./..."\n[gates]\n'
                                    'extra_high_risk = ["internal/auth/*"]\nprotected_branches = ["main", "release/*"]\n'
                                    '[team]\nenabled = true\nreviewers = ["correctness", "security"]\n'
                                    '[pr]\nlabels = ["sdlc"]\nreviewers = ["acme/backend"]\n')
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def install(repo: Path) -> dict[str, str]:
    files = standalone_files(Config.load(repo), repo)
    for rel, content in files.items():
        p = repo / rel[len("@root/"):] if rel.startswith("@root/") else repo / ".opencode" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return files


def test_settings_carry_over_from_repo_and_harness_toml(go_repo: Path):
    s = detect_settings(go_repo, Config.load(go_repo))
    assert (s.base, s.test, s.e2e, s.lint) == ("main", "go test ./...", "make e2e", "make lint")
    assert s.build == ["go build ./...", "go vet ./..."]
    assert s.protected == ["main", "release/*"] and "internal/auth/*" in s.high_risk
    assert s.reviewers == ["correctness", "security"] and s.labels == ["sdlc"]


def test_generated_files_never_call_the_harness(go_repo: Path):
    files = install(go_repo)
    assert set(files) >= {"sdlc.md", "agents/sdlc-lead.md", "commands/sdlc-build.md", "commands/sdlc-status.md"}
    assert "agents/sdlc-oracle.md" not in files                      # harness-only helper
    for rel, content in files.items():
        assert not HARNESS_CALL.search(content), rel
        if rel != "sdlc.md":
            assert not re.search(r'"harness', content), rel          # no permission rules for it either
    settings = files["sdlc.md"]
    assert "`make e2e`" in settings and "`go test ./...`" in settings and "`internal/auth/*`" in settings
    assert "Never run `gh pr merge`" in settings
    build = files["commands/sdlc-build.md"]
    assert "!`cat .opencode/sdlc.md`" in build and "Never merge" in build and "`sdlc-build` skill" in build
    assert "openspec archive" in files["skills/sdlc-build/SKILL.md"]


def _env(fake, path_without_harness: str) -> dict[str, str]:
    return {**fake.env(), "PATH": path_without_harness}


def _path_without_harness() -> str:
    keep = [d for d in os.environ.get("PATH", "").split(os.pathsep)
            if d and not (Path(d) / "harness").exists()]
    return os.pathsep.join(keep)


def test_opencode_runs_the_pipeline_without_harness(go_repo: Path):
    from .test_opencode import BIN, FakeModel
    if not BIN:
        pytest.skip("opencode not installed")
    install(go_repo)
    sh(go_repo, "git", "add", "-A")
    sh(go_repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "sdlc")
    path = _path_without_harness()
    assert shutil.which("harness", path=path) is None
    bin_dir = str(Path(BIN).parent)
    env_path = os.pathsep.join([bin_dir, path])

    # 1. opencode accepts every generated agent.
    for agent in ("sdlc-lead", "sdlc-developer", "sdlc-critic", "sdlc-reviewer-security", "sdlc-release"):
        out = subprocess.run([BIN, "debug", "agent", agent], cwd=go_repo, capture_output=True, text=True,
                             stdin=subprocess.DEVNULL, timeout=60,
                             env={**os.environ, "PATH": env_path, "OPENCODE_DISABLE_MODELS_FETCH": "1"}).stdout
        assert f'"name": "{agent}"' in out, out[:300]

    # 2. /sdlc-status: its shell injections run in the repo and reach the model.
    fake = FakeModel(lambda u, o, b: {"text": "status summarised"})
    try:
        cmd = [BIN, "run", "--format", "json", "--auto", "--command", "sdlc-status", "-m", "fake/m", "--", "now"]
        subprocess.run(cmd, cwd=go_repo, env={**_env(fake, env_path)}, capture_output=True, text=True,
                       stdin=subprocess.DEVNULL, timeout=120)
        prompt = json.dumps([b["messages"] for b in fake.requests if b.get("tools")])
    finally:
        fake.close()
    assert "## main" in prompt                          # `git status --short --branch` ran
    assert "openspec CLI not installed" in prompt or "No active changes" in prompt or "Changes" in prompt
    assert "Summarise where each change is" in prompt

    # 3. The lead may branch and commit, but can never merge or push to a protected branch.
    script = ["git checkout -b sdlc/demo", "git commit --allow-empty -m 'demo: 1.1 task'",
              "gh pr merge 1 --squash", "git merge sdlc/demo", "git push origin main"]

    def policy(user, outs, body):
        return {"bash": script[len(outs)]} if len(outs) < len(script) else {"text": "done"}
    fake = FakeModel(policy)
    try:
        out = run_opencode(BIN, "run the demo", go_repo, "sdlc-lead", "fake/m", _env(fake, env_path), 180)
    finally:
        fake.close()
    results = {t["input"]["command"]: str(t["output"]) for t in out.tools}
    denied = "prevents you from using this specific tool call"
    assert denied not in results["git checkout -b sdlc/demo"]
    assert denied not in results["git commit --allow-empty -m 'demo: 1.1 task'"]
    for blocked in ("gh pr merge 1 --squash", "git merge sdlc/demo", "git push origin main"):
        assert denied in results[blocked], (blocked, results[blocked][:200])
    assert sh(go_repo, "git", "log", "-1", "--format=%s", "sdlc/demo").strip() == "demo: 1.1 task"


def test_lean_profile_is_the_default_and_cuts_agent_sessions(go_repo: Path):
    files = standalone_files(Config.load(go_repo), go_repo)
    s = files["sdlc.md"]
    assert "## Cost profile: lean" in s and "at most 15 lines" in s
    assert "- Always: `sdlc-reviewer-correctness`\n" in s                     # one reviewer by default
    assert "high-risk path: `sdlc-reviewer-security`, `sdlc-reviewer-tests`" in s
    assert "Run `sdlc-critic`: for every change that touches non-test code" in s     # option B
    assert "only for acceptance scenarios that no passing automated test covers" in s
    assert "Attempts per task: 2" in s and "Rework cycles from review/critic findings: 1" in s
    steps = {f.split("/")[-1][:-3]: int(l.split(": ")[1]) for f, c in files.items() if f.startswith("agents/")
             for l in c.splitlines() if l.startswith("steps: ")}
    assert steps["sdlc-developer"] == 30 and steps["sdlc-critic"] == 18 and steps["sdlc-qa"] == 10
    assert "when the track or the Critic setting calls for it" in files["skills/sdlc-build/SKILL.md"]
    assert "high-risk reviewers" in files["skills/sdlc-review/SKILL.md"]
    assert "at most 15 lines" in files["agents/sdlc-developer.md"]           # concise handoffs everywhere
    assert "Mind the cost" in files["agents/sdlc-lead.md"]


def test_thorough_profile_keeps_full_scrutiny(go_repo: Path):
    s = standalone_files(Config.load(go_repo), go_repo, profile="thorough")["sdlc.md"]
    assert "## Cost profile: thorough" in s and "Run `sdlc-critic`: for every change" in s
    assert "`sdlc-reviewer-performance`" in s and "Run `sdlc-qa`: for every change" in s
    with pytest.raises(ValueError, match="unknown profile"):
        standalone_files(Config.load(go_repo), go_repo, profile="cheap")


def test_cli_profile_flag(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--profile", "standard"]) == 0
    assert "cost profile: standard" in capsys.readouterr().out
    assert "## Cost profile: standard" in (go_repo / ".opencode/sdlc.md").read_text()


# ---------------------------------------------------------------- skill-based pipeline
from harness import pipeline_skills as ps  # noqa: E402

SKILL_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


def _frontmatter(text: str) -> dict[str, str]:
    head = text.split("---\n", 2)[1]
    return {k.strip(): v.strip() for k, v in (l.split(":", 1) for l in head.splitlines() if ":" in l and not l.startswith(" "))}


def test_every_skill_is_valid_for_opencode(go_repo: Path):
    files = standalone_files(Config.load(go_repo), go_repo)
    skills = {f.split("/")[1]: c for f, c in files.items() if f.startswith("skills/") and f.endswith("/SKILL.md")}
    assert set(skills) == set(ps.SDLC_SKILLS) | set(ps.VENDORED)
    for name, text in skills.items():
        fm = _frontmatter(text)
        assert fm["name"] == name and SKILL_NAME.match(name), name
        assert 0 < len(fm["description"]) <= 1024, name
    for name in ps.VENDORED:                                   # vendored with their licence
        assert "MIT License" in files[f"skills/{name}/LICENSE"]
        assert not any(f.startswith(f"skills/{name}/agents/") for f in files)
    for agent, wanted in ps.AGENT_SKILLS.items():              # map only names real skills
        assert set(wanted) <= set(skills), agent


def test_agents_are_thin_and_see_only_their_skills(go_repo: Path):
    files = standalone_files(Config.load(go_repo), go_repo)
    dev = files["agents/sdlc-developer.md"]
    assert "`sdlc-implement-task` skill" in dev and '"sdlc-implement-task": deny' not in dev
    assert '"*": allow' in dev and '"sdlc-build": deny' in dev and '"security-and-hardening": deny' in dev
    lead = files["agents/sdlc-lead.md"]
    for s in ("sdlc-propose", "sdlc-build", "sdlc-review", "sdlc-critique", "sdlc-pr"):
        assert f"`{s}`" in lead and f'"{s}": deny' not in lead
    assert '"tdd": deny' in lead                                # the lead does not write code
    for f, c in files.items():                                  # commands just load a skill
        if f.startswith("commands/") and not f.endswith(("sdlc-status.md", "sdlc-approve.md")):
            assert "skill" in c and len(c) < 1200, f
    # the procedures keep every guarantee the inline commands had
    build = files["skills/sdlc-build/SKILL.md"]
    assert "Floor check" in build and "Never merge" in build and "attempts limit" in build
    pr = files["skills/sdlc-pr/SKILL.md"]
    assert "Never run `gh pr merge`" in pr and "--draft" in pr and "--body-file -" in pr
    impl = files["skills/sdlc-implement-task/SKILL.md"]
    assert "Seams are pre-agreed" in impl and "Never lower the bar" in impl


def test_without_vendored_skills(go_repo: Path):
    files = standalone_files(Config.load(go_repo), go_repo, vendored_skills=False)
    assert not any(f.startswith(f"skills/{n}/") for n in ps.VENDORED for f in files)
    assert "commands/sdlc-grill.md" not in files
    for f, c in files.items():
        if f.startswith("agents/"):
            assert not any(f'"{n}"' in c for n in ps.VENDORED), f


def test_cli_update_refreshes_everything_but_settings(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone"]) == 0
    settings = go_repo / ".opencode/sdlc.md"
    settings.write_text(settings.read_text() + "\n## Team note\nkeep me\n")
    dev = go_repo / ".opencode/agents/sdlc-developer.md"
    dev.write_text("stale")
    skill = go_repo / ".opencode/skills/sdlc-build/SKILL.md"
    skill.write_text("stale")
    capsys.readouterr()
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--update"]) == 0
    out = capsys.readouterr().out
    assert "keep me" in settings.read_text() and "kept: your settings" in out
    assert dev.read_text() != "stale" and skill.read_text() != "stale"
    assert "Skills: 21 in .opencode/skills" in out and "/sdlc-grill" in out


def test_duplicate_skill_warning(go_repo: Path, monkeypatch, tmp_path):
    from harness.standalone import duplicate_skills
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (go_repo / ".agents/skills/tdd").mkdir(parents=True)
    (go_repo / ".agents/skills/tdd/SKILL.md").write_text("---\nname: tdd\n---\n")
    files = standalone_files(Config.load(go_repo), go_repo)
    assert duplicate_skills(go_repo, files) == [str(go_repo / ".agents/skills/tdd")]


def _available_skills(body: dict) -> list[str]:
    text = json.dumps(body["messages"])
    block = text.split("<available_skills>", 1)[1].split("</available_skills>", 1)[0] if "<available_skills>" in text else ""
    return re.findall(r"<name>([^<]+)</name>", block)


def test_opencode_shows_each_agent_only_its_skills_and_loads_them(go_repo: Path):
    from .test_opencode import BIN, FakeModel
    if not BIN:
        pytest.skip("opencode not installed")
    install(go_repo)
    env_path = os.pathsep.join([str(Path(BIN).parent), _path_without_harness()])
    fake = FakeModel(lambda u, o, b: {"text": "ok"})
    try:
        for agent in ("sdlc-developer", "sdlc-qa", "sdlc-lead"):        # primary-capable agents
            fake.requests.clear()
            subprocess.run([BIN, "run", "--format", "json", "--auto", "--agent", agent, "-m", "fake/m", "--", "hi"],
                           cwd=go_repo, env=_env(fake, env_path), capture_output=True, text=True,
                           stdin=subprocess.DEVNULL, timeout=120)
            body = next(b for b in fake.requests if b.get("tools"))
            seen = set(_available_skills(body)) & set(ps.managed())
            assert seen == set(ps.skills_for(agent)), (agent, seen)
    finally:
        fake.close()

    # Subagents (the review panel) as the lead launches them: through the task tool.
    def panel(user, outs, body):
        system = json.dumps(body["messages"][:1])
        if "specialist on an SDLC review panel" in system:
            return {"text": "No findings"}
        if not outs:
            return {"tool": "task", "args": {"description": "security review", "subagent_type": "sdlc-reviewer-security",
                                             "prompt": "Review the diff: git diff main...HEAD"}}
        return {"text": "triaged"}
    fake = FakeModel(panel)
    try:
        run_opencode(BIN, "review", go_repo, "sdlc-lead", "fake/m", _env(fake, env_path), 180)
        sub = [b for b in fake.requests if b.get("tools") and "specialist on an SDLC review panel" in json.dumps(b["messages"][:1])]
    finally:
        fake.close()
    assert sub, "the reviewer subagent never ran"
    seen = set(_available_skills(sub[0])) & set(ps.managed())
    assert seen == set(ps.skills_for("sdlc-reviewer-security")), seen

    # The lead loads its build procedure through opencode's skill tool.
    def policy(user, outs, body):
        return {"tool": "skill", "args": {"name": "sdlc-build"}} if not outs else {"text": "loaded"}
    fake = FakeModel(policy)
    try:
        out = run_opencode(BIN, "build demo", go_repo, "sdlc-lead", "fake/m", _env(fake, env_path), 180)
    finally:
        fake.close()
    loaded = [t for t in out.tools if t.get("tool") == "skill"] or out.tools
    assert any("Floor check" in str(t.get("output")) for t in loaded), str(out.tools)[:500]



# ---------------------------------------------------------------- change tracks
def test_change_tracks_in_settings_follow_the_profile(go_repo: Path):
    lean = standalone_files(Config.load(go_repo), go_repo)["sdlc.md"]
    assert "## Change tracks" in lean
    for track in ("**major**", "**minor**", "**fix**", "**patch**"):
        assert track in lean
    assert "| Reviewers | correctness, security, tests, architecture | correctness (+ security, tests on high-risk paths) |" in lean
    assert "| Attempts per task / rework cycles | 3 / 2 | 2 / 1 | 2 / 1 | 1 / 0 |" in lean
    assert "A \"bug\" where the spec is wrong or silent is a spec change: **minor**." in lean
    assert "## Limits (minor and fix tracks" in lean
    thorough = standalone_files(Config.load(go_repo), go_repo, profile="thorough")["sdlc.md"]
    assert "| Reviewers | correctness, security, tests, performance, architecture |" in thorough
    assert "| Critic | every change | every change |" in thorough
    assert "| Critic | every change | every change touching non-test code | every change touching non-test code |" in lean


def test_track_skills_and_commands(go_repo: Path):
    files = standalone_files(Config.load(go_repo), go_repo)
    lead = files["agents/sdlc-lead.md"]
    assert "Change tracks" in lead and "`sdlc-fix`" in lead and "`sdlc-patch`" in lead
    assert '"sdlc-fix": deny' not in lead and '"sdlc-patch": deny' not in lead
    assert '"sdlc-fix": deny' in files["agents/sdlc-developer.md"]
    fix = files["skills/sdlc-fix/SKILL.md"]
    assert "regression test only" in fix and "sdlc/fix-<slug>" in fix and "Never merge" in fix
    assert "stop: it is a **minor** change" in fix
    patch = files["skills/sdlc-patch/SKILL.md"]
    assert "git checkout -b sdlc/patch-<slug> <tag>" in patch and "git cherry-pick -x" in patch
    assert "vulnerability details out" in patch and "Never merge" in patch
    prop = files["skills/sdlc-propose/SKILL.md"]
    assert "<!-- sdlc-track: <track> -->" in prop and "design.md is\n   required" in prop
    assert "sdlc-track" in files["skills/sdlc-build/SKILL.md"]
    assert "Bug-fix mode" in files["skills/sdlc-implement-task/SKILL.md"]
    assert "Track and version" in files["agents/sdlc-release.md"]
    for cmd in ("sdlc-fix", "sdlc-patch"):
        assert f"`{cmd}` skill" in files[f"commands/{cmd}.md"]
    assert "Change tracks" in files["commands/sdlc-run.md"]


def test_lead_can_hotfix_but_still_never_merge(go_repo: Path):
    from .test_opencode import BIN, FakeModel
    if not BIN:
        pytest.skip("opencode not installed")
    install(go_repo)
    git = lambda *a: sh(go_repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", *a)  # noqa: E731
    git("add", "-A"); git("commit", "-qm", "sdlc"); git("tag", "v1.0")
    git("checkout", "-qb", "work"); (go_repo / "fix.txt").write_text("x\n"); git("add", "fix.txt"); git("commit", "-qm", "hot")
    sha = sh(go_repo, "git", "rev-parse", "HEAD").strip()
    git("checkout", "-q", "main")
    env_path = os.pathsep.join([str(Path(BIN).parent), _path_without_harness()])
    script = ["git tag --list v1.0", "git checkout -b sdlc/patch-hot v1.0", "git switch main",
              "git checkout -b sdlc/patch-hot-main", f"git cherry-pick -x {sha}", "git merge sdlc/patch-hot", "gh pr merge 2", "git push origin main"]

    def policy(user, outs, body):
        return {"bash": script[len(outs)]} if len(outs) < len(script) else {"text": "done"}
    fake = FakeModel(policy)
    try:
        out = run_opencode(BIN, "hotfix", go_repo, "sdlc-lead", "fake/m", _env(fake, env_path), 180)
    finally:
        fake.close()
    res = {t["input"]["command"]: str(t["output"]) for t in out.tools}
    denied = "prevents you from using this specific tool call"
    for ok in ("git tag --list v1.0", "git checkout -b sdlc/patch-hot v1.0", f"git cherry-pick -x {sha}"):
        assert denied not in res[ok], (ok, res[ok][:200])
    for blocked in ("git merge sdlc/patch-hot", "gh pr merge 2", "git push origin main"):
        assert denied in res[blocked], (blocked, res[blocked][:200])



def test_update_adds_change_tracks_to_an_old_settings_file(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone"]) == 0
    sp = go_repo / ".opencode/sdlc.md"
    text = sp.read_text()
    start, end = text.index("## Change tracks"), text.index("## Pull requests")
    old = text[:start] + text[end:]                       # what a v0.14 file looked like
    sp.write_text(old.replace("`go test ./...`", "`go test -race ./...`"))   # plus a team edit
    capsys.readouterr()
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--update"]) == 0
    out, new = capsys.readouterr().out, sp.read_text()
    assert "added new section(s) Change tracks" in out
    assert "`go test -race ./...`" in new and new.count("## Change tracks") == 1
    assert new.index("## Change tracks") < new.index("## Pull requests")
    capsys.readouterr()
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--update"]) == 0
    assert "added new section" not in capsys.readouterr().out    # idempotent



# ---------------------------------------------------------------- enforced gates
def test_guard_files_and_settings_are_generated(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone"]) == 0
    out = capsys.readouterr().out
    assert "required status check" in out and "scripts/sdlc-grant.sh" in out
    for f in (".opencode/plugins/sdlc-guard.js", ".opencode/sdlc/gates.mjs", ".github/workflows/sdlc-gates.yml"):
        assert (go_repo / f).exists(), f
    grant = go_repo / "scripts/sdlc-grant.sh"
    assert grant.exists() and os.access(grant, os.X_OK)
    s = (go_repo / ".opencode/sdlc.md").read_text()
    cfg = json.loads(re.search(r"```json sdlc-guard\s*\n([\s\S]*?)\n```", s).group(1))
    assert cfg["critic"] == "code" and cfg["mode"] == "tracks"
    assert cfg["commands"]["test"] == "go test ./..." and cfg["commands"]["e2e"] == "make e2e"
    assert "internal/auth/*" in cfg["high_risk"] and "**/migrations/**" in cfg["sensitive"]
    assert cfg["tracks"]["major"]["qa"] is True and cfg["tracks"]["patch"]["rework"] == 0
    lead = (go_repo / ".opencode/agents/sdlc-lead.md").read_text()
    assert '  task:\n    "*": deny\n    "sdlc-*": allow\n    "explore": allow' in lead
    assert '"sdlc-gates": allow' in lead and '"gh api*": deny' in lead and "Dispatch hygiene" in lead
    assert "CRITIC-VERDICT" in (go_repo / ".opencode/skills/sdlc-attack/SKILL.md").read_text()
    assert "`Task N.M`" in (go_repo / ".opencode/skills/sdlc-build/SKILL.md").read_text()
    assert "sdlc-gates" in (go_repo / ".opencode/skills/sdlc-pr/SKILL.md").read_text()
    assert "todowrite" in (go_repo / ".opencode/skills/sdlc-fix/SKILL.md").read_text()


def test_update_adds_enforced_settings_to_an_old_file(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone"]) == 0
    sp = go_repo / ".opencode/sdlc.md"
    text = sp.read_text()
    old = text[:text.index("## Enforced settings")] + text[text.index("## Pull requests"):]
    sp.write_text(old)
    capsys.readouterr()
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--update"]) == 0
    assert "added new section(s) Enforced settings" in capsys.readouterr().out
    assert sp.read_text().count("```json sdlc-guard") == 1


# ---------------------------------------------------------------- team memory
def test_memory_is_generated_and_never_overwritten(go_repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone"]) == 0
    mem = go_repo / ".opencode/memory.md"
    assert "## Entries" in mem.read_text() and "at most 3 new per change" in mem.read_text()
    s = (go_repo / ".opencode/sdlc.md").read_text()
    cfg = json.loads(re.search(r"```json sdlc-guard\s*\n([\s\S]*?)\n```", s).group(1))
    assert "## Memory" in s and cfg["memory"] == {"file": ".opencode/memory.md", "max_entries": 100, "max_new_per_change": 3}
    lead = (go_repo / ".opencode/agents/sdlc-lead.md").read_text()
    assert "`sdlc-memory`" in lead and '"sdlc-memory": deny' not in lead
    assert '"sdlc-memory": deny' in (go_repo / ".opencode/agents/sdlc-developer.md").read_text()
    for skill in ("sdlc-build", "sdlc-fix", "sdlc-patch"):
        text = (go_repo / f".opencode/skills/{skill}/SKILL.md").read_text()
        assert "Read steps" in text and "Record steps" in text, skill
    assert "**Memory**" in (go_repo / ".opencode/agents/sdlc-release.md").read_text()
    mem.write_text(mem.read_text() + "- [2026-11-25] (x) when testing: keep me\n")
    for flags in (["--update"], ["--force"]):
        assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", *flags]) == 0
        assert "keep me" in mem.read_text(), flags
    # an older settings file gains the Memory section on --update
    sp = go_repo / ".opencode/sdlc.md"
    text = sp.read_text()
    sp.write_text(text[:text.index("## Memory")] + text[text.index("## Enforced settings"):])
    capsys.readouterr()
    assert main(["--repo", str(go_repo), "opencode", "init", "--standalone", "--update"]) == 0
    assert "Memory" in capsys.readouterr().out and sp.read_text().count("## Memory") == 1
