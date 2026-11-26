"""Provider-agnostic structured output: ask for JSON, validate with Pydantic, retry.

Works with any model that can emit a fenced ```json block, so no provider-specific
tool-calling or JSON-mode features are needed.
"""
from __future__ import annotations

import json
import re
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from .budget import Meter
from .llm import Message

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


class StructuredOutputError(RuntimeError):
    pass


def extract_json(text: str) -> str:
    blocks = _FENCE.findall(text)
    if blocks:
        return blocks[-1].strip()
    # Fallback: outermost {...}
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        return text[start:end + 1]
    raise ValueError("no JSON object found in response")


def schema_hint(model: type[BaseModel]) -> str:
    return json.dumps(model.model_json_schema(), indent=1)


def call_structured(llm: Meter, system: str, user: str, model: type[T],
                    max_retries: int = 2) -> T:
    messages: list[Message] = [
        {"role": "system", "content": system},
        {"role": "user", "content": (
            f"{user}\n\nRespond with a single ```json fenced block matching this JSON schema "
            f"(no other JSON in the response):\n```\n{schema_hint(model)}\n```")},
    ]
    last_err = ""
    for _ in range(max_retries + 1):
        text = llm.complete(messages).text
        try:
            return model.model_validate_json(extract_json(text))
        except (ValueError, ValidationError) as e:
            last_err = str(e)[:3000]
            messages += [
                {"role": "assistant", "content": text},
                {"role": "user", "content": f"That output was invalid:\n{last_err}\n"
                                            "Reply again with ONLY a corrected ```json block."},
            ]
    raise StructuredOutputError(f"{model.__name__}: no valid output after retries: {last_err}")
