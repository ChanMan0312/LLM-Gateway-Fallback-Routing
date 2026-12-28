from __future__ import annotations

import json
import logging
from typing import Mapping

from ..events import Usage
from ..sse import SSEEvent
from .base import ParsedResponse, Provider, StreamTap, as_int, error_type_of

log = logging.getLogger("gateway.provider.openai")


def usage_from_openai(u: dict) -> Usage:
    """OpenAI's prompt_tokens INCLUDES cached tokens, so split them out to get billable input."""
    prompt = as_int(u.get("prompt_tokens"))
    cached = as_int((u.get("prompt_tokens_details") or {}).get("cached_tokens"))
    return Usage(
        input_tokens=max(prompt - cached, 0),
        output_tokens=as_int(u.get("completion_tokens")),
        cached_tokens=cached,
        reasoning_tokens=as_int((u.get("completion_tokens_details") or {}).get("reasoning_tokens")),
    )


class OpenAITap(StreamTap):
    def on_event(self, ev: SSEEvent) -> None:
        data = ev.data
        if data == b"[DONE]":
            self.done = True
            return
        # JSON-decoding every chunk is wasted CPU. Decode only when we still need the model
        # name (first chunk) or the chunk visibly carries usage / an error.
        if self.model is None or b'"usage"' in data or b'"error"' in data:
            obj = json.loads(data)
            if self.model is None:
                self.model = obj.get("model")
            if obj.get("error"):
                self.error_type = error_type_of(obj["error"])
            if obj.get("usage"):                 # with include_usage, every earlier chunk has "usage": null
                self.usage = usage_from_openai(obj["usage"])


class OpenAIProvider(Provider):
    name = "openai"

    def __init__(self, base_url: str, api_key: str | None, *, inject_stream_usage: bool = True) -> None:
        super().__init__(base_url, api_key)
        self.inject_stream_usage = inject_stream_usage

    def auth_headers(self, incoming: Mapping[str, str]) -> dict[str, str]:
        if self.api_key:
            return {"authorization": f"Bearer {self.api_key}"}
        return {"authorization": incoming["authorization"]} if "authorization" in incoming else {}

    def prepare_body(self, endpoint: str, body: dict) -> dict:
        # OpenAI only reports usage on streams if asked. Without this, every streamed call
        # would be unbillable. Clients that did not ask will simply see one extra final chunk.
        if self.inject_stream_usage and body.get("stream") is True and endpoint.endswith("/chat/completions"):
            opts = dict(body.get("stream_options") or {})
            if not opts.get("include_usage"):
                opts["include_usage"] = True
                return {**body, "stream_options": opts}
        return body

    def new_tap(self) -> StreamTap:
        return OpenAITap()

    def parse_json_response(self, data) -> ParsedResponse:
        if not isinstance(data, dict):
            return ParsedResponse()
        return ParsedResponse(
            usage=usage_from_openai(data["usage"]) if isinstance(data.get("usage"), dict) else None,
            model=data.get("model"),
            error_type=error_type_of(data["error"]) if data.get("error") else None,
        )
