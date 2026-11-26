"""Model-agnostic LLM providers.

Every provider implements ``complete(messages) -> Completion``. Messages are
plain ``{"role": ..., "content": ...}`` dicts with roles system/user/assistant.

Provider specs (used by config and CLI):
    anthropic:<model>                      native Messages API (ANTHROPIC_API_KEY)
    openai:<model>                         OpenAI Chat Completions (OPENAI_API_KEY)
    openai-compat:<base_url>|<model>       any OpenAI-compatible server (vLLM, Ollama,
                                           OpenRouter...). Key from OPENAI_COMPAT_API_KEY.
    litellm:<model>                        anything LiteLLM supports (optional dependency)
    opencode:<provider>/<model>            through the opencode CLI and its configured providers
                                           (``opencode:`` alone uses opencode's default model)
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, Protocol, Sequence

Message = dict[str, str]


@dataclass
class Completion:
    text: str
    input_tokens: int = 0          # uncached input tokens
    output_tokens: int = 0
    cost_usd: float = 0.0
    cache_read_tokens: int = 0     # input served from the provider's prompt cache
    cache_write_tokens: int = 0    # input written to the prompt cache


class LLM(Protocol):
    name: str

    def complete(self, messages: Sequence[Message]) -> Completion: ...


class LLMError(RuntimeError):
    pass


# ---------------------------------------------------------------- pricing
# USD per million tokens: [input, output] or [input, output, cache_write, cache_read].
# Unknown models cost 0 unless the user sets prices in harness.toml under [pricing].
# Without explicit cache prices: Anthropic-style write = 1.25x input, read = 0.1x input;
# other providers write = 1x input, read = 0.5x input.
DEFAULT_PRICING: dict[str, tuple[float, ...]] = {}


def _price(model: str, pricing: dict, tin: int, tout: int, cw: int = 0, cr: int = 0,
           anthropic: bool = False) -> float:
    p = pricing.get(model) or DEFAULT_PRICING.get(model)
    if not p:
        return 0.0
    pin, pout = p[0], p[1]
    pcw = p[2] if len(p) > 2 else pin * (1.25 if anthropic else 1.0)
    pcr = p[3] if len(p) > 3 else pin * (0.1 if anthropic else 0.5)
    return (tin * pin + tout * pout + cw * pcw + cr * pcr) / 1e6


# ---------------------------------------------------------------- HTTP helper
def _post_json(url: str, headers: dict[str, str], body: dict, timeout: float = 600,
               retries: int = 4) -> dict:
    data = json.dumps(body).encode()
    last: Exception | None = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers={"content-type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:2000]
            last = LLMError(f"HTTP {e.code} from {url}: {detail}")
            if e.code not in (408, 409, 429, 500, 502, 503, 504, 529):
                raise last from e
        except (urllib.error.URLError, TimeoutError) as e:
            last = LLMError(f"network error calling {url}: {e}")
        time.sleep(min(2 ** attempt * 2, 30))
    raise last  # type: ignore[misc]


# ---------------------------------------------------------------- providers
@dataclass
class AnthropicLLM:
    model: str
    api_key: str | None = None
    base_url: str = "https://api.anthropic.com"
    max_tokens: int = 16000
    pricing: dict = field(default_factory=dict)
    cache: bool = True   # prompt caching: system prompt + rolling conversation breakpoints

    @property
    def name(self) -> str:
        return f"anthropic:{self.model}"

    def _body(self, messages: Sequence[Message]) -> dict:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        msgs: list[dict] = [{"role": m["role"], "content": m["content"]}
                            for m in messages if m["role"] != "system"]
        body: dict = {"model": self.model, "max_tokens": self.max_tokens, "messages": msgs}
        if not self.cache:
            if system:
                body["system"] = system
            return body
        if system:
            body["system"] = [{"type": "text", "text": system,
                               "cache_control": {"type": "ephemeral"}}]
        # Breakpoints on the last two user turns: this turn writes the cache for the whole
        # prefix, and the previous breakpoint guarantees the next turn finds it (max 4 total).
        user_idx = [i for i, m in enumerate(msgs) if m["role"] == "user"][-2:]
        for i in user_idx:
            msgs[i]["content"] = [{"type": "text", "text": msgs[i]["content"],
                                   "cache_control": {"type": "ephemeral"}}]
        return body

    def complete(self, messages: Sequence[Message]) -> Completion:
        key = self.api_key or os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise LLMError("ANTHROPIC_API_KEY is not set")
        out = _post_json(f"{self.base_url}/v1/messages",
                         {"x-api-key": key, "anthropic-version": "2023-06-01"}, self._body(messages))
        text = "".join(b.get("text", "") for b in out.get("content", []) if b.get("type") == "text")
        u = out.get("usage", {})
        tin, tout = u.get("input_tokens", 0) or 0, u.get("output_tokens", 0) or 0
        cw = u.get("cache_creation_input_tokens", 0) or 0
        cr = u.get("cache_read_input_tokens", 0) or 0
        return Completion(text, tin, tout, _price(self.model, self.pricing, tin, tout, cw, cr, True),
                          cache_read_tokens=cr, cache_write_tokens=cw)


@dataclass
class OpenAICompatLLM:
    model: str
    base_url: str = "https://api.openai.com/v1"
    api_key: str | None = None
    api_key_env: str = "OPENAI_API_KEY"
    pricing: dict = field(default_factory=dict)
    label: str = "openai"

    @property
    def name(self) -> str:
        return f"{self.label}:{self.model}"

    def complete(self, messages: Sequence[Message]) -> Completion:
        key = self.api_key or os.environ.get(self.api_key_env, "")
        headers = {"authorization": f"Bearer {key}"} if key else {}
        out = _post_json(f"{self.base_url.rstrip('/')}/chat/completions", headers,
                         {"model": self.model, "messages": list(messages)})
        try:
            text = out["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError) as e:
            raise LLMError(f"unexpected response: {json.dumps(out)[:1000]}") from e
        u = out.get("usage") or {}
        prompt, tout = u.get("prompt_tokens", 0) or 0, u.get("completion_tokens", 0) or 0
        cr = ((u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0)  # automatic caching
        tin = max(prompt - cr, 0)
        return Completion(text, tin, tout, _price(self.model, self.pricing, tin, tout, 0, cr),
                          cache_read_tokens=cr)


@dataclass
class LiteLLM:
    model: str

    @property
    def name(self) -> str:
        return f"litellm:{self.model}"

    def complete(self, messages: Sequence[Message]) -> Completion:
        try:
            import litellm  # type: ignore
        except ImportError as e:
            raise LLMError("litellm provider requested but `pip install litellm` not done") from e
        resp = litellm.completion(model=self.model, messages=list(messages))
        text = resp.choices[0].message.content or ""
        u = getattr(resp, "usage", None)
        try:
            cost = float(litellm.completion_cost(completion_response=resp))
        except Exception:
            cost = 0.0
        return Completion(text, getattr(u, "prompt_tokens", 0) or 0,
                          getattr(u, "completion_tokens", 0) or 0, cost)


class ScriptedLLM:
    """Deterministic provider for tests and dry runs.

    ``script`` is either a list of canned responses (consumed in order) or a
    callable ``(messages) -> str``.
    """

    def __init__(self, script: list[str] | Callable[[Sequence[Message]], str], name: str = "scripted"):
        self._script = script
        self._i = 0
        self.name = name
        self.calls: list[list[Message]] = []

    def complete(self, messages: Sequence[Message]) -> Completion:
        self.calls.append([dict(m) for m in messages])
        if callable(self._script):
            text = self._script(messages)
        else:
            if self._i >= len(self._script):
                raise LLMError(f"{self.name}: script exhausted after {self._i} calls")
            text = self._script[self._i]
            self._i += 1
        return Completion(text, sum(len(m["content"]) for m in messages) // 4, len(text) // 4, 0.0)


def make_llm(spec: str, pricing: dict | None = None) -> LLM:
    pricing = pricing or {}
    kind, _, rest = spec.partition(":")
    if not rest and kind != "opencode":
        raise ValueError(f"bad model spec {spec!r}; expected '<provider>:<model>'")
    if kind == "anthropic":
        return AnthropicLLM(rest, pricing=pricing)
    if kind == "openai":
        return OpenAICompatLLM(rest, pricing=pricing)
    if kind == "openai-compat":
        base, _, model = rest.rpartition("|")
        if not base:
            raise ValueError("openai-compat spec must be 'openai-compat:<base_url>|<model>'")
        return OpenAICompatLLM(model, base_url=base, api_key_env="OPENAI_COMPAT_API_KEY",
                               pricing=pricing, label="openai-compat")
    if kind == "litellm":
        return LiteLLM(rest)
    if kind == "opencode":
        from .opencode import OpencodeLLM
        return OpencodeLLM(rest or None)
    raise ValueError(f"unknown provider {kind!r}")
