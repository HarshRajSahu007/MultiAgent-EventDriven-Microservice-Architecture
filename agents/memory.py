"""Agent memory: LangGraph checkpoints in Postgres, encrypted by the agent itself.

Why a database: a task that waits for a customer's yes must survive restarts and deploys,
and continue on whichever pod picks it up. Memory inside a pod would be lost, or would
pin every conversation to one pod.

Why encrypted: checkpoints hold conversations and tool results such as order details.
The key exists only in the agent, so a database backup or a stolen database login reads
nothing. The encryption is authenticated (AES in EAX mode), and unencrypted data is
refused, so nobody with write access to the database can plant a memory the agent would
believe. That matters: checkpoints are turned back into Python objects when loaded.
(Small counters, such as the step number, are kept by LangGraph in plain JSON next to the
encrypted data. They hold nothing private.)
"""

import base64
import binascii
import re

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.encrypted import EncryptedSerializer
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from common.config import ConfigError, secret


class SealedSerializer(EncryptedSerializer):
    """LangGraph's encrypted serializer also reads plain data, to help migrations.
    We never wrote plain data, so plain data can only be planted. Refuse it."""

    def loads_typed(self, data):
        if (
            not isinstance(data, tuple)
            or len(data) != 2
            or not isinstance(data[0], str)
            or not data[0].endswith("+aes")
        ):
            raise ValueError("refusing unencrypted checkpoint data")
        return super().loads_typed(data)


async def open_memory(
    schema: str, *, max_connections: int = 10
) -> tuple[AsyncPostgresSaver, AsyncConnectionPool]:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ConfigError("MEMORY schema must be a valid PostgreSQL identifier")

    pool = AsyncConnectionPool(
        secret("MEMORY_DATABASE_URL"),
        min_size=1,
        max_size=max_connections,
        open=False,
        kwargs={
            # These three are what LangGraph's Postgres saver expects.
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            # The agent's own schema, created for it in db/02_schema.sql.
            "options": f"-c search_path={schema}",
        },
    )
    try:
        await pool.open(wait=True, timeout=15)
        encoded_key = secret("MEMORY_KEY", min_length=40)
        try:
            key = base64.b64decode(encoded_key, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ConfigError("MEMORY_KEY must be valid base64") from exc
        if len(key) != 32:
            raise ConfigError("MEMORY_KEY must decode to exactly 32 bytes")

        saver = AsyncPostgresSaver(pool, serde=SealedSerializer.from_pycryptodome_aes(key=key))
        await saver.setup()  # creates or migrates the checkpoint tables in that schema
        return saver, pool
    except BaseException:
        await pool.close()
        raise
