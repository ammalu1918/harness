"""Project skills: format, routing to roles, drafting from evidence, CLI, injection, opencode discovery."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness import skills as sk
from harness.budget import Budget, Meter

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, j, repo, sh  # noqa: F401


@pytest.fixture
def go_repo(tmp_path: Path) -> Path:
    r = tmp_path / "gw"
    (r / "internal/provision").mkdir(parents=True)
    (r / "cmd/gateway").mkdir(parents=True)
    (r / "go.mod").write_text("module example.com/smb-prov-gateway\n\ngo 1.23\n")
    (r / "cmd/gateway/main.go").write_text("package main\n\nfunc main() {\n\t// start server\n}\n" + "// x\n" * 80)
    (r / "internal/provision/share.go").write_text(
        "package provision\n\nimport \"fmt\"\n\n// CreateShare provisions an SMB share.\n"
        "func CreateShare(name string) error {\n\tif name == \"\" {\n\t\treturn fmt.Errorf(\"provision: empty name\")\n\t}\n"
        "\treturn nil\n}\n" + "// y\n" * 80)
    (r / "internal/provision/share_test.go").write_text(
        "package provision\n\nimport \"testing\"\n\nfunc TestCreateShare(t *testing.T) {\n"
        "\tcases := []struct{ name string; err bool }{{\"a\", false}, {\"\", true}}\n"
        "\tfor _, c := range cases {\n\t\tif (CreateShare(c.name) != nil) != c.err {\n\t\t\tt.Fatal(c)\n\t\t}\n\t}\n}\n" + "// z\n" * 60)
    (r / ".golangci.yml").write_text("linters:\n  enable: [errcheck, govet]\n")
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "feat(provision): create shares")
    return r


def test_render_parse_roundtrip_and_search_dirs(tmp_path: Path):
    spec = sk.CATALOG["testing"]
    path, written = sk.write(tmp_path, spec, 'Run "go test" here.', "# Testing\n\n- use t.Run", True)
    assert written and path == tmp_path / ".opencode/skills/testing/SKILL.md"
    text = path.read_text()
    assert text.startswith("---\nname: testing\ndescription: ") and "sdlc-harness-roles:" in text
    s = sk.parse(path)
    assert s.id == "testing" and s.description == 'Run "go test" here.' and "developer" in s.roles
    assert s.generated and s.body.endswith("- use t.Run")
    # A hand-written skill in a compatibility directory is found too; first location wins on clashes.
    other = tmp_path / ".agents/skills/house-style/SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("---\nname: house-style\ndescription: Our style.\nmetadata:\n  sdlc-harness-roles: '*'\n---\nBe terse.\n")
    assert {x.id for x in sk.load(tmp_path)} == {"testing", "house-style"}
    _, written = sk.write(tmp_path, spec, "d", "b", True)
    assert not written                                   # never overwrites without force


def test_roles_routing_uses_fallbacks(tmp_path: Path):
    for sid in ("testing", "release", "security-checklist"):
        spec = sk.CATALOG[sid]
        sk.write(tmp_path, spec, spec.description, f"# {sid}", False)
    loaded = sk.load(tmp_path)
    ids = lambda role, fb: {s.id for s in sk.for_role(loaded, role, fb)}  # noqa: E731
    assert ids("builder", []) == {"testing", "security-checklist"}
    assert ids("release_manager", ["reviewer"]) == {"release", "security-checklist"}
    assert ids("qa", ["evaluator"]) == {"testing"}
    block = sk.prompt_block(sk.for_role(loaded, "builder", []), per_skill=5)
    assert "## Skill: testing" in block and "[... truncated]" in block
    assert "`testing`" in sk.pointer_block(sk.for_role(loaded, "builder", []))


def test_evidence_and_drafting_are_grounded(go_repo: Path):
    ev = sk.collect_evidence(go_repo)
    assert "go.mod" in ev and ".golangci.yml" in ev and "CreateShare" in ev and "TestCreateShare" in ev
    assert "feat(provision): create shares" in ev
    body = "# Testing\n\n- Run `go test ./...`\n- Table-driven tests like `internal/provision/share_test.go`\n- TODO(verify): integration tests need a Samba server"
    llm = ScriptedLLM([j({"description": "How Go tests are written in smb-prov-gateway.", "body": body})])
    d = sk.draft(Meter(llm, Budget(), "planner"), sk.CATALOG["testing"], ev, "go test ./...")
    assert d.todo_count == 1
    user = llm.calls[0][-1]["content"]
    assert user.startswith("# Repository: gw")           # evidence first: shared prefix caches across skills
    assert "Write the `testing` skill" in user and "`go test ./...`" in user
    assert "TODO(verify)" in llm.calls[0][0]["content"]  # the drafter is told to flag what it can't confirm


def test_cli_template_list_and_doctor(go_repo: Path, capsys, monkeypatch):
    from harness.cli import main
    from harness.onboarding import doctor
    assert main(["--repo", str(go_repo), "skills", "init", "--template"]) == 0
    made = sorted(p.parent.name for p in (go_repo / ".opencode/skills").glob("*/SKILL.md"))
    assert made == sorted(sk.default_selection(False)) and "openspec-authoring" not in made
    assert main(["--repo", str(go_repo), "skills", "init", "--template", "--only", "testing"]) == 0
    assert "kept" in capsys.readouterr().out
    assert main(["--repo", str(go_repo), "skills", "list"]) == 0
    out = capsys.readouterr().out
    assert "project-conventions" in out and "TODO(verify)" in out and "roles:" in out
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    check = {c.what: c for c in doctor(go_repo)}["skills"]
    assert check.level == "warn" and "TODO(verify) left" in check.detail
    assert main(["--repo", str(go_repo), "skills", "init", "--only", "nope"]) == 2


def test_skills_reach_the_right_agents_in_a_run(repo: Path):
    for sid, body in (("testing", "SKILL-TESTING: use pytest -q"), ("architecture", "SKILL-ARCH: calc.py is the core"),
                      ("security-checklist", "SKILL-SEC: never eval input")):
        spec = sk.CATALOG[sid]
        sk.write(repo, spec, spec.description, body, False)
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "skills")
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = Harness(repo, Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0), llms=llms,
                 log=lambda m: None).start("fix add")
    assert st.status == "succeeded", st.error
    spec_prompt, plan_prompt = llms["planner"].calls[0][-1]["content"], llms["planner"].calls[1][-1]["content"]
    build_prompt = llms["builder"].calls[0][1]["content"]
    review_prompt = llms["reviewer"].calls[0][-1]["content"]
    assert "SKILL-ARCH" in spec_prompt and "SKILL-ARCH" in plan_prompt and "SKILL-TESTING" not in spec_prompt
    assert "SKILL-TESTING" in build_prompt and "SKILL-SEC" in build_prompt
    assert "SKILL-SEC" in review_prompt and "SKILL-ARCH" in review_prompt
    assert "SKILL-TESTING" not in llms["evaluator"].calls[0][-1]["content"]   # judges grade against the spec only


def test_skills_can_be_disabled(repo: Path):
    spec = sk.CATALOG["testing"]
    sk.write(repo, spec, spec.description, "SKILL-TESTING", False)
    cfg = Config(skills=False)
    h = Harness(repo, cfg, log=lambda m: None)
    assert h._skills("builder") == ""


def test_opencode_discovers_generated_skills(go_repo: Path, tmp_path: Path):
    from .test_opencode import BIN, FakeModel, agents_dir
    if not BIN:
        pytest.skip("opencode not installed")
    from harness.opencode import OpencodeAgent
    spec = sk.CATALOG["testing"]
    sk.write(go_repo, spec, "How Go tests are written in smb-prov-gateway.", "# Testing\n- go test ./...", True)
    fake = FakeModel(lambda u, o, b: {"text": "ok"})
    try:
        OpencodeAgent(Meter(ScriptedLLM([]), Budget(), "developer"), go_repo, "sdlc-developer", model="fake/m",
                      bin=BIN, env={**fake.env(), "OPENCODE_CONFIG_DIR": str(agents_dir(tmp_path))},
                      timeout=90).run("hi")
        system = json.dumps([m for b in fake.requests if b.get("tools") for m in b["messages"]
                             if m["role"] == "system"])
    finally:
        fake.close()
    assert "<name>testing</name>" in system and "How Go tests are written in smb-prov-gateway." in system
