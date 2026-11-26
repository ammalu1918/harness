"""Shared team memory: an append-only JSONL message board in the run directory.

Agents post decisions, notes, findings, and escalations; later agents get a digest of the
relevant entries in their prompts. Developers post by printing ``HARNESS_NOTE: <text>``.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path


class Blackboard:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def post(self, sender: str, kind: str, content: str, task: str | None = None, **extra) -> None:
        entry = {"t": time.time(), "from": sender, "kind": kind, "task": task,
                 "content": content.strip()[:4000], **extra}
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(entry) + "\n")

    def entries(self, kinds: tuple[str, ...] | None = None) -> list[dict]:
        if not self.path.exists():
            return []
        with self._lock:
            lines = self.path.read_text().splitlines()
        out = [json.loads(l) for l in lines if l.strip()]
        return [e for e in out if kinds is None or e["kind"] in kinds]

    def digest(self, kinds: tuple[str, ...] = ("decision", "note"), limit: int = 25,
               max_chars: int = 6000) -> str:
        items = self.entries(kinds)[-limit:]
        if not items:
            return ""
        text = "\n".join(f"- [{e['from']}{('/' + e['task']) if e.get('task') else ''}] "
                         f"({e['kind']}) {e['content']}" for e in items)
        return text[-max_chars:]
