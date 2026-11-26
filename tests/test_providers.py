"""Provider wire-format tests against a local fake HTTP server (no real API calls)."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from harness.llm import AnthropicLLM, LLMError, OpenAICompatLLM, make_llm


@pytest.fixture
def server():
    seen: list[dict] = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            seen.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
            if self.path == "/v1/messages":
                out = {"content": [{"type": "text", "text": "hello from claude"}],
                       "usage": {"input_tokens": 1000, "output_tokens": 500,
                                 "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 10000}}
            elif self.path == "/v1/chat/completions":
                out = {"choices": [{"message": {"content": "hello from oai"}}],
                       "usage": {"prompt_tokens": 1007, "completion_tokens": 3,
                                 "prompt_tokens_details": {"cached_tokens": 1000}}}
            else:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b'{"error":"bad"}')
                return
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", seen
    srv.shutdown()


MSGS = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]


def test_anthropic_wire_format_and_pricing(server):
    url, seen = server
    llm = AnthropicLLM("m1", api_key="k", base_url=url, pricing={"m1": (3.0, 15.0)})
    c = llm.complete(MSGS)
    assert c.text == "hello from claude"
    # uncached input + output + cache write (1.25x) + cache read (0.1x)
    assert c.cost_usd == pytest.approx((1000 * 3 + 500 * 15 + 2000 * 3.75 + 10000 * 0.3) / 1e6)
    assert (c.cache_read_tokens, c.cache_write_tokens) == (10000, 2000)
    req = seen[0]
    assert req["body"]["system"] == [{"type": "text", "text": "be brief",
                                      "cache_control": {"type": "ephemeral"}}]
    assert req["body"]["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}]
    assert req["headers"]["x-api-key"] == "k"


def test_anthropic_cache_breakpoints_on_last_two_user_turns(server):
    url, seen = server
    convo = [{"role": "system", "content": "s"}] + [
        {"role": r, "content": f"{r}{i}"} for i in range(4) for r in ("user", "assistant")][:-1]
    AnthropicLLM("m1", api_key="k", base_url=url).complete(convo)
    msgs = seen[0]["body"]["messages"]
    marked = [i for i, m in enumerate(msgs) if isinstance(m["content"], list)]
    assert marked == [4, 6]  # the last two user turns; earlier turns stay plain strings
    AnthropicLLM("m1", api_key="k", base_url=url, cache=False).complete(convo)
    assert seen[1]["body"]["system"] == "s"


def test_openai_cached_tokens_priced_at_discount(server, monkeypatch):
    url, _ = server
    llm = OpenAICompatLLM("m", base_url=url + "/v1", api_key="k", pricing={"m": (2.0, 8.0)})
    c = llm.complete(MSGS)
    assert (c.input_tokens, c.cache_read_tokens) == (7, 1000)
    assert c.cost_usd == pytest.approx((7 * 2 + 3 * 8 + 1000 * 1.0) / 1e6)


def test_openai_compat_wire_format(server, monkeypatch):
    url, seen = server
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY", "sk-x")
    llm = make_llm(f"openai-compat:{url}/v1|local-model")
    c = llm.complete(MSGS)
    assert c.text == "hello from oai" and c.input_tokens == 7 and c.cache_read_tokens == 1000
    assert seen[0]["body"]["model"] == "local-model"
    assert seen[0]["body"]["messages"] == MSGS
    assert seen[0]["headers"]["authorization"] == "Bearer sk-x"


def test_non_retryable_error_raises(server):
    url, _ = server
    with pytest.raises(LLMError, match="HTTP 400"):
        OpenAICompatLLM("m", base_url=url + "/nope", api_key="k").complete(MSGS)


def test_make_llm_specs():
    assert make_llm("anthropic:claude-x").name == "anthropic:claude-x"
    assert make_llm("openai:gpt-x").name == "openai:gpt-x"
    assert make_llm("litellm:gemini/x").name == "litellm:gemini/x"
    with pytest.raises(ValueError):
        make_llm("nope")


def test_cli_end_to_end_over_http(tmp_path, monkeypatch):
    """Full `harness run` through make_llm + HTTP, with a fake role-aware model server."""
    import subprocess
    from harness.cli import main
    from tests.test_harness import DONE, EVAL_OK, FIX, PLAN, REVIEW_OK, SPEC, j

    def answer(body):
        system = body["messages"][0]["content"]
        last = body["messages"][-1]["content"]
        if "staff engineer" in system:
            return j(SPEC)
        if "tech lead" in system:
            return j(PLAN)
        if "adversarial reviewer" in system:
            return j({"approved": True, "issues": []})
        if "senior software engineer" in system:
            return DONE if "<returncode>" in last else FIX
        if "skeptical evaluator" in system:
            return j(EVAL_OK)
        if "code reviewer" in system:
            return j(REVIEW_OK)
        raise AssertionError(system[:80])

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            data = json.dumps({"choices": [{"message": {"content": answer(body)}}],
                               "usage": {"prompt_tokens": 1000, "completion_tokens": 100}}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        repo = tmp_path / "p"
        repo.mkdir()
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n")
        (repo / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
        (repo / "harness.toml").write_text(
            '[pricing]\n"fake" = [3.0, 15.0]\n[gates]\nauto_merge = "low"\n')
        for c in (["git", "init", "-q", "-b", "main"], ["git", "add", "-A"],
                  ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
            subprocess.run(c, cwd=repo, check=True)
        monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
        rc = main(["--repo", str(repo), "run", "add() is broken",
                   "--model", f"openai-compat:http://127.0.0.1:{srv.server_port}/v1|fake",
                   "--no-qa", "--no-input"])
        assert rc == 0
        assert "a + b" in (repo / "calc.py").read_text()  # auto-merged into main
        state = json.loads(next((repo / ".harness" / "runs").glob("*/state.json")).read_text())
        assert state["outcome"] == "merged"
        assert state["usage"]["cost_usd"] == pytest.approx(state["usage"]["calls"] * 0.0045)
    finally:
        srv.shutdown()
