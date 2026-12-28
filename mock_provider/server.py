"""A fake LLM provider for developing and testing the gateway without spending money.

Speaks enough of the OpenAI (/v1/chat/completions, /v1/embeddings) and Anthropic
(/v1/messages) wire formats, including SSE streaming with usage reporting.

Pick a behaviour per request with the `x-mock-scenario` header (the gateway forwards it):
    (none)  normal
    slow    150 ms between stream events (lets you disconnect mid-stream)
    split   stream bytes delivered in 7-byte slices (tests chunk-boundary handling)
    cutoff  stream dies abruptly after 3 events (provider crash)
    cache   report half of the prompt as served from cache
    429     rate-limit error
    500     server error

Gemini (/v1beta/models/<model>:generateContent and :streamGenerateContent) also understands:
    thinking report 40 thinking tokens (thoughtsTokenCount), which are NOT part of candidatesTokenCount

Run:  uvicorn mock_provider.server:app --port 9000
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="Mock LLM provider")
REPLY = "Hello from the mock provider. This answer is streamed word by word so you can test usage metering."
WORDS = REPLY.split(" ")


def _sse(data: dict | str, event: str | None = None) -> bytes:
    payload = data if isinstance(data, str) else json.dumps(data, separators=(",", ":"))
    return (f"event: {event}\n" if event else "").encode() + f"data: {payload}\n\n".encode()


def _resolved(model: str) -> str:
    return {"gpt-4o-mini": "gpt-4o-mini-2024-07-18", "gpt-4o": "gpt-4o-2024-08-06"}.get(model, model)


def _echo(request: Request) -> dict:
    """Reports which credential reached the 'provider' (proves the gateway never forwards its own keys)."""
    return {"x-mock-saw-auth": request.headers.get("authorization") or request.headers.get("x-api-key")
            or request.headers.get("x-goog-api-key") or "",
            "x-mock-saw-key-param": request.query_params.get("key", "")}


def _error(status: int, kind: str, anthropic: bool = False) -> JSONResponse:
    err = {"type": kind, "message": f"mock {kind}"}
    body = {"type": "error", "error": err} if anthropic else {"error": {**err, "code": kind}}
    return JSONResponse(body, status_code=status, headers={"retry-after": "1"})


async def _deliver(events: list[bytes], scenario: str) -> "AsyncIterator[bytes]":  # noqa: F821
    if scenario == "split":
        blob = b"".join(events)
        for i in range(0, len(blob), 7):
            yield blob[i:i + 7]
            await asyncio.sleep(0)
        return
    for n, ev in enumerate(events):
        if scenario == "cutoff" and n == 3:
            raise RuntimeError("mock provider crashed mid-stream")
        yield ev
        await asyncio.sleep(0.15 if scenario == "slow" else 0)


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    sc = request.headers.get("x-mock-scenario", "")
    if sc == "429":
        return _error(429, "rate_limit_error")
    if sc == "500":
        return _error(500, "server_error")

    model = _resolved(body.get("model", "gpt-4o-mini"))
    prompt = max(len(json.dumps(body.get("messages", []))) // 4, 1)
    cached = prompt // 2 if sc == "cache" else 0
    usage = {"prompt_tokens": prompt, "completion_tokens": len(WORDS), "total_tokens": prompt + len(WORDS),
             "prompt_tokens_details": {"cached_tokens": cached},
             "completion_tokens_details": {"reasoning_tokens": 0}}
    base = {"id": "chatcmpl-mock", "created": int(time.time()), "model": model}

    if not body.get("stream"):
        return JSONResponse({**base, "object": "chat.completion", "usage": usage,
                             "choices": [{"index": 0, "message": {"role": "assistant", "content": REPLY}, "finish_reason": "stop"}]},
                            headers=_echo(request))

    include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
    chunk = {**base, "object": "chat.completion.chunk"}
    null_usage = {"usage": None} if include_usage else {}
    events = [_sse({**chunk, "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}], **null_usage})]
    for w in WORDS:
        events.append(_sse({**chunk, "choices": [{"index": 0, "delta": {"content": w + " "}, "finish_reason": None}], **null_usage}))
    events.append(_sse({**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], **null_usage}))
    if include_usage:
        events.append(_sse({**chunk, "choices": [], "usage": usage}))
    events.append(_sse("[DONE]"))
    return StreamingResponse(_deliver(events, sc), media_type="text/event-stream", headers=_echo(request))


@app.post("/v1/embeddings")
async def embeddings(request: Request):
    body = await request.json()
    n = max(len(json.dumps(body.get("input", ""))) // 4, 1)
    return {"object": "list", "model": body.get("model", "text-embedding-3-small"),
            "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]}],
            "usage": {"prompt_tokens": n, "total_tokens": n}}


@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    sc = request.headers.get("x-mock-scenario", "")
    if sc == "429":
        return _error(429, "rate_limit_error", anthropic=True)
    if sc == "500":
        return _error(500, "api_error", anthropic=True)

    model = body.get("model", "claude-3-5-haiku-20241022")
    prompt = max(len(json.dumps(body.get("messages", []))) // 4, 1)
    cache_read = prompt // 2 if sc == "cache" else 0
    usage_in = {"input_tokens": prompt - cache_read, "cache_creation_input_tokens": 0, "cache_read_input_tokens": cache_read}

    if not body.get("stream"):
        return JSONResponse({"id": "msg_mock", "type": "message", "role": "assistant", "model": model,
                             "content": [{"type": "text", "text": REPLY}], "stop_reason": "end_turn",
                             "usage": {**usage_in, "output_tokens": len(WORDS)}}, headers=_echo(request))

    events = [
        _sse({"type": "message_start", "message": {"id": "msg_mock", "type": "message", "role": "assistant", "model": model,
                                                   "content": [], "usage": {**usage_in, "output_tokens": 1}}}, "message_start"),
        _sse({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, "content_block_start"),
        _sse({"type": "ping"}, "ping"),
    ]
    for w in WORDS:
        events.append(_sse({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": w + " "}}, "content_block_delta"))
    events += [
        _sse({"type": "content_block_stop", "index": 0}, "content_block_stop"),
        _sse({"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": len(WORDS)}}, "message_delta"),
        _sse({"type": "message_stop"}, "message_stop"),
    ]
    return StreamingResponse(_deliver(events, sc), media_type="text/event-stream", headers=_echo(request))


# ---------------------------------------------------------------------------------------------------- Gemini
def _gemini_usage(body: dict, sc: str) -> dict:
    prompt = max(len(json.dumps([body.get("systemInstruction"), body.get("contents", [])])) // 4, 1)
    thoughts, cached = (40 if sc == "thinking" else 0), (prompt // 2 if sc == "cache" else 0)
    usage = {"promptTokenCount": prompt, "candidatesTokenCount": len(WORDS), "totalTokenCount": prompt + len(WORDS) + thoughts,
             "promptTokensDetails": [{"modality": "TEXT", "tokenCount": prompt}]}
    if cached:
        usage["cachedContentTokenCount"] = cached
    if thoughts:
        usage["thoughtsTokenCount"] = thoughts      # absent (not 0) when the model did not think, like the real API
    return usage


def _gemini_chunk(text: str, version: str, finish: bool = False, usage: dict | None = None) -> dict:
    chunk = {"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}, "index": 0}],
             "modelVersion": version, "responseId": "mock-response"}
    if finish:
        chunk["candidates"][0]["finishReason"] = "STOP"
    if usage:
        chunk["usageMetadata"] = usage              # like the real API: only on the last chunk of a stream
    return chunk


@app.post("/v1beta/models/{model_action}")
@app.post("/v1/models/{model_action}")
async def gemini(model_action: str, request: Request):
    model, _, action = model_action.rpartition(":")
    body = await request.json()
    sc = request.headers.get("x-mock-scenario", "")
    if sc == "429":
        return JSONResponse({"error": {"code": 429, "message": "mock quota exceeded", "status": "RESOURCE_EXHAUSTED"}}, status_code=429)
    if sc == "500":
        return JSONResponse({"error": {"code": 500, "message": "mock internal error", "status": "INTERNAL"}}, status_code=500)

    version = {"gemini-2.0-flash": "gemini-2.0-flash-001"}.get(model, model)    # the API reports a pinned version
    usage = _gemini_usage(body, sc)
    if action == "generateContent":
        return JSONResponse(_gemini_chunk(REPLY, version, finish=True, usage=usage), headers=_echo(request))
    if action == "streamGenerateContent":
        groups = [" ".join(WORDS[i:i + 3]) + " " for i in range(0, len(WORDS), 3)]
        chunks = [_gemini_chunk(g, version, finish=(i == len(groups) - 1), usage=usage if i == len(groups) - 1 else None)
                  for i, g in enumerate(groups)]
        if request.query_params.get("alt") == "sse":
            events = [b"data: " + json.dumps(c).encode() + b"\r\n\r\n" for c in chunks]        # Google separates events with CRLF
            return StreamingResponse(_deliver(events, sc), media_type="text/event-stream", headers=_echo(request))
        return JSONResponse(chunks, headers=_echo(request))                         # without alt=sse: a JSON array
    return JSONResponse({"error": {"code": 404, "message": f"unknown method {action}", "status": "NOT_FOUND"}}, status_code=404)