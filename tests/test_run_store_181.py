"""#181 실행 기록·이어서 승인: 로컬(JSON + 파일 체크포인터)과 Postgres(DATABASE_URL 있을 때)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer, make_run_store
from kic_proxy_agent.db.runs import (
    LocalJsonRunStore,
    RunRecord,
    record_progress,
    resume_state,
    run_config,
    start_run,
    thread_id_for,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

DSN = os.environ.get("DATABASE_URL")


def _graph(memory, saver):
    return build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
        checkpointer=saver,
    )


def _approve(agenda_id: str) -> list[dict]:
    return [
        HumanDecision(
            agenda_id=agenda_id,
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            rationale="재개 후 승인",
        ).model_dump()
    ]


def test_thread_id_is_fixed_per_meeting_and_run() -> None:
    assert thread_id_for("acorp", 2) == "meeting:acorp:2"


def test_status_follows_progress() -> None:
    r = RunRecord(thread_id="t", meeting_ref="acorp", run_seq=1, agenda_total=3)
    assert r.status == "미검토"
    assert r.model_copy(update={"decided": 2}).status == "진행 중"
    assert r.model_copy(update={"decided": 2}).progress == "2/3"
    assert r.model_copy(update={"decided": 3, "finished": True}).status == "완료"


def test_local_run_store_round_trip_and_seq(tmp_path: Path) -> None:
    store = LocalJsonRunStore(base_dir=tmp_path)
    assert store.next_run_seq("acorp") == 1
    store.save_run(RunRecord(thread_id="meeting:acorp:1", meeting_ref="acorp", run_seq=1))
    store.save_run(RunRecord(thread_id="meeting:bcorp:1", meeting_ref="bcorp", run_seq=1))
    assert store.next_run_seq("acorp") == 2
    again = LocalJsonRunStore(base_dir=tmp_path)  # 새 프로세스 흉내
    assert {r.thread_id for r in again.list_runs()} == {"meeting:acorp:1", "meeting:bcorp:1"}
    assert again.get_run("meeting:acorp:1").meeting_ref == "acorp"
    assert again.get_run("없음") is None


def test_make_run_store_without_database_url_is_local(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(make_run_store(base_dir=tmp_path), LocalJsonRunStore)


def test_resume_approval_after_restart_without_database(monkeypatch, tmp_path: Path) -> None:
    """DB 없이: 분석 → 1건 승인 → 프로세스 재시작 → 진행 중 1/n → 나머지 승인 → 완료."""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ck = tmp_path / "checkpoints.pkl"
    memory = LocalJsonMemoryStore(base_dir=tmp_path / "memory")
    runs = LocalJsonRunStore(base_dir=tmp_path)
    graph1 = _graph(memory, make_checkpointer(path=ck))
    record, state = start_run(
        graph1, runs, meeting_ref="acorp", user_goal="A사 반대 후보", rules_version="t"
    )
    assert record.thread_id == "meeting:acorp:1"
    assert record.status == "미검토" and record.agenda_total == len(state["agenda_results"])
    assert record.company_name == state["meeting"].company_name
    assert sum(record.tier_counts.values()) == record.agenda_total
    first = min(state["agenda_results"])
    state = graph1.invoke(Command(resume=_approve(first)), config=run_config(record.thread_id))
    record = record_progress(runs, record, state)
    assert record.status == "진행 중" and record.decided == 1
    del graph1  # 프로세스 종료 흉내: 메모리에 남은 그래프·세이버 없음

    runs2 = LocalJsonRunStore(base_dir=tmp_path)
    graph2 = _graph(LocalJsonMemoryStore(base_dir=tmp_path / "memory"), make_checkpointer(path=ck))
    saved = runs2.get_run("meeting:acorp:1")
    assert saved.progress == f"1/{record.agenda_total}"
    restored = resume_state(graph2, saved)
    assert set(restored["human_decisions"]) == {first}
    cfg = run_config(saved.thread_id)
    for agenda_id in sorted(set(restored["agenda_results"]) - {first}):
        restored = graph2.invoke(Command(resume=_approve(agenda_id)), config=cfg)
    done = record_progress(runs2, saved, restored)
    assert done.status == "완료" and restored["deliverable"] is not None
    assert graph2.get_state(cfg).next == ()
    assert runs2.next_run_seq("acorp") == 2  # 다시 분석하면 새 thread


def test_failed_run_is_recorded_with_reason(tmp_path: Path) -> None:
    class Boom:
        def invoke(self, *_a, **_k):
            raise RuntimeError("수집 실패")

    runs = LocalJsonRunStore(base_dir=tmp_path)
    with pytest.raises(RuntimeError):
        start_run(Boom(), runs, meeting_ref="zzz", user_goal="g")
    assert runs.get_run("meeting:zzz:1").error == "RuntimeError: 수집 실패"


def test_postgres_run_store_matches_local(tmp_path: Path) -> None:
    if not DSN:
        pytest.skip("DATABASE_URL 미설정")
    from kic_proxy_agent.db.postgres_store import PostgresRunStore

    schema = f"test_{uuid.uuid4().hex[:12]}"
    pg = PostgresRunStore(DSN, schema=schema)
    try:
        for store in (pg, LocalJsonRunStore(base_dir=tmp_path)):
            store.save_run(RunRecord(thread_id="meeting:acorp:1", meeting_ref="acorp", run_seq=1))
            store.save_run(
                RunRecord(thread_id="meeting:acorp:1", meeting_ref="acorp", run_seq=1, decided=1)
            )
            assert store.get_run("meeting:acorp:1").decided == 1
            assert store.next_run_seq("acorp") == 2
            assert len(store.list_runs()) == 1
    finally:
        pg._conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        pg.close()


def test_interrupted_run_is_not_offered_for_resume(tmp_path: Path) -> None:
    runs = LocalJsonRunStore(base_dir=tmp_path)
    rec = runs.reserve_run("acorp")
    assert rec.thread_id == "meeting:acorp:1" and runs.reserve_run("acorp").run_seq == 2
    assert all(r.agenda_total == 0 for r in runs.list_runs())  # 화면 목록에서는 빠진다
