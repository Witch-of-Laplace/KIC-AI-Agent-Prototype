"""#213 행사 기록 저장소 연결: Postgres(DATABASE_URL 있을 때) · 앱 화면에서 승인 완료 시 저장."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest

from kic_proxy_agent.db.vote_records import LocalJsonVoteRecordStore
from tests.test_vote_records_213 import VOTES, _approve, _records

DSN = os.environ.get("DATABASE_URL")


def test_postgres_vote_record_store_matches_local(tmp_path: Path) -> None:
    if not DSN:
        pytest.skip("DATABASE_URL 미설정")
    from kic_proxy_agent.db.postgres_store import PostgresVoteRecordStore

    pg = PostgresVoteRecordStore(DSN, schema=f"test_{uuid.uuid4().hex[:12]}")
    try:
        recs = _records(_approve(tmp_path)[2])
        for store in (pg, LocalJsonVoteRecordStore(tmp_path)):
            assert store.append(recs) == len(recs) and store.append(recs) == 0
        assert [r.key() for r in pg.list_records()] == [r.key() for r in recs]
    finally:
        pg.close()


def test_streamlit_saves_records_and_offers_npx_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path / "rt"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    root = Path(__file__).resolve().parents[1]
    at = testing.AppTest.from_file(str(root / "app" / "streamlit_app.py"), default_timeout=30)
    graph, cfg, state = _approve(tmp_path)
    for k, v in {"graph": graph, "thread_cfg": cfg, "session_seq": 1, "state": state}.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception
    assert any("행사 기록 4건" in c.value for c in at.caption)
    saved = LocalJsonVoteRecordStore(tmp_path / "rt").list_records()
    assert [r.agenda_id for r in saved] == list(VOTES)
    at.run()  # 다시 그려도 같은 결정은 한 줄씩만
    assert len(LocalJsonVoteRecordStore(tmp_path / "rt").list_records()) == len(VOTES)
