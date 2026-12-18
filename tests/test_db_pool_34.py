"""#34 Postgres 저장소가 연결 하나를 붙잡지 않고 호출마다 풀에서 빌리는지 (DB 없이 가짜 풀로)."""

from __future__ import annotations

from contextlib import contextmanager

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from kic_proxy_agent.db import postgres_store
from kic_proxy_agent.schemas import AgendaType


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn, self.description, self.rowcount = conn, None, 1

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        pass

    def execute(self, query, params=()) -> None:
        self.conn.queries.append(str(query))
        self.description = ["x"] if "SELECT" in str(query) else None

    def fetchall(self):
        return [("say_on_pay",)]


class _Conn:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def execute(self, query, params=()):
        self.queries.append(str(query))

    def cursor(self) -> _Cursor:
        return _Cursor(self)


class _Pool:
    """연결을 빌릴 때마다 새 연결을 준다 (끊긴 연결을 버리고 새로 맺는 풀처럼)."""

    def __init__(self, fail_setup: bool = False) -> None:
        self.borrowed: list[_Conn] = []
        self.closed = False
        self.fail_setup = fail_setup

    @contextmanager
    def connection(self):
        if self.fail_setup:
            raise postgres_store.psycopg.OperationalError("SSL connection has been closed")
        conn = _Conn()
        self.borrowed.append(conn)
        yield conn

    def close(self) -> None:
        self.closed = True


def _patch_pool(monkeypatch: pytest.MonkeyPatch, pool: _Pool) -> list[dict]:
    calls: list[dict] = []

    def fake_make_pool(dsn: str, **kw):
        calls.append(kw)
        return pool

    monkeypatch.setattr(postgres_store, "make_pool", fake_make_pool)
    return calls


@pytest.mark.parametrize(
    "cls", ["PostgresMemoryStore", "PostgresRunStore", "PostgresVoteRecordStore"]
)
def test_each_call_borrows_a_fresh_connection(monkeypatch: pytest.MonkeyPatch, cls: str) -> None:
    pool = _Pool()
    calls = _patch_pool(monkeypatch, pool)
    store = getattr(postgres_store, cls)("postgresql://fake/none", schema="s1")
    assert callable(calls[0]["configure"])  # 새 연결마다 search_path를 맞춘다
    assert any("CREATE SCHEMA" in q for q in pool.borrowed[0].queries)
    if cls == "PostgresMemoryStore":
        assert store.get_escalated_agenda_types() == {AgendaType.SAY_ON_PAY}
        store.get_escalated_agenda_types()
    elif cls == "PostgresRunStore":
        store._exec("SELECT 1")
        store._exec("SELECT 1")
    else:
        store.append([])
        store.append([])
    assert len(pool.borrowed) == 3  # 준비 1번 + 호출 2번: 같은 연결을 붙잡지 않는다
    store.close()
    assert pool.closed


def test_setup_failure_closes_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    pool = _Pool(fail_setup=True)
    _patch_pool(monkeypatch, pool)
    with pytest.raises(postgres_store.psycopg.OperationalError):
        postgres_store.PostgresRunStore("postgresql://fake/none")
    assert pool.closed


def test_make_pool_options(monkeypatch: pytest.MonkeyPatch) -> None:
    """실제 psycopg_pool 인자: 빌려 줄 때 연결 확인, 쉬는 동안 연결 0개, 연결 시간 상한."""
    import psycopg_pool

    from kic_proxy_agent.db.pool import make_pool

    seen: dict = {}
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", _record(seen))
    make_pool("postgresql://fake/none")
    assert seen["check"] is psycopg_pool.ConnectionPool.check_connection
    assert seen["min_size"] == 0 and seen["max_size"] == 5 and seen["max_idle"] == 60
    assert seen["kwargs"] == {"autocommit": True, "prepare_threshold": None, "connect_timeout": 10}


def _record(seen: dict):
    real = __import__("psycopg_pool").ConnectionPool

    class _Fake:
        check_connection = real.check_connection

        def __init__(self, dsn: str, **kw) -> None:
            seen.update(kw)

    return _Fake


def test_app_shows_korean_error_and_closes_opened_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """화면: 저장소 하나라도 못 열면 먼저 연 것은 닫고, 추적 정보 없이 한국어 안내만 띄운다."""
    testing = pytest.importorskip("streamlit.testing.v1")
    from pathlib import Path

    from kic_proxy_agent import db

    class _Store:
        closed = False

        def close(self) -> None:
            self.closed = True

    store = _Store()
    monkeypatch.setattr(db, "make_memory_store", lambda **kw: store)

    def broken_checkpointer(**kw):
        raise postgres_store.psycopg.OperationalError("SSL connection has been closed")

    monkeypatch.setattr(db, "make_checkpointer", broken_checkpointer)
    app = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")
    at = testing.AppTest.from_file(app, default_timeout=60).run()
    assert not at.exception
    assert [e.value for e in at.error] == [
        "저장소(DB)에 연결하지 못했습니다. 잠시 뒤 새로고침해 주세요."
    ]
    assert store.closed
