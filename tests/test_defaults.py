"""Default models: Copilot Haiku 5.5 everywhere, Sonnet 5.5 for architect, critic and lead."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from harness import Config, Harness
from harness.budget import Budget
from harness.config import DEFAULT_MODEL, STRONG_MODEL
from harness.llm import make_llm
from harness.onboarding import init_project
from harness.opencode import OpencodeLLM
from harness.standalone import ensure_project_model, standalone_files

from .test_harness import repo, sh  # noqa: F401

HAIKU, SONNET = "github-copilot/claude-haiku-5.5", "github-copilot/claude-sonnet-5.5"


def test_role_routing():
    c = Config()
    assert c.default_model == DEFAULT_MODEL == f"opencode:{HAIKU}"
    for role in ("architect", "critic", "tech_lead"):
        assert c.model_for(role) == STRONG_MODEL == f"opencode:{SONNET}"
    for role in ("developer", "builder", "planner", "product_manager", "qa", "evaluator", "integrator",
                 "security_reviewer", "reviewer", "release_manager", "critic_judge", "plan_reviewer"):
        assert c.model_for(role) == DEFAULT_MODEL, role
    assert isinstance(make_llm(DEFAULT_MODEL), OpencodeLLM)


def test_meter_for_opencode_model_does_not_deadlock(repo: Path):
    """Creating an opencode-backed client re-enters the LLM lock (it builds the opencode env)."""
    h = Harness(repo, Config(), log=lambda m: None)
    h.budget = Budget()
    done = threading.Event()
    threading.Thread(target=lambda: (h._meter("builder"), h._meter("critic"), done.set()), daemon=True).start()
    assert done.wait(10), "deadlock creating opencode-backed meters"
    assert h._llms["builder"].model == HAIKU and h._llms["critic"].model == SONNET


def test_init_writes_the_defaults(tmp_path: Path):
    init_project(tmp_path / "p")
    text = (tmp_path / "p" / "harness.toml").read_text()
    c = Config.load(tmp_path / "p")
    assert c.default_model == f"opencode:{HAIKU}" and c.model_for("critic") == f"opencode:{SONNET}"
    assert c.engine == "opencode"                       # models come through opencode
    assert "tech_lead = " in text and "architect = " in text
    init_project(tmp_path / "q", model="anthropic:claude-sonnet-5-5")   # explicit choice wins
    q = Config.load(tmp_path / "q")
    assert q.default_model == "anthropic:claude-sonnet-5-5" and q.engine == "bash"
    assert "# architect" in (tmp_path / "q" / "harness.toml").read_text()
    assert q.model_for("critic") == q.model_for("tech_lead") == "anthropic:claude-sonnet-5-5"   # no stray Copilot pins
    (tmp_path / "q" / "harness.toml").write_text('[models]\ndefault = "anthropic:claude-haiku-5-5"\n'
                                                 'critic = "anthropic:claude-sonnet-5-5"\n')
    r = Config.load(tmp_path / "q")
    assert r.model_for("critic") == "anthropic:claude-sonnet-5-5" and r.model_for("architect") == "anthropic:claude-haiku-5-5"
    o = Config.load(tmp_path / "empty-dir-does-not-exist", {"default_model": "openai:gpt-5.6"})
    assert o.model_for("tech_lead") == "openai:gpt-5.6"


def test_standalone_pins_only_the_stronger_agents(repo: Path):
    h = Harness(repo, Config(), log=lambda m: None)
    files = standalone_files(h.cfg, repo, h._opencode_models(), h._opencode_steps())
    pinned = {f.split("/")[-1][:-3]: line.split(": ", 1)[1]
              for f, c in files.items() if f.startswith("agents/")
              for line in c.splitlines() if line.startswith("model: ")}
    assert pinned == {"sdlc-lead": SONNET, "sdlc-architect": SONNET, "sdlc-critic": SONNET}


def test_project_default_written_to_opencode_json_without_clobbering(tmp_path: Path):
    assert "set to" in ensure_project_model(tmp_path, HAIKU)
    assert json.loads((tmp_path / "opencode.json").read_text())["model"] == HAIKU
    assert "already" in ensure_project_model(tmp_path, HAIKU)
    (tmp_path / "opencode.json").write_text(json.dumps({"model": "anthropic/x", "share": "disabled"}))
    assert "kept your default model anthropic/x" in ensure_project_model(tmp_path, HAIKU)
    (tmp_path / "opencode.json").write_text(json.dumps({"share": "disabled"}))
    ensure_project_model(tmp_path, HAIKU)
    assert json.loads((tmp_path / "opencode.json").read_text()) == {
        "share": "disabled", "$schema": "https://opencode.ai/config.json", "model": HAIKU}


def test_cli_standalone_reports_models(repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(repo), "opencode", "init", "--standalone"]) == 0
    out = capsys.readouterr().out
    assert f"default model set to {HAIKU}" in out
    assert f"sdlc-critic -> {SONNET}" in out and f"sdlc-lead -> {SONNET}" in out
