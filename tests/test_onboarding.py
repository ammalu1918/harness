"""`harness init` / `harness doctor`, and the full new-project journey."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.onboarding import detect_stack, doctor, init_project, render_workflow

from .test_harness import DONE, EVAL_OK, REVIEW_OK, TEST_CMD, bash, j, sh


@pytest.mark.parametrize("files,stack,test", [
    ({"pyproject.toml": "[project]\nname='x'\n"}, "python", "python -m pytest -q"),
    ({"package.json": json.dumps({"scripts": {"test": "vitest"}}), "pnpm-lock.yaml": ""}, "node", "pnpm test"),
    ({"package.json": "{}"}, "node", None),
    ({"go.mod": "module x"}, "go", "go test ./..."),
    ({"Cargo.toml": "[package]"}, "rust", "cargo test"),
    ({"Makefile": "test:\n\tpytest\n"}, "make", "make test"),
    ({}, "new", None),
])
def test_detect_stack(tmp_path: Path, files, stack, test):
    for name, content in files.items():
        (tmp_path / name).write_text(content)
    s = detect_stack(tmp_path)
    assert (s.name, s.test_command) == (stack, test)


@pytest.mark.parametrize("preset", ["solo", "team", "enterprise"])
def test_presets_produce_loadable_config(tmp_path: Path, preset: str):
    init_project(tmp_path / "p", preset=preset)
    cfg = Config.load(tmp_path / "p")
    assert cfg.team.enabled == (preset != "solo")
    assert cfg.workspace == ("docker" if preset == "enterprise" else "local")
    assert cfg.gates.auto_merge == ("never" if preset == "enterprise" else "docs")
    assert cfg.cost.soft_limit_usd and cfg.cost.session_cap_usd


def test_init_is_idempotent_and_respects_force(tmp_path: Path):
    repo = tmp_path / "p"
    init_project(repo, commit=True)
    (repo / "harness.toml").write_text("# mine\n")
    log = init_project(repo)
    assert any("kept" in l for l in log) and (repo / "harness.toml").read_text() == "# mine\n"
    assert (repo / ".gitignore").read_text().count(".harness/") == 1
    init_project(repo, force=True)
    assert "[models]" in (repo / "harness.toml").read_text()


def test_workflow_template_is_valid_and_injection_safe():
    wf = render_workflow("git+https://github.com/acme/sdlc-harness@v1", "npm ci")
    assert "pip install git+https://github.com/acme/sdlc-harness@v1" in wf and "run: npm ci" in wf
    # User input reaches the shell only through environment variables, never inline expansion.
    assert 'harness run "$INTENT"' in wf and "${{ inputs.intent }}\n" not in wf.split("INTENT:")[0]
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(wf)
    assert doc["permissions"] == {"contents": "write", "pull-requests": "write"}


def test_doctor_reports_problems_and_readiness(tmp_path: Path, monkeypatch):
    repo = tmp_path / "p"
    (repo).mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n")
    (repo / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    init_project(repo, commit=True, model="anthropic:claude-sonnet-5-5")   # exercises the API-key check
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    checks = {c.what: c for c in doctor(repo, run_tests=True)}
    assert checks["provider anthropic"].level == "fail"
    assert checks["test suite"].level == "ok"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    assert not [c for c in doctor(repo) if c.level == "fail"]
    (repo / "harness.toml").write_text("[broken\n")
    checks = {c.what: c for c in doctor(repo)}
    assert checks["repository"].level == "warn" and checks["harness.toml"].level == "fail"


def test_new_project_from_empty_folder_to_first_feature(tmp_path: Path):
    """harness init in an empty folder, then a first run that scaffolds the project itself."""
    repo = tmp_path / "greeter"
    init_project(repo, commit=True, model="anthropic:claude-sonnet-5-5")  # scripted models, built-in engine
    assert sh(repo, "git", "log", "--format=%s").strip() == "chore: set up sdlc-harness"

    spec = {"title": "Greeter scaffold", "summary": "Create a tiny greeter package with tests.",
            "requirements": ["greet(name) returns 'Hello, <name>!'"],
            "acceptance_criteria": ["greet('Ada') == 'Hello, Ada!'"]}
    plan = {"approach": "Single module plus pytest.", "test_command": TEST_CMD,
            "tasks": [{"id": "scaffold", "title": "Create greeter module and tests",
                       "description": "greeter.py with greet(); test_greeter.py", "verify": TEST_CMD}]}
    build = bash("printf 'def greet(name):\\n    return f\"Hello, {name}!\"\\n' > greeter.py && "
                 "printf 'from greeter import greet\\n\\ndef test_greet():\\n    assert greet(\"Ada\") == \"Hello, Ada!\"\\n'"
                 " > test_greeter.py && " + TEST_CMD)
    llms = {"planner": ScriptedLLM([j(spec), j(plan)]), "builder": ScriptedLLM([build, DONE]),
            "evaluator": ScriptedLLM([j(EVAL_OK | {"criteria": [{"criterion": spec["acceptance_criteria"][0],
                                                                  "met": True, "evidence": "test"}]})]),
            "reviewer": ScriptedLLM([j(REVIEW_OK)])}
    cfg = Config.load(repo)
    cfg.probe_max_steps, cfg.plan_revisions, cfg.gates.auto_merge = 0, 0, "low"
    assert cfg.critic.enabled          # init turns the critic on; it has its own tests
    cfg.critic.enabled = False
    st = Harness(repo, cfg, llms=llms, log=lambda m: None).start("Scaffold a greeter package")
    # init protects main: the run stops at a reviewable branch and a human merges it.
    assert st.status == "succeeded" and st.outcome == "ready_for_pr", st.error
    assert st.test_command == TEST_CMD          # proposed by the planner for a project with no tests yet
    files = sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch).split()
    assert "greeter.py" in files and "test_greeter.py" in files
    assert "greeter.py" not in sh(repo, "git", "ls-tree", "-r", "--name-only", "main").split()
    assert ".harness" not in sh(repo, "git", "ls-files")


def test_friendly_errors_in_empty_folder(tmp_path: Path, capsys):
    from harness.cli import main
    empty = tmp_path / "empty"
    empty.mkdir()
    assert main(["--repo", str(empty), "run", "Scaffold a CLI"]) == 2
    err = capsys.readouterr().err
    assert "Traceback" not in err and "is not a git repository" in err and "harness init --commit" in err
    init_project(empty)                                   # files written but not committed
    assert main(["--repo", str(empty), "run", "Scaffold a CLI"]) == 2
    assert "git add -A && git commit" in capsys.readouterr().err
    assert main(["--repo", str(empty), "status", "nope"]) == 2
    assert "harness status" in capsys.readouterr().err
