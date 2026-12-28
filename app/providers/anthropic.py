from __future__ import annotations

import json
import logging
from typing import Mapping

from ..events import Usage
from ..sse import SSEEvent
from .base import ParsedResponse, Provider, StreamTap, as_int, error_type_of

log = logging.getLogger("gateway.provider.anthropic")


def usage_from_anthropic(u: dict) -> Usage:
    """Anthropic's input_tokens already EXCLUDES cache reads/writes, which are reported separately."""
    return Usage(
        input_tokens=as_int(u.get("input_tokens")),
        output_tokens=as_int(u.get("output_tokens")),
        cached_tokens=as_int(u.get("cache_read_input_tokens")),
        cache_write_tokens=as_int(u.get("cache_creation_input_tokens")),
    )


class AnthropicTap(StreamTap):
    """Anthropic splits usage across two events:
         message_start -> input + cache tokens (and output so far)
         message_delta -> CUMULATIVE output_tokens at the end
       Errors can also arrive as an `event: error` inside a 200 response."""

    def __init__(self) -> None:
        super().__init__()
        self._delta_events = 0

    @property
    def approx_output_tokens(self) -> int:
        return self._delta_events

    def on_event(self, ev: SSEEvent) -> None:
        name = ev.event
        if name == "content_block_delta":
            self._delta_events += 1                     # cheap: no JSON decoding for the hot event
        elif name == "message_start":
            msg = json.loads(ev.data).get("message") or {}
            self.model = msg.get("model")
            self.usage = usage_from_anthropic(msg.get("usage") or {})
        elif name == "message_delta":
            u = json.loads(ev.data).get("usage") or {}
            if self.usage is None:
                self.usage = Usage()
            # values are cumulative; only overwrite the fields that are present
            if u.get("output_tokens") is not None:
                self.usage.output_tokens = as_int(u["output_tokens"])
            if u.get("input_tokens") is not None:
                self.usage.input_tokens = as_int(u["input_tokens"])
            if u.get("cache_read_input_tokens") is not None:
                self.usage.cached_tokens = as_int(u["cache_read_input_tokens"])
            if u.get("cache_creation_input_tokens") is not None:
                self.usage.cache_write_tokens = as_int(u["cache_creation_input_tokens"])
        elif name == "message_stop":
            self.done = True
        elif name == "error":
            self.error_type = error_type_of(json.loads(ev.data).get("error"))


class AnthropicProvider(Provider):
    name = "anthropic"

    def auth_headers(self, incoming: Mapping[str, str]) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.api_key:
            headers["x-api-key"] = self.api_key
        elif "x-api-key" in incoming:
            headers["x-api-key"] = incoming["x-api-key"]
        if "anthropic-version" not in incoming:
            headers["anthropic-version"] = "2023-06-01"
        return headers

    def new_tap(self) -> StreamTap:
        return AnthropicTap()

    def parse_json_response(self, data) -> ParsedResponse:
        if not isinstance(data, dict):
            return ParsedResponse()
        return ParsedResponse(
            usage=usage_from_anthropic(data["usage"]) if isinstance(data.get("usage"), dict) else None,
            model=data.get("model"),
            error_type=error_type_of(data["error"]) if data.get("error") else None,
        )

    def error_body(self, message: str, error_type: str) -> dict:
        return {"type": "error", "error": {"type": error_type, "message": message}}
