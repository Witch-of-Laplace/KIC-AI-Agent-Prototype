"""저장소 선택: DATABASE_URL이 있으면 Postgres, 없으면 로컬 JSON + MemorySaver (#24).

psycopg·langgraph-checkpoint-postgres는 `.[db]` extra이므로 DATABASE_URL이 있을 때만 import한다.
"""

from __future__ import annotations

import os
from pathlib import Path

from kic_proxy_agent.tools.memory import LocalJsonMemoryStore, MemoryStore


def make_memory_store(*, base_dir: Path | None = None, dsn: str | None = None) -> MemoryStore:
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None:
        return LocalJsonMemoryStore(base_dir=base_dir)
    from kic_proxy_agent.db.postgres_store import PostgresMemoryStore

    return PostgresMemoryStore(dsn)


def make_checkpointer(*, dsn: str | None = None):
    """중간에 끊겨도 같은 thread_id로 재개할 수 있는 체크포인터를 만든다."""
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None:
        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver()
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg import Connection
    from psycopg.rows import dict_row

    conn = Connection.connect(dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row)
    saver = PostgresSaver(conn)
    saver.setup()
    return saver
