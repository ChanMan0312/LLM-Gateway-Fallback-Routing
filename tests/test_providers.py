import json

from app.providers.anthropic import AnthropicProvider
from app.providers.openai import OpenAIProvider, usage_from_openai


def sse(obj, event=None):
    d = obj if isinstance(obj, str) else json.dumps(obj)
    return (f"event: {event}\n" if event else "").encode() + f"data: {d}\n\n".encode()


def feed_bytewise(tap, blob):
    for i in range(len(blob)):
        tap.feed(blob[i:i + 1])


def test_openai_cached_tokens_are_split_out_of_input():
    u = usage_from_openai({"prompt_tokens": 1000, "completion_tokens": 50,
                           "prompt_tokens_details": {"cached_tokens": 400},
                           "completion_tokens_details": {"reasoning_tokens": 20}})
    assert (u.input_tokens, u.cached_tokens, u.output_tokens, u.reasoning_tokens) == (600, 400, 50, 20)


def test_openai_stream_usage_comes_from_final_chunk_only():
    blob = (sse({"model": "gpt-4o-mini-2024-07-18", "choices": [{"delta": {"content": "hi"}}], "usage": None})
            + sse({"model": "gpt-4o-mini-2024-07-18", "choices": [{"delta": {"content": " there"}}], "usage": None})
            + sse({"model": "gpt-4o-mini-2024-07-18", "choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 2}})
            + sse("[DONE]"))
    tap = OpenAIProvider("http://x", None).new_tap()
    feed_bytewise(tap, blob)
    assert tap.model == "gpt-4o-mini-2024-07-18"
    assert (tap.usage.input_tokens, tap.usage.output_tokens) == (9, 2)
    assert tap.done and not tap.usage.estimated


def test_openai_stream_without_usage_chunk_leaves_usage_none():
    blob = sse({"model": "m", "choices": [{"delta": {"content": "hi"}}]})
    tap = OpenAIProvider("http://x", None).new_tap()
    tap.feed(blob)
    assert tap.usage is None and not tap.done


def test_openai_midstream_error_is_captured():
    tap = OpenAIProvider("http://x", None).new_tap()
    tap.feed(sse({"model": "m", "choices": []}) + sse({"error": {"type": "server_error", "message": "boom"}}))
    assert tap.error_type == "server_error"


def test_openai_injects_include_usage_only_when_needed():
    p = OpenAIProvider("http://x", None)
    body = {"model": "m", "stream": True}
    out = p.prepare_body("/v1/chat/completions", body)
    assert out["stream_options"] == {"include_usage": True} and "stream_options" not in body   # original untouched
    keep = {"model": "m", "stream": True, "stream_options": {"include_usage": True}}
    assert p.prepare_body("/v1/chat/completions", keep) is keep
    plain = {"model": "m"}
    assert p.prepare_body("/v1/chat/completions", plain) is plain
    emb = {"model": "m", "stream": True}
    assert p.prepare_body("/v1/embeddings", emb) is emb
    assert OpenAIProvider("http://x", None, inject_stream_usage=False).prepare_body("/v1/chat/completions", body) is body


def test_openai_auth_uses_gateway_key_or_passes_client_key_through():
    assert OpenAIProvider("http://x", "sk-gw").auth_headers({"authorization": "Bearer client"}) == {"authorization": "Bearer sk-gw"}
    assert OpenAIProvider("http://x", None).auth_headers({"authorization": "Bearer client"}) == {"authorization": "Bearer client"}


ANTHROPIC_STREAM = (
    sse({"type": "message_start", "message": {"model": "claude-3-5-haiku-20241022",
         "usage": {"input_tokens": 25, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10, "output_tokens": 1}}}, "message_start")
    + sse({"type": "content_block_delta", "delta": {"text": "a"}}, "content_block_delta")
    + sse({"type": "content_block_delta", "delta": {"text": "b"}}, "content_block_delta")
    + sse({"type": "message_delta", "usage": {"output_tokens": 42}}, "message_delta")
    + sse({"type": "message_stop"}, "message_stop")
)


def test_anthropic_usage_is_assembled_from_start_and_delta():
    tap = AnthropicProvider("http://x", None).new_tap()
    feed_bytewise(tap, ANTHROPIC_STREAM)
    u = tap.usage
    assert tap.model == "claude-3-5-haiku-20241022" and tap.done
    assert (u.input_tokens, u.cached_tokens, u.cache_write_tokens, u.output_tokens) == (25, 100, 10, 42)


def test_anthropic_cutoff_before_delta_keeps_input_and_counts_deltas():
    cut = ANTHROPIC_STREAM[:ANTHROPIC_STREAM.index(b"event: message_delta")]
    tap = AnthropicProvider("http://x", None).new_tap()
    tap.feed(cut)
    assert tap.usage.input_tokens == 25 and not tap.done and tap.approx_output_tokens == 2


def test_anthropic_error_event_inside_a_200_stream():
    tap = AnthropicProvider("http://x", None).new_tap()
    tap.feed(sse({"type": "error", "error": {"type": "overloaded_error", "message": "x"}}, "error"))
    assert tap.error_type == "overloaded_error"


def test_anthropic_default_version_header_added():
    h = AnthropicProvider("http://x", "k").auth_headers({})
    assert h == {"x-api-key": "k", "anthropic-version": "2023-06-01"}
