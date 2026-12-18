"""저장소 선택: DATABASE_URL이 있으면 Postgres, 없으면 로컬 JSON + MemorySaver (#24).

psycopg·langgraph-checkpoint-postgres는 `.[db]` extra이므로 DATABASE_URL이 있을 때만 import한다.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from kic_proxy_agent.db.file_checkpointer import FileCheckpointSaver, checkpoint_serde
from kic_proxy_agent.db.runs import LocalJsonRunStore, RunStore
from kic_proxy_agent.db.vote_records import LocalJsonVoteRecordStore, VoteRecordStore
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore, MemoryStore


def make_memory_store(*, base_dir: Path | None = None, dsn: str | None = None) -> MemoryStore:
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None:
        return LocalJsonMemoryStore(base_dir=base_dir)
    from kic_proxy_agent.db.postgres_store import PostgresMemoryStore

    return PostgresMemoryStore(dsn)


def make_run_store(*, base_dir: Path | None = None, dsn: str | None = None) -> RunStore:
    """실행 기록 저장소 (#181): DATABASE_URL이 있으면 Postgres, 없으면 `runs.json`."""
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None:
        return LocalJsonRunStore(base_dir=base_dir)
    from kic_proxy_agent.db.postgres_store import PostgresRunStore

    return PostgresRunStore(dsn)


def make_vote_record_store(*, base_dir: Path, dsn: str | None = None) -> VoteRecordStore:
    """행사 기록 저장소 (#213): DATABASE_URL이 있으면 Postgres, 없으면 `vote_records.jsonl`."""
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None:
        return LocalJsonVoteRecordStore(base_dir)
    from kic_proxy_agent.db.postgres_store import PostgresVoteRecordStore

    return PostgresVoteRecordStore(dsn)


def close_checkpointer(saver: object) -> None:
    """체크포인터가 연 Postgres 연결 풀을 닫는다. 풀이 없는 MemorySaver는 아무것도 하지 않는다."""
    conn = getattr(saver, "conn", None)
    close = getattr(conn, "close", None)
    if callable(close):
        close()


@contextmanager
def open_checkpointer(*, dsn: str | None = None) -> Iterator[Any]:
    """CLI·테스트용: `with open_checkpointer() as saver:` 블록이 끝나면 커넥션을 닫는다.

    프로세스 수명 동안 하나를 공유하는 앱(streamlit `st.cache_resource`)은 `make_checkpointer`를 쓴다.
    """
    saver = make_checkpointer(dsn=dsn)
    try:
        yield saver
    finally:
        close_checkpointer(saver)


def make_checkpointer(*, dsn: str | None = None, path: Path | None = None):
    """중간에 끊겨도 같은 thread_id로 재개할 수 있는 체크포인터를 만든다.

    Postgres 체크포인터는 `saver.conn`에 연결 풀을 열어 둔다 (#34: 끊긴 연결은 풀이 새로 맺는다). 다 쓰면 `close_checkpointer(saver)`로 닫거나
    `open_checkpointer()` 컨텍스트 매니저를 쓴다. DB가 없고 `path`를 주면 그 파일에 저장한다.
    """
    dsn = dsn or os.environ.get("DATABASE_URL") or None
    if dsn is None and path is not None:
        return FileCheckpointSaver(path)  # #181: DB 없이도 앱을 다시 켜면 이어서 승인
    if dsn is None:
        from langgraph.checkpoint.memory import MemorySaver

        return MemorySaver(serde=checkpoint_serde())
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row

    from kic_proxy_agent.db.pool import make_pool

    pool = make_pool(dsn, prepare_threshold=0, row_factory=dict_row)
    try:
        saver = PostgresSaver(pool, serde=checkpoint_serde())
        saver.setup()
    except Exception:
        pool.close()  # setup 실패 시 열린 풀을 남기지 않는다
        raise
    return saver
