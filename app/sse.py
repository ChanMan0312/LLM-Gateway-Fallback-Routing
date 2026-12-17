"""Incremental Server-Sent Events parser.

Network chunks do not respect event boundaries: one TCP read can hold half an
event, three events, or end in the middle of a UTF-8 character. So the parser
buffers bytes and only emits an event once its terminating blank line arrived.
"""
from __future__ import annotations

from typing import NamedTuple

MAX_BUFFER = 1024 * 1024  # a "stream" that never produces a blank line is not SSE; stop buffering


class SSEEvent(NamedTuple):
    event: str | None
    data: bytes


class SSEParser:
    __slots__ = ("_buf", "overflowed")

    def __init__(self) -> None:
        self._buf = b""
        self.overflowed = False

    def feed(self, chunk: bytes) -> list[SSEEvent]:
        if self.overflowed:
            return []
        self._buf += chunk
        # Normalize CRLF so we only ever search for b"\n\n". Done on the whole buffer so a
        # "\r" and "\n" split across two chunks are still joined correctly.
        if b"\r" in self._buf:
            self._buf = self._buf.replace(b"\r\n", b"\n")

        events: list[SSEEvent] = []
        while (idx := self._buf.find(b"\n\n")) != -1:
            block, self._buf = self._buf[:idx], self._buf[idx + 2:]
            ev = self._parse_block(block)
            if ev is not None:
                events.append(ev)

        if len(self._buf) > MAX_BUFFER:
            self._buf, self.overflowed = b"", True
        return events

    @staticmethod
    def _parse_block(block: bytes) -> SSEEvent | None:
        event: str | None = None
        data_lines: list[bytes] = []
        for line in block.split(b"\n"):
            if not line or line.startswith(b":"):      # blank line or comment / keep-alive ping
                continue
            field, _, value = line.partition(b":")
            if value.startswith(b" "):
                value = value[1:]
            if field == b"data":
                data_lines.append(value)
            elif field == b"event":
                event = value.decode("utf-8", "replace")
        if not data_lines:
            return None
        return SSEEvent(event, b"\n".join(data_lines))
