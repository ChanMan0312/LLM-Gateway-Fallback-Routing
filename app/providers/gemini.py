"""Google Gemini API (generativelanguage.googleapis.com), the Gemini Developer API.

  * The model is in the URL (/v1beta/models/<model>:generateContent), not in the body.
  * The API key travels as the `x-goog-api-key` header, or as a `?key=` query parameter.
  * Streaming is `:streamGenerateContent?alt=sse`. Without alt=sse the API streams a JSON ARRAY instead.
  * Usage is `usageMetadata`, and it only appears on the last chunk of a stream.

Token accounting (verified against Google's API reference):
  promptTokenCount         INCLUDES cached tokens, like OpenAI's prompt_tokens
  cachedContentTokenCount  the cached part of the prompt
  candidatesTokenCount     the answer only: thinking tokens are NOT in it
  thoughtsTokenCount       thinking tokens, billed as output; the field is absent when there were none
  toolUsePromptTokenCount  results of tool calls fed back to the model, billed as input
  totalTokenCount          = prompt + candidates + thoughts (+ tool use)
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Mapping

from ..events import Usage
from ..sse import SSEEvent
from .base import ParsedResponse, Provider, StreamTap, as_int, error_type_of

log = logging.getLogger("gateway.provider.gemini")

_PATH = re.compile(r"^/(?:v1|v1beta|v1alpha)/models/(?P<model>[^/:]+):(?P<action>[A-Za-z]+)$")


def usage_from_gemini(u: dict) -> Usage:
    prompt, cached = as_int(u.get("promptTokenCount")), as_int(u.get("cachedContentTokenCount"))
    tool_use, thoughts = as_int(u.get("toolUsePromptTokenCount")), as_int(u.get("thoughtsTokenCount"))
    return Usage(
        input_tokens=max(prompt + tool_use - cached, 0),
        output_tokens=as_int(u.get("candidatesTokenCount")) + thoughts,      # thinking is billed as output
        cached_tokens=cached,
        reasoning_tokens=thoughts,
    )


def _finished(chunk: dict) -> bool:
    """True once the model reported why it stopped (STOP, MAX_TOKENS, SAFETY, ...) or the prompt was blocked."""
    if any(isinstance(c, dict) and c.get("finishReason") for c in chunk.get("candidates") or []):
        return True
    return bool((chunk.get("promptFeedback") or {}).get("blockReason"))


class GeminiTap(StreamTap):
    """Reads the SSE stream. Every event is a full GenerateContentResponse; the last usageMetadata seen wins."""

    def on_event(self, ev: SSEEvent) -> None:
        chunk = json.loads(ev.data)
        if not isinstance(chunk, dict):
            return
        if self.model is None:
            self.model = chunk.get("modelVersion")
        if chunk.get("error"):
            self.error_type = error_type_of(chunk["error"])
        if isinstance(chunk.get("usageMetadata"), dict):
            self.usage = usage_from_gemini(chunk["usageMetadata"])
        if _finished(chunk):
            self.done = True


class GeminiProvider(Provider):
    name = "gemini"
    credential_query_params = frozenset({"key"})

    # Our own refusals, in the shape Google clients expect: {"error": {"code", "message", "status"}}
    _ERRORS = {
        "authentication_error": (401, "UNAUTHENTICATED"), "permission_error": (403, "PERMISSION_DENIED"),
        "rate_limit_error": (429, "RESOURCE_EXHAUSTED"), "budget_exceeded": (402, "FAILED_PRECONDITION"),
        "invalid_request_error": (400, "INVALID_ARGUMENT"), "request_too_large": (413, "INVALID_ARGUMENT"),
        "gateway_unavailable": (503, "UNAVAILABLE"), "gateway_timeout": (504, "DEADLINE_EXCEEDED"),
        "gateway_upstream_error": (502, "UNAVAILABLE"),
    }

    def auth_headers(self, incoming: Mapping[str, str]) -> dict[str, str]:
        if self.api_key:
            return {"x-goog-api-key": self.api_key}
        out = {}
        if incoming.get("x-goog-api-key"):
            out["x-goog-api-key"] = incoming["x-goog-api-key"]
        if incoming.get("authorization"):                       # OAuth bearer tokens pass through when no key is configured
            out["authorization"] = incoming["authorization"]
        return out

    def query_credentials(self, params: Mapping[str, str]) -> dict[str, str]:
        return {"x-goog-api-key": params["key"]} if params.get("key") else {}

    def requested_model(self, endpoint: str, body: dict) -> str | None:
        m = _PATH.match(endpoint)
        return m.group("model") if m else None

    def requested_max_tokens(self, body: dict) -> int | None:
        cfg = body.get("generationConfig") or body.get("generation_config") or {}
        value = cfg.get("maxOutputTokens") or cfg.get("max_output_tokens") if isinstance(cfg, dict) else None
        return value if isinstance(value, int) else None

    def new_tap(self) -> StreamTap:
        return GeminiTap()

    def parse_json_response(self, data: Any) -> ParsedResponse:
        chunks = [c for c in (data if isinstance(data, list) else [data]) if isinstance(c, dict)]
        out = ParsedResponse()
        for chunk in chunks:                                    # a JSON-array stream: the last usageMetadata is the total
            out.model = out.model or chunk.get("modelVersion")
            if chunk.get("error"):
                out.error_type = error_type_of(chunk["error"])
            if isinstance(chunk.get("usageMetadata"), dict):
                out.usage = usage_from_gemini(chunk["usageMetadata"])
        return out

    def error_body(self, message: str, error_type: str) -> dict:
        code, status = self._ERRORS.get(error_type, (500, "INTERNAL"))
        return {"error": {"code": code, "message": message, "status": status}}