"""AGENTS.md: always-on project rules for every agent, without duplication, and the harness section."""
from __future__ import annotations

from pathlib import Path

from harness import Config, Harness, ScriptedLLM
from harness import skills as sk
from harness.budget import Budget, Meter
from harness.onboarding import doctor, init_project

from .test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, TEST_CMD, j, repo, sh  # noqa: F401

RULES = "# Agent rules\n\nAGENTS-RULE: run `make lint` before finishing; never touch generated/.\n"


def commit(repo: Path, msg: str = "c") -> None:
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", msg)


def test_every_agent_gets_agents_md_except_judges(repo: Path):
    (repo / "AGENTS.md").write_text(RULES)
    spec = sk.CATALOG["testing"]
    sk.write(repo, spec, spec.description, "SKILL-TESTING", False)
    commit(repo)
    llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "builder": ScriptedLLM([FIX, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK)]), "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    st = Harness(repo, Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0), llms=llms,
                 log=lambda m: None).start("fix add")
    assert st.status == "succeeded", st.error
    build = llms["builder"].calls[0][1]["content"]
    assert "AGENTS-RULE" in build and build.index("AGENTS-RULE") < build.index("SKILL-TESTING")  # rules first
    assert "AGENTS-RULE" in llms["planner"].calls[0][-1]["content"]      # spec
    assert "AGENTS-RULE" in llms["planner"].calls[1][-1]["content"]      # plan
    assert "AGENTS-RULE" in llms["reviewer"].calls[0][-1]["content"]
    assert "AGENTS-RULE" not in llms["evaluator"].calls[0][-1]["content"]  # judges grade against the spec


def test_opencode_sessions_get_no_second_copy(repo: Path):
    (repo / "AGENTS.md").write_text(RULES)
    spec = sk.CATALOG["testing"]
    sk.write(repo, spec, spec.description, "SKILL-TESTING", False)
    h = Harness(repo, Config(engine="opencode"), log=lambda m: None)
    session = h._skills("builder", session=True)
    assert "AGENTS-RULE" not in session and "SKILL-TESTING" not in session and "`testing`" in session
    assert "AGENTS-RULE" in h._skills("reviewer")           # structured calls are not opencode sessions


def test_claude_md_pointer_or_copy_is_not_duplicated(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text(RULES)
    (tmp_path / "CLAUDE.md").write_text("@AGENTS.md\n")
    assert sk.project_instructions(tmp_path).files == ["AGENTS.md"]
    (tmp_path / "CLAUDE.md").write_text(RULES)
    assert sk.project_instructions(tmp_path).files == ["AGENTS.md"]
    (tmp_path / "CLAUDE.md").unlink()
    (tmp_path / "CLAUDE.md").symlink_to(tmp_path / "AGENTS.md")
    assert sk.project_instructions(tmp_path).files == ["AGENTS.md"]
    (tmp_path / "CLAUDE.md").unlink()
    (tmp_path / "CLAUDE.md").write_text("# Claude-specific\nUse plan mode for big refactors.\n" * 20)
    ins = sk.project_instructions(tmp_path)
    assert ins.files == ["AGENTS.md", "CLAUDE.md"] and "<!-- CLAUDE.md -->" in ins.text
    big = sk.project_instructions(tmp_path, limit=100)
    assert big.truncated and big.text.endswith("[... truncated]")


def test_skill_drafter_complements_agents_md(tmp_path: Path):
    (tmp_path / "AGENTS.md").write_text(RULES)
    ins = sk.project_instructions(tmp_path)
    llm = ScriptedLLM([j({"description": "d", "body": "# Testing\n- go test ./..."})])
    sk.draft(Meter(llm, Budget(), "planner"), sk.CATALOG["testing"], "## AGENTS.md\n" + RULES, None, ins)
    prompt = llm.calls[0][-1]["content"]
    assert "given to EVERY agent already" in prompt and "Do not repeat" in prompt


def test_init_agents_md_section_is_marked_and_idempotent(tmp_path: Path):
    r = tmp_path / "svc"
    r.mkdir()
    (r / "AGENTS.md").write_text(RULES)
    lines = init_project(r, agents_md=True)
    assert any("added a short SDLC section" in l for l in lines)
    text = (r / "AGENTS.md").read_text()
    assert text.startswith(RULES) and text.count(sk.HARNESS_SECTION_BEGIN) == 1
    init_project(r, agents_md=True)
    assert (r / "AGENTS.md").read_text() == text                      # second run: no change
    (r / "AGENTS.md").write_text(text.replace("Useful commands", "Old commands"))
    assert "refreshed" in sk.add_harness_section(r)                    # stale section is replaced in place
    assert (r / "AGENTS.md").read_text() == text
    fresh = tmp_path / "new"
    assert "created with" in init_project(fresh, agents_md=True)[-1] or (fresh / "AGENTS.md").exists()
    # Without the flag, init leaves AGENTS.md alone and just reports it.
    other = tmp_path / "other"
    other.mkdir()
    (other / "AGENTS.md").write_text(RULES)
    assert any("every agent will receive it" in l for l in init_project(other))
    assert (other / "AGENTS.md").read_text() == RULES


def test_doctor_reports_instructions(repo: Path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    (repo / "AGENTS.md").write_text(RULES)
    commit(repo)
    check = {c.what: c for c in doctor(repo)}["project instructions"]
    assert check.level == "ok" and "AGENTS.md given to every agent" in check.detail
    (repo / "AGENTS.md").write_text(RULES + "x" * 20_000)
    commit(repo)
    assert {c.what: c for c in doctor(repo)}["project instructions"].level == "warn"
