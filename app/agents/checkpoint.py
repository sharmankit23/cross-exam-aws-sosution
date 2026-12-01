"""Where a waiting agent is kept. LangGraph's PostgreSQL checkpointer.

After every step of an agent run (a model answer, a tool result), LangGraph writes the whole state
of the conversation to PostgreSQL under a `thread_id`. When a gated tool call stops the agent for a
person (HumanInTheLoopMiddleware), the run ENDS: the Lambda (or Runtime session) is free, nothing is held in memory.
Hours later, any process that invokes the agent with the same thread_id and the person's answer
continues from that exact point.

The checkpointer makes and migrates its own tables (checkpoints, checkpoint_writes, checkpoint_blobs,
checkpoint_migrations) with `setup()`. They belong to LangGraph, so they are not in our Alembic
migrations; init_db() calls setup() after our own migrations.
"""

from __future__ import annotations

import threading

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from app.config import settings

_lock = threading.Lock()
_pool: ConnectionPool | None = None


def _dsn() -> str:
    return settings.database_url.replace("postgresql+psycopg://", "postgresql://", 1)


def checkpointer() -> PostgresSaver:
    """One connection pool per process, shared by every agent run in it."""
    global _pool
    with _lock:
        if _pool is None:
            _pool = ConnectionPool(conninfo=_dsn(), min_size=1, max_size=settings.db_checkpoint_pool_size, open=True,
                                   kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
    return PostgresSaver(_pool)


def setup() -> None:
    """Create or update LangGraph's checkpoint tables (safe to run every start)."""
    with psycopg.connect(_dsn(), autocommit=True, prepare_threshold=0, row_factory=dict_row) as conn:
        PostgresSaver(conn).setup()
