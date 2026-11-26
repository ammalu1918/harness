"""opencode engine tests: the real opencode CLI driven against a local fake model server.

Skipped unless opencode is installed (HARNESS_OPENCODE_BIN, `opencode` on PATH, or the
sandbox copy). The fake server speaks the streaming OpenAI chat-completions protocol, so
opencode really executes the tool calls it returns.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import pytest

from harness import Config, Harness, ScriptedLLM
from harness.budget import Budget, Meter
from harness.opencode import OpencodeAgent, install, render
from harness.stages import PlanReview
from harness.structured import call_structured
from harness.team import TeamConfig

from .test_harness import EVAL_OK, PLAN, REVIEW_OK, SPEC, TEST_CMD, j, sh

BIN = os.environ.get("HARNESS_OPENCODE_BIN") or shutil.which("opencode") or (
    "/tmp/oc/node_modules/.bin/opencode" if Path("/tmp/oc/node_modules/.bin/opencode").exists() else None)
pytestmark = pytest.mark.skipif(not BIN, reason="opencode not installed")

Action = dict  # {"bash": cmd} | {"text": str}


def _text(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, str):
        return c
    return " ".join(p.get("text", "") for p in c or [] if isinstance(p, dict))


class FakeModel:
    """Streaming OpenAI-compatible server. ``policy(user_text, tool_outputs, body) -> Action``."""

    def __init__(self, policy: Callable[[str, list[str], dict], Action]):
        self.policy, self.requests = policy, []
        self.lock = threading.Lock()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                with fake.lock:
                    fake.requests.append(body)
                msgs = body.get("messages", [])
                last_user = max((i for i, m in enumerate(msgs) if m["role"] == "user"), default=-1)
                user = _text(msgs[last_user]) if last_user >= 0 else ""
                outputs = [_text(m) for m in msgs[last_user + 1:] if m["role"] == "tool"]
                if not body.get("tools") and "### USER" not in user:
                    act = {"text": "Harness session"}  # title generation
                else:
                    act = fake.policy(user, outputs, body)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                base = {"id": "c", "object": "chat.completion.chunk", "created": 0, "model": "m"}

                def send(o):
                    self.wfile.write(f"data: {json.dumps(o)}\n\n".encode())
                    self.wfile.flush()
                if "bash" in act or "tool" in act:
                    name, args = (("bash", {"command": act["bash"], "description": "run"}) if "bash" in act
                                  else (act["tool"], act.get("args", {})))
                    call = {"index": 0, "id": f"call_{len(outputs)}", "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)}}
                    send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]},
                                               "finish_reason": None}]})
                    send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
                else:
                    send({**base, "choices": [{"index": 0, "delta": {"role": "assistant", "content": act["text"]},
                                               "finish_reason": None}]})
                    send({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                send({**base, "choices": [], "usage": {"prompt_tokens": 1000, "completion_tokens": 100}})
                self.wfile.write(b"data: [DONE]\n\n")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_port

    def env(self) -> dict[str, str]:
        cfg = {"$schema": "https://opencode.ai/config.json", "model": "fake/m", "small_model": "fake/m",
               "autoupdate": False, "share": "disabled",
               "provider": {"fake": {"npm": "@ai-sdk/openai-compatible", "name": "Fake",
                                     "options": {"baseURL": f"http://127.0.0.1:{self.port}/v1", "apiKey": "x"},
                                     "models": {"m": {"name": "M", "cost": {"input": 3, "output": 15}}}}}}
        return {"OPENCODE_CONFIG_CONTENT": json.dumps(cfg), "OPENCODE_DISABLE_MODELS_FETCH": "1",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "1", "OPENCODE_DISABLE_CLAUDE_CODE": "1",
                "OPENCODE_DISABLE_LSP_DOWNLOAD": "1", "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost"}

    def close(self):
        self.server.shutdown()


def once(cmd: str, done: str = "Done.") -> Callable[[str, list[str], dict], Action]:
    return lambda user, outs, body: {"bash": cmd} if not outs else {"text": done}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    (r / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (r / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    sh(r, "git", "init", "-q", "-b", "main")
    sh(r, "git", "add", "-A")
    sh(r, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    return r


def agents_dir(tmp_path: Path) -> Path:
    d = tmp_path / "occfg"
    install(d, render({}, {"build": 10, "author": 10, "qa": 5}), force=True)
    return d


# ---------------------------------------------------------------- engine unit tests
def test_agent_session_tools_notes_budget_transcript(tmp_path: Path, repo: Path):
    fake = FakeModel(once("echo 'HARNESS_NOTE: calc uses ints' && sed -i 's/a - b/a + b/' calc.py"))
    try:
        budget = Budget()
        agent = OpencodeAgent(Meter(ScriptedLLM([]), budget, "developer"), repo, "sdlc-developer",
                              model="fake/m", bin=BIN,
                              env={**fake.env(), "OPENCODE_CONFIG_DIR": str(agents_dir(tmp_path))},
                              timeout=120)
        res = agent.run("# YOUR TASK: fix add", tmp_path / "t.jsonl")
    finally:
        fake.close()
    assert res.status == "done", (tmp_path / "t.jsonl").read_text()[-2000:]
    assert "a + b" in (repo / "calc.py").read_text()
    assert res.shared_notes == ["calc uses ints"]
    assert res.steps == 2 and res.final_message == "Done."
    assert budget.usage.calls == 2 and budget.usage.cost_usd == pytest.approx(2 * (1000 * 3 + 100 * 15) / 1e6)
    kinds = [json.loads(l).get("type") or json.loads(l).get("kind") for l in (tmp_path / "t.jsonl").read_text().splitlines()]
    assert kinds[0] == "task" and "tool_use" in kinds and kinds.count("step_finish") == 2
    # The role agent's system prompt was used.
    main = [b for b in fake.requests if b.get("tools")][0]
    assert "senior developer on an SDLC team" in json.dumps(main["messages"][:2])


def test_role_permissions_block_git_writes(tmp_path: Path, repo: Path):
    fake = FakeModel(once("git commit --allow-empty -m sneaky"))
    try:
        agent = OpencodeAgent(Meter(ScriptedLLM([]), Budget(), "developer"), repo, "sdlc-developer",
                              model="fake/m", bin=BIN,
                              env={**fake.env(), "OPENCODE_CONFIG_DIR": str(agents_dir(tmp_path))})
        res = agent.run("commit please")
    finally:
        fake.close()
    assert len(sh(repo, "git", "log", "--oneline").splitlines()) == 1
    assert "prevents you from using this specific tool call" in json.dumps(res.messages)


def test_opencode_llm_provider_structured_and_toolless(tmp_path: Path):
    def policy(user, outs, body):
        return {"text": "```json\n" + json.dumps({"approved": True, "issues": []}) + "\n```"}
    fake = FakeModel(policy)
    try:
        from harness.llm import make_llm
        llm = make_llm("opencode:fake/m")
        llm.bin, llm.env = BIN, {**fake.env(), "OPENCODE_CONFIG_DIR": str(agents_dir(tmp_path))}
        review = call_structured(Meter(llm, Budget(), "plan_reviewer"), "You review plans.",
                                 "Plan: do X", PlanReview)
    finally:
        fake.close()
    assert review.approved is True
    oracle = [b for b in fake.requests if "### USER" in json.dumps(b["messages"])][0]
    assert "text-only assistant" in json.dumps(oracle["messages"][:2])
    assert not [t for t in oracle.get("tools") or [] if t["function"]["name"] in ("bash", "edit", "write")]


# ---------------------------------------------------------------- harness end-to-end
def test_harness_native_run_on_opencode_engine(repo: Path):
    fake = FakeModel(once("sed -i 's/a - b/a + b/' calc.py && " + TEST_CMD))
    try:
        cfg = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0, engine="opencode")
        cfg.opencode.bin, cfg.opencode.model, cfg.opencode.env, cfg.opencode.timeout = BIN, "fake/m", fake.env(), 120
        llms = {"planner": ScriptedLLM([j(SPEC), j(PLAN)]), "evaluator": ScriptedLLM([j(EVAL_OK)]),
                "reviewer": ScriptedLLM([j(REVIEW_OK)])}
        h = Harness(repo, cfg, llms=llms, log=lambda m: None)
        st = h.start("fix add")
    finally:
        fake.close()
    assert st.status == "succeeded", st.error
    assert "a + b" in sh(repo, "git", "show", f"{st.branch}:calc.py")
    assert st.usage["by_role"]["builder"]["cost_usd"] > 0
    first = (h.run_dir / "build" / "t1-fix-add-a1.jsonl").read_text().splitlines()[0]
    assert json.loads(first)["engine"] == "opencode"
    # Role agents were generated into the run-local opencode config dir, not the repo.
    assert (repo / ".harness/opencode" / st.id / "agents/sdlc-developer.md").exists()
    assert not (repo / ".opencode").exists()


def test_team_mode_parallel_developers_on_opencode(repo: Path):
    def policy(user, outs, body):
        m = re.search(r"# YOUR TASK: (\w+)", user)
        if not m:
            return {"text": "nothing to do"}
        name = m.group(1)
        cmd = (f"printf 'def {name}():\\n    return 1\\n' > {name}.py && "
               f"printf 'from {name} import {name}\\ndef test_{name}():\\n    assert {name}() == 1\\n' > test_{name}.py")
        return {"bash": cmd} if not outs else {"text": f"added {name}"}
    fake = FakeModel(policy)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")  # green baseline
    sh(repo, "git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "fix baseline")
    plan = {"approach": "x", "test_command": TEST_CMD, "tasks": [
        {"id": "a", "title": "alpha", "description": "add alpha"},
        {"id": "b", "title": "beta", "description": "add beta"}]}
    try:
        cfg = Config(test_command=TEST_CMD, probe_max_steps=0, plan_revisions=0, engine="opencode",
                     team=TeamConfig(enabled=True, max_parallel=2, reviewers=["correctness"],
                                     release_notes=False, worktree_root=str(repo.parent / "wt")))
        cfg.opencode.bin, cfg.opencode.model, cfg.opencode.env, cfg.opencode.timeout = BIN, "fake/m", fake.env(), 120
        llms = {"product_manager": ScriptedLLM([j(SPEC)]),
                "architect": ScriptedLLM([j(plan), j({"rationale": "independent", "tasks": []})]),
                "qa": ScriptedLLM([j(EVAL_OK)]), "correctness_reviewer": ScriptedLLM([j(REVIEW_OK)])}
        h = Harness(repo, cfg, llms=llms, log=lambda m: None)
        st = h.start("add alpha and beta")
    finally:
        fake.close()
    assert st.status == "succeeded", st.error
    events = [json.loads(l) for l in (h.run_dir / "events.jsonl").read_text().splitlines()]
    assert max(e.get("running", 0) for e in events if e["kind"] == "task") == 2
    files = sh(repo, "git", "ls-tree", "-r", "--name-only", st.branch).split()
    assert {"alpha.py", "beta.py", "test_alpha.py", "test_beta.py"} <= set(files)
    assert st.usage["by_role"]["developer"]["calls"] == 4  # 2 steps x 2 developers


def test_opencode_init_cli(tmp_path: Path, repo: Path, capsys):
    from harness.cli import main
    assert main(["--repo", str(repo), "opencode", "init"]) == 0
    agents = sorted(p.name for p in (repo / ".opencode/agents").iterdir())
    assert "sdlc-lead.md" in agents and "sdlc-critic.md" in agents and len(agents) == 14
    cmds = sorted(p.name for p in (repo / ".opencode/commands").iterdir())
    assert cmds == ["sdlc-approve.md", "sdlc-build.md", "sdlc-critique.md", "sdlc-propose.md",
                    "sdlc-review.md", "sdlc-run.md", "sdlc-status.md"]
    assert "$ARGUMENTS" in (repo / ".opencode/commands/sdlc-propose.md").read_text()
    assert main(["--repo", str(repo), "opencode", "init"]) == 0
    assert "exists" in capsys.readouterr().out
    # opencode itself accepts every generated agent.
    env = {**os.environ, "OPENCODE_DISABLE_MODELS_FETCH": "1"}
    for name in ("sdlc-lead", "sdlc-developer", "sdlc-qa", "sdlc-critic", "sdlc-oracle"):
        out = subprocess.run([BIN, "debug", "agent", name], cwd=repo, env=env, capture_output=True,
                             text=True, stdin=subprocess.DEVNULL, timeout=60).stdout
        assert f'"name": "{name}"' in out, out[:500]
