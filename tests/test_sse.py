from app.sse import SSEParser

STREAM = (b'event: a\ndata: {"n":1}\n\n'
          b'data: line1\ndata: line2\n\n'
          b': keep-alive comment\n\n'
          b'data: [DONE]\n\n')


def _all(parser, chunks):
    out = []
    for c in chunks:
        out += parser.feed(c)
    return out


def test_parses_events_fields_and_multiline_data():
    evs = _all(SSEParser(), [STREAM])
    assert [(e.event, e.data) for e in evs] == [
        ("a", b'{"n":1}'), (None, b"line1\nline2"), (None, b"[DONE]")]


def test_comments_are_ignored():
    assert _all(SSEParser(), [b": ping\n\n"]) == []


def test_result_is_identical_for_every_possible_chunk_boundary():
    expected = _all(SSEParser(), [STREAM])
    for cut in range(1, len(STREAM)):
        assert _all(SSEParser(), [STREAM[:cut], STREAM[cut:]]) == expected, f"cut at {cut}"


def test_one_byte_at_a_time():
    expected = _all(SSEParser(), [STREAM])
    assert _all(SSEParser(), [STREAM[i:i + 1] for i in range(len(STREAM))]) == expected


def test_crlf_line_endings_even_when_split_across_chunks():
    raw = b"event: x\r\ndata: hi\r\n\r\n"
    expected = _all(SSEParser(), [raw])
    assert expected[0].data == b"hi" and expected[0].event == "x"
    for cut in range(1, len(raw)):
        assert _all(SSEParser(), [raw[:cut], raw[cut:]]) == expected, f"cut at {cut}"


def test_incomplete_event_is_held_back():
    p = SSEParser()
    assert p.feed(b'data: {"a":') == []
    assert p.feed(b'1}\n\n')[0].data == b'{"a":1}'


def test_runaway_buffer_is_dropped():
    p = SSEParser()
    p.feed(b"x" * (1024 * 1024 + 1))
    assert p.overflowed and p.feed(b"data: y\n\n") == []
