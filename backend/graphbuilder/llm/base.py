"""Provider-agnostic LLM interface with schema-enforced JSON output, retries and usage logging."""

from __future__ import annotations

import json
import logging
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TypeVar

from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)


class LLMError(RuntimeError):
    pass


@dataclass
class LLMResult:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0


def _strip_fences(s: str) -> str:
    s = s.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    if m:
        return m.group(1).strip()
    start = min([i for i in (s.find("{"), s.find("[")) if i >= 0], default=0)
    return s[start:]


class LLM(ABC):
    model: str = ""

    def __init__(self, usage_sink=None, routes: dict[str, str] | None = None) -> None:
        # usage_sink(purpose, model, in_tokens, out_tokens, latency_ms, ok, workspace_id)
        self._usage_sink = usage_sink
        # per-purpose model overrides, e.g. {"extract": "qwen2.5:7b", "chat": "llama3.1:8b"}
        self.routes: dict[str, str] = dict(routes or {})

    def model_for(self, purpose: str) -> str:
        return self.routes.get(purpose) or self.model

    @abstractmethod
    def _generate(
        self, system: str, user: str, *, json_schema: dict | None, schema_name: str,
        temperature: float, max_tokens: int, model: str,
    ) -> LLMResult: ...

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Return embeddings or None if the provider/model doesn't support them."""
        return None

    def _record(self, purpose: str, res: LLMResult | None, t0: float, ok: bool, ws: str) -> None:
        if self._usage_sink:
            try:
                self._usage_sink(
                    purpose, self.model_for(purpose), res.input_tokens if res else 0, res.output_tokens if res else 0,
                    int((time.monotonic() - t0) * 1000), ok, ws,
                )
            except Exception:  # pragma: no cover - usage logging must never break the pipeline
                log.exception("usage sink failed")

    def text(self, system: str, user: str, *, purpose: str = "text", workspace_id: str = "",
             temperature: float = 0.2, max_tokens: int = 1500) -> str:
        t0 = time.monotonic()
        try:
            res = self._generate(system, user, json_schema=None, schema_name="", temperature=temperature,
                                 max_tokens=max_tokens, model=self.model_for(purpose))
        except Exception:
            self._record(purpose, None, t0, False, workspace_id)
            raise
        self._record(purpose, res, t0, True, workspace_id)
        return res.text

    def structured(
        self, system: str, user: str, schema: type[M], *, purpose: str = "structured",
        workspace_id: str = "", temperature: float = 0.0, max_tokens: int = 4000, retries: int = 1,
    ) -> M:
        """Generate output that must validate against `schema`. On a validation error the model is
        shown the error and asked to fix its output (up to `retries` times)."""
        json_schema = schema.model_json_schema()
        prompt = user
        last_err = ""
        for attempt in range(retries + 1):
            t0 = time.monotonic()
            try:
                res = self._generate(system, prompt, json_schema=json_schema, schema_name=schema.__name__,
                                     temperature=temperature, max_tokens=max_tokens, model=self.model_for(purpose))
            except Exception:
                self._record(purpose, None, t0, False, workspace_id)
                raise
            try:
                obj = schema.model_validate(json.loads(_strip_fences(res.text)))
                self._record(purpose, res, t0, True, workspace_id)
                return obj
            except (ValidationError, json.JSONDecodeError) as e:
                self._record(purpose, res, t0, False, workspace_id)
                last_err = str(e)[:2000]
                log.warning("LLM output failed validation (attempt %d): %s", attempt + 1, last_err[:300])
                prompt = (
                    f"{user}\n\nYour previous answer was invalid:\n{last_err}\n"
                    f"Return ONLY a JSON object matching the schema."
                )
        raise LLMError(f"LLM output failed schema validation: {last_err}")
