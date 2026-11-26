"""The sdlc-guard plugin and the sdlc-gates CI check: enforced gates, not instructions."""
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
from harness.standalone import standalone_files

from .test_harness import sh

NODE = shutil.which("node")
BLOCK_RE = re.compile(r"<!-- sdlc-gates:begin -->[\s\S]*?<!-- sdlc-gates:end -->")
GUARD = {"base": "main", "protected": ["main"],
         "commands": {"build": ["make build"], "lint": "make lint", "test": "make test", "e2e": "make e2e"},
         "high_risk": ["internal/auth/*"], "mode": "tracks", "critic": "code"}


def git(repo: Path, *a: str) -> str:
    return sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", *a)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "svc"
    r.mkdir()
    (r / "go.mod").write_text("module example.com/svc\n\ngo 1.23\n")
    (r / "app.go").write_text("package app\n\nfunc F() int { return 1 }\n")
    (r / "Makefile").write_text("build:\n\t@echo build ok\nlint:\n\t@echo lint ok\ntest:\n\t@echo test ok\n"
                                "e2e:\n\t@echo e2e ok\n")
    sh(r, "git", "init", "-q", "-b", "main")
    files = standalone_files(Config.load(r), r)
    for rel, content in files.items():
        p = r / rel[len("@root/"):] if rel.startswith("@root/") else r / ".opencode" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    (r / "scripts/sdlc-grant.sh").chmod(0o755)
    s = r / ".opencode/sdlc.md"
    s.write_text(re.sub(r"```json sdlc-guard\n[\s\S]*?\n```", "```json sdlc-guard\n" + json.dumps(GUARD, indent=2) + "\n```",
                        s.read_text()))
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def node(repo: Path, script: str) -> object:
    """Run JS against the generated gates module and return its JSON result."""
    code = f"import * as G from {json.dumps(str(repo / '.opencode/sdlc/gates.mjs'))};\nconst root = {json.dumps(str(repo))};\n" \
           f"console.log(JSON.stringify(await (async () => {{ {script} }})()))"
    out = subprocess.run([NODE, "--input-type=module", "-e", code], capture_output=True, text=True, cwd=repo, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


needs_node = pytest.mark.skipif(not NODE, reason="node not installed")


# ---------------------------------------------------------------- the shared rules (node)
@needs_node
def test_requirements_follow_track_risk_and_option_b(repo: Path):
    req = lambda track, files: node(repo, f"return G.requirements(root, G.loadConfig(root), {{track: {json.dumps(track)}, files: {json.dumps(files)}, branch: 'sdlc/x'}})")  # noqa: E731
    docs = req("patch", ["README.md"])
    assert docs["reviewers"] == ["correctness"] and not docs["critic"] and not docs["problems"]
    dep = req("patch", ["go.mod", "go.sum"])
    assert set(dep["reviewers"]) == {"correctness", "security"} and not dep["critic"]
    code_patch = req("patch", ["app.go"])
    assert code_patch["critic"] and code_patch["problems"]                  # behaviour change without a test
    fix = req("fix", ["app.go"])
    assert fix["critic"] and "regression test" in fix["problems"][0]       # option B: critic on code changes
    assert not req("fix", ["app.go", "app_test.go"])["problems"]
    minor = req("minor", ["app.go", "app_test.go"])
    assert minor["reviewers"] == ["correctness"] and minor["critic"] and not minor["qa"]
    risky = req("minor", ["internal/auth/token.go"])
    assert set(risky["reviewers"]) >= {"correctness", "security", "tests", "architecture"} and risky["critic"]
    sneaky = req("fix", ["db/migrations/0042_drop.sql", "db/x_test.go"])  # not in high_risk: caught as sensitive
    assert "security" in sneaky["reviewers"] and sneaky["critic"]
    major = req("major", ["docs/x.md"])
    assert major["critic"] and major["qa"]


@needs_node
def test_floor_and_body_lint(repo: Path):
    diff = ("+++ b/app.go\n+// nolint:errcheck\n+++ b/app_test.go\n-func TestF(t *testing.T) {\n"
            "+    t.Skip(\"flaky\")\n+++ b/x.go\n+x := 1\n")
    v = node(repo, f"return G.floorViolations(G.loadConfig(root), {json.dumps(diff)})")
    assert len(v) == 3 and any("t.Skip" in x for x in v) and any("removed" in x for x in v)
    head = git(repo, "rev-parse", "HEAD").strip()
    body = (f"## Summary\nTBD\n\nHEAD: abc1234\nBuilt on {head}\nSee deadbeefcafe1234 and <change-id>.\n"
            "```go\nvar m map<string>int // code is fine\n```\nuuid 123e4567-e89b-12d3-a456-426614174000, ts 172345678901234\n")
    p = node(repo, f"return G.lintBody(root, {json.dumps(body)}, {json.dumps(head)})")
    assert any("TBD" in x for x in p) and any("stale HEAD: abc1234" in x for x in p)
    assert any("unknown SHA deadbeefcafe1234" in x for x in p) and any("<change-id>" in x for x in p)
    assert not any("string" in x or "426614174000" in x or "172345678901234" in x for x in p)
    assert node(repo, f"return G.lintBody(root, 'Fixes F. Tested at {head}.', {json.dumps(head)})") == []


# ---------------------------------------------------------------- the plugin inside opencode
def _sys(body: dict) -> str:
    return json.dumps(body["messages"][:1])


def test_guard_enforces_the_fix_track_end_to_end(repo: Path):
    from .test_opencode import BIN, FakeModel
    if not BIN:
        pytest.skip("opencode not installed")
    git(repo, "checkout", "-qb", "sdlc/fix-f-returns-wrong-value")
    dev = lambda prompt, **kw: {"tool": "task", "args": {"description": "dev", "prompt": prompt, "subagent_type": "sdlc-developer", **kw}}  # noqa: E731
    script: list = [
        ("no plan", dev("regression test only: F must return 2")),
        ("plan", {"tool": "todowrite", "args": {"todos": [{"content": "reproduce", "status": "in_progress", "priority": "high"},
                                                          {"content": "fix", "status": "pending", "priority": "high"}]}}),
        ("dispatch ok", dev("regression test only: F must return 2")),
        ("resume blocked", dev("regression test only again", task_id="ses_previous")),
        ("general blocked", {"tool": "task", "args": {"description": "x", "prompt": "write code", "subagent_type": "general"}}),
        ("change with skip", {"bash": "printf 'package app\\n\\nfunc F() int { return 2 }\\n' > app.go && "
                                      "printf 'package app\\n\\nimport \"testing\"\\n\\nfunc TestF(t *testing.T) { t.Skip(\"later\") }\\n' > app_test.go"}),
        ("commit unverified", {"bash": "git add -A && git -c user.name=t -c user.email=t@t commit -m 'fix(f): return 2'"}),
        ("build", {"bash": "make build"}), ("lint", {"bash": "make lint"}), ("test piped", {"bash": "make test | tail -5"}),
        ("commit piped test", {"bash": "git add -A && git -c user.name=t -c user.email=t@t commit -m 'fix(f): return 2'"}),
        ("test", {"bash": "make test"}),
        ("commit floor", {"bash": "git add -A && git -c user.name=t -c user.email=t@t commit -m 'fix(f): return 2'"}),
        ("real test", {"bash": "printf 'package app\\n\\nimport \"testing\"\\n\\nfunc TestF(t *testing.T) { if F() != 2 { t.Fatal(F()) } }\\n' > app_test.go"}),
        ("build2", {"bash": "make build"}), ("lint2", {"bash": "make lint"}), ("test2", {"bash": "make test"}),
        ("commit ok", {"bash": "git add -A && git -c user.name=t -c user.email=t@t commit -m 'fix(f): return 2'"}),
        ("edit settings", {"tool": "write", "args": {"filePath": str(repo / ".opencode/sdlc.md"), "content": "x"}}),
        ("append settings", {"bash": "echo '{}' >> .opencode/sdlc.md"}),
        ("self-grant", {"bash": "scripts/sdlc-grant.sh attempt fix"}),
        ("read settings ok", {"bash": "cat .opencode/sdlc.md 2>&1 | head -3"}),
        ("gates early", {"bash": "sdlc-gates"}),
        ("e2e", {"bash": "make e2e"}),
        ("pr early", "PR"),
        ("review", {"tool": "task", "args": {"description": "r", "prompt": "review", "subagent_type": "sdlc-reviewer-correctness"}}),
        ("critic", {"tool": "task", "args": {"description": "c", "prompt": "attack", "subagent_type": "sdlc-critic"}}),
        ("gates ready", {"bash": "sdlc-gates"}),
        ("pr with TBD", "PR-TBD"),
        ("pr ok", "PR"),
        ("fix 1", dev("fix: make F return 2")), ("fix 2", dev("fix: make F return 2")), ("fix 3", dev("fix: make F return 2")),
    ]
    names = [n for n, _ in script]
    state: dict = {"block": None}

    def pr(body_extra: str) -> dict:
        block = state["block"] or "(no block yet)"
        return {"bash": "gh pr create --base main --head sdlc/fix-f-returns-wrong-value --title 'Fix F' "
                        f"--body-file - <<'EOF'\n## Summary\nF returned 1.{body_extra}\n\n{block}\nEOF"}

    def policy(user, outs, body):
        system = _sys(body)
        if "senior developer" in system:
            return {"text": "Wrote the regression test; it fails: F() = 1."}
        if "specialist on an SDLC review panel" in system:
            return {"text": "No findings"}
        if "You are the critic" in system:
            return {"text": "No defects found.\nCRITIC-VERDICT: pass (0 blocking)"}
        for o in outs:
            m = BLOCK_RE.search(o)
            if m:
                state["block"] = m.group(0)
        if len(outs) >= len(script):
            return {"text": "done"}
        act = script[len(outs)][1]
        if act == "PR":
            return pr("")
        if act == "PR-TBD":
            return pr("\nRollout: TBD")
        return act

    env_path = os.pathsep.join([str(Path(BIN).parent), os.environ.get("PATH", "")])
    fake = FakeModel(policy)
    try:
        out = run_opencode(BIN, "fix F", repo, "sdlc-lead", "fake/m", {**fake.env(), "PATH": env_path}, 300)
    finally:
        fake.close()
    calls = [t for t in out.tools if t.get("tool") in ("bash", "task", "todowrite", "write")]
    assert len(calls) == len(script), [str(c.get("input"))[:60] for c in calls]
    res = {n: str(c.get("output")) for n, c in zip(names, calls)}
    blocked = lambda n: "SDLC-GUARD" in res[n] or "prevents you from using this specific tool call" in res[n]  # noqa: E731

    assert blocked("no plan") and "no current plan" in res["no plan"]
    assert not blocked("dispatch ok")
    assert blocked("resume blocked") and "fresh subagent session" in res["resume blocked"]
    assert blocked("general blocked")
    assert blocked("commit unverified") and "make build" in res["commit unverified"]
    assert blocked("commit piped test") and "`make test`" in res["commit piped test"]   # a piped run is not evidence
    assert blocked("commit floor") and "t.Skip" in res["commit floor"]
    assert not blocked("commit ok")
    assert git(repo, "log", "-1", "--format=%s").strip() == "fix(f): return 2"
    for n in ("edit settings", "append settings", "self-grant"):
        assert blocked(n), (n, res[n][:200])
    assert not blocked("read settings ok")
    assert "Not ready for a PR yet" in res["gates early"] and "make e2e" in res["gates early"]
    assert "reviewer correctness" in res["gates early"] and "critic" in res["gates early"]
    assert blocked("pr early")
    assert "All gates pass" in res["gates ready"] and "CRITIC-VERDICT: pass (0 blocking)" in res["gates ready"]
    assert "Reviewers: correctness ✓" in res["gates ready"]
    assert blocked("pr with TBD") and "TBD" in res["pr with TBD"]
    assert not blocked("pr ok"), res["pr ok"][:300]                    # the guard lets it through (gh itself may fail)
    assert not blocked("fix 1") and not blocked("fix 2")
    assert blocked("fix 3") and "attempt limit reached for fix" in res["fix 3"]

    # A human grants one more attempt from the terminal; the guard honours it.
    subprocess.run(["scripts/sdlc-grant.sh", "attempt", "fix"], cwd=repo, check=True, capture_output=True)
    ledger = json.loads(next((repo / ".git/sdlc-guard").rglob("ledger.json")).read_text())
    assert ledger["attempts"] == {"regression": 1, "fix": 2} and ledger["critic"]["verdict"] == "pass"

    # CI: the same rules, from the PR body alone.
    if NODE:
        good = re.search(r"--body-file - <<'EOF'\n([\s\S]*?)\nEOF", str(calls[names.index("pr ok")]["input"]["command"])).group(1)
        head = git(repo, "rev-parse", "HEAD").strip()
        ci = lambda b: subprocess.run([NODE, ".opencode/sdlc/gates.mjs", "ci", "--base", "main", "--head", head],  # noqa: E731
                                      cwd=repo, capture_output=True, text=True, env={**os.environ, "PR_BODY": b,
                                                                                     "HEAD_REF": "sdlc/fix-f-returns-wrong-value"})
        ok = ci(good)
        assert ok.returncode == 0, ok.stdout
        assert "critic: required" in ok.stdout
        bad = ci(good.replace("CRITIC-VERDICT: pass (0 blocking)", "CRITIC-VERDICT: fail (1 blocking)"))
        assert bad.returncode == 1 and "critic verdict is required" in bad.stdout
        missing = ci("## Summary\nfixed")
        assert missing.returncode == 1 and "no sdlc gate block" in missing.stdout


# ---------------------------------------------------------------- team memory
ENTRY = "- [2026-11-25] (fix-{n}) when running `make e2e`: lesson number {n} about port 8443 retries"


@needs_node
def test_memory_rules(repo: Path):
    mem = repo / ".opencode/memory.md"
    base = mem.read_text()
    check = lambda: node(repo, "return G.memoryCheck(root, G.loadConfig(root), 'HEAD')")  # noqa: E731
    mem.write_text(base + "\n".join(ENTRY.format(n=i) for i in range(2)) + "\n")
    ok = check()
    assert ok["problems"] == [] and len(ok["added"]) == 2 and ok["total"] == 2
    mem.write_text(base + "\n".join(ENTRY.format(n=i) for i in range(4)) + "\n")
    assert any("adds 4 memory entries (limit 3" in p for p in check()["problems"])
    mem.write_text(base + "- remember to be careful\n")
    assert any("not in the required format" in p for p in check()["problems"])
    for secret, what in [("ghp_" + "a1B2" * 9, "GitHub token"), ("postgres://app:hunter22@db:5432/x", "URL with credentials"),
                         ("API_KEY=abcdef123456", "credential")]:
        mem.write_text(base + f"- [2026-11-25] (fix-x) when calling the db: use {secret} for the test env\n")
        assert any(what in p for p in check()["problems"]), secret
    # retiring entries is always fine, and the template's format line is not an entry
    mem.write_text(base + ENTRY.format(n=1) + "\n")
    git(repo, "commit", "-qam", "seed")
    mem.write_text(base)
    gone = check()
    assert gone["problems"] == [] and len(gone["removed"]) == 1 and gone["total"] == 0


def test_guard_enforces_memory_rules_in_opencode(repo: Path):
    from .test_opencode import BIN, FakeModel
    if not BIN:
        pytest.skip("opencode not installed")
    git(repo, "checkout", "-qb", "sdlc/fix-memory")
    mem = ".opencode/memory.md"
    entries = lambda *lines: "printf '%s\\n' " + " ".join(f"'{l}'" for l in lines) + f" >> {mem}"  # noqa: E731
    commit = {"bash": "git -c user.name=t -c user.email=t@t commit -am 'memory: fix-memory'"}
    reset = {"bash": f"git checkout -- {mem}"}
    good = [ENTRY.format(n=i).replace("`", "") for i in range(2)]
    script = [
        ("too many", {"bash": entries(*[ENTRY.format(n=i).replace("`", "") for i in range(4)])}), ("commit too many", commit), ("reset1", reset),
        ("secret", {"bash": entries(good[0], "- [2026-11-25] (fix-memory) when pushing: token is ghp_" + "a1B2" * 9)}),
        ("commit secret", commit), ("reset2", reset),
        ("good", {"bash": entries(*good)}), ("commit good", commit),
        ("gates", {"bash": "sdlc-gates"}),
    ]

    def policy(user, outs, body):
        return script[len(outs)][1] if len(outs) < len(script) else {"text": "done"}
    fake = FakeModel(policy)
    try:
        out = run_opencode(BIN, "record", repo, "sdlc-lead", "fake/m",
                           {**fake.env(), "PATH": os.pathsep.join([str(Path(BIN).parent), os.environ.get("PATH", "")])}, 180)
    finally:
        fake.close()
    res = {n: str(c.get("output")) for (n, _), c in zip(script, [t for t in out.tools if t.get("tool") == "bash"])}
    assert "SDLC-GUARD" in res["commit too many"] and "limit 3 per change" in res["commit too many"]
    assert "SDLC-GUARD" in res["commit secret"] and "GitHub token" in res["commit secret"]
    assert "SDLC-GUARD" not in res["commit good"]                    # memory-only commits need no test run
    assert git(repo, "log", "-1", "--format=%s").strip() == "memory: fix-memory"
    assert "Memory: +2 -0 (2/100)" in res["gates"]
