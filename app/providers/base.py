"""Provider adapter interface.

A provider adapter knows four provider-specific things:
  1. how to authenticate upstream
  2. how to tweak a request so usage is reported (e.g. OpenAI stream_options)
  3. how to read usage out of a normal JSON response
  4. how to read usage out of an SSE stream (a StreamTap)
"""
from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Mapping

from ..events import Usage
from ..sse import SSEEvent, SSEParser

log = logging.getLogger("gateway.provider")


def as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def error_type_of(err: Any) -> str:
    if isinstance(err, dict):
        return str(err.get("type") or err.get("status") or err.get("code") or "error")[:100]
    return "error"


@dataclass
class ParsedResponse:
    usage: Usage | None = None
    model: str | None = None
    error_type: str | None = None


class StreamTap(ABC):
    """Watches an SSE stream as it flows past and extracts usage. It never modifies bytes."""

    def __init__(self) -> None:
        self._parser = SSEParser()
        self.usage: Usage | None = None
        self.model: str | None = None
        self.error_type: str | None = None
        self.done = False            # True once the provider's normal end-of-stream marker was seen
        self.event_count = 0

    def feed(self, chunk: bytes) -> None:
        for ev in self._parser.feed(chunk):
            self.event_count += 1
            try:
                self.on_event(ev)
            except Exception:                               # noqa: BLE001
                # One undecodable event must not hide the usage report that follows it in the same chunk.
                log.debug("could not interpret a stream event", exc_info=True)

    @property
    def approx_output_tokens(self) -> int:
        """Rough output size for streams that were cut off before usage was reported."""
        return self.event_count

    @abstractmethod
    def on_event(self, ev: SSEEvent) -> None: ...


class Provider(ABC):
    name: str
    credential_query_params: frozenset[str] = frozenset()   # query parameters that carry an API key (stripped upstream)

    def __init__(self, base_url: str, api_key: str | None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    @abstractmethod
    def auth_headers(self, incoming: Mapping[str, str]) -> dict[str, str]: ...

    def requested_model(self, endpoint: str, body: dict) -> str | None:
        """Which model the caller asked for. Most APIs put it in the body; Gemini puts it in the URL."""
        model = body.get("model")
        return model if isinstance(model, str) else None

    def requested_max_tokens(self, body: dict) -> int | None:
        """The caller's output-token cap, used only to size the budget reservation."""
        value = body.get("max_tokens") or body.get("max_completion_tokens")
        return value if isinstance(value, int) else None

    def query_credentials(self, params: Mapping[str, str]) -> dict[str, str]:
        """Credentials a client passed in the URL, expressed as headers (see credential_query_params)."""
        return {}

    def prepare_body(self, endpoint: str, body: dict) -> dict:
        """Return the body to send upstream (may be the same object when unchanged)."""
        return body

    @abstractmethod
    def new_tap(self) -> StreamTap: ...

    @abstractmethod
    def parse_json_response(self, data: Any) -> ParsedResponse:
        """`data` is the decoded JSON body: a dict, or a list for APIs that stream a JSON array."""
        ...

    def error_body(self, message: str, error_type: str) -> dict:
        return {"error": {"message": message, "type": error_type, "code": None}}