import json

import asyncpg


def _jsonb_encode(value) -> bytes:
    return b"\x01" + json.dumps(value).encode()      # jsonb binary format = version byte + JSON text


def _jsonb_decode(data: bytes):
    return json.loads(data[1:])


async def create_pool(dsn: str) -> asyncpg.Pool:
    async def init(conn: asyncpg.Connection) -> None:
        # COPY (our bulk-insert path) speaks the BINARY protocol, so the jsonb codec must be binary
        # too; asyncpg's default text codec fails with "no binary format encoder for type jsonb".
        await conn.set_type_codec("jsonb", encoder=_jsonb_encode, decoder=_jsonb_decode,
                                  schema="pg_catalog", format="binary")

    return await asyncpg.create_pool(dsn, min_size=1, max_size=5, init=init)
