"""Shared cost/call accounting across all agents in a run."""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Sequence

from .llm import LLM, Completion, Message


class BudgetExceeded(RuntimeError):
    pass


_BUCKETS = ("by_role", "by_stage", "by_task", "by_model")


@dataclass
class Usage:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    by_role: dict[str, dict[str, float]] = field(default_factory=dict)
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    by_stage: dict[str, dict[str, float]] = field(default_factory=dict)
    by_task: dict[str, dict[str, float]] = field(default_factory=dict)
    by_model: dict[str, dict[str, float]] = field(default_factory=dict)

    @property
    def cache_hit_rate(self) -> float:
        total = self.input_tokens + self.cache_read_tokens + self.cache_write_tokens
        return self.cache_read_tokens / total if total else 0.0

    def to_dict(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "cost_usd": round(self.cost_usd, 4),
                "cache_read_tokens": self.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "cache_hit_rate": round(self.cache_hit_rate, 4),
                **{b: getattr(self, b) for b in _BUCKETS}}

    @classmethod
    def from_dict(cls, d: dict) -> "Usage":
        return cls(d.get("calls", 0), d.get("input_tokens", 0), d.get("output_tokens", 0),
                   d.get("cost_usd", 0.0), d.get("by_role", {}), d.get("cache_read_tokens", 0),
                   d.get("cache_write_tokens", 0), d.get("by_stage", {}), d.get("by_task", {}),
                   d.get("by_model", {}))


@dataclass
class Budget:
    max_cost_usd: float | None = None
    max_calls: int | None = None
    usage: Usage = field(default_factory=Usage)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def check(self) -> None:
        if self.max_cost_usd is not None and self.usage.cost_usd >= self.max_cost_usd:
            raise BudgetExceeded(f"cost budget ${self.max_cost_usd:.2f} exhausted "
                                 f"(spent ${self.usage.cost_usd:.2f})")
        if self.max_calls is not None and self.usage.calls >= self.max_calls:
            raise BudgetExceeded(f"call budget {self.max_calls} exhausted")

    def record(self, role: str, c: Completion, stage: str | None = None, task: str | None = None,
               model: str | None = None) -> None:
        with self._lock:
            self._record(role, c, stage, task, model)

    def _record(self, role: str, c: Completion, stage: str | None, task: str | None,
                model: str | None) -> None:
        u = self.usage
        u.calls += 1
        u.input_tokens += c.input_tokens
        u.output_tokens += c.output_tokens
        u.cache_read_tokens += c.cache_read_tokens
        u.cache_write_tokens += c.cache_write_tokens
        u.cost_usd += c.cost_usd
        for bucket, key in (("by_role", role), ("by_stage", stage), ("by_task", task),
                            ("by_model", model)):
            if not key:
                continue
            r = getattr(u, bucket).setdefault(key, {"calls": 0, "cost_usd": 0.0})
            r["calls"] += 1
            r["cost_usd"] = round(r["cost_usd"] + c.cost_usd, 6)
            for k, v in (("input_tokens", c.input_tokens), ("output_tokens", c.output_tokens),
                         ("cache_read_tokens", c.cache_read_tokens)):
                r[k] = r.get(k, 0) + v


class SessionBudgetExceeded(RuntimeError):
    """One agent session hit its own cost cap: the attempt fails, the run continues."""


class Meter:
    """Wraps an LLM so every call is checked against and recorded in the budget.

    ``stage``/``task`` tag usage for cost reports; ``session_cap_usd`` caps one agent session.
    """

    def __init__(self, llm: LLM, budget: Budget, role: str, stage: str | None = None,
                 task: str | None = None, session_cap_usd: float | None = None):
        self.llm, self.budget, self.role = llm, budget, role
        self.stage, self.task, self.session_cap_usd = stage, task, session_cap_usd
        self.spent = 0.0

    @property
    def name(self) -> str:
        return self.llm.name

    def check(self) -> None:
        self.budget.check()
        if self.session_cap_usd is not None and self.spent >= self.session_cap_usd:
            raise SessionBudgetExceeded(
                f"session cost cap ${self.session_cap_usd:.2f} reached (spent ${self.spent:.2f})")

    def record(self, c: Completion) -> None:
        self.spent += c.cost_usd
        self.budget.record(self.role, c, self.stage, self.task, self.llm.name)

    def complete(self, messages: Sequence[Message]) -> Completion:
        self.check()
        c = self.llm.complete(messages)
        self.record(c)
        return c
