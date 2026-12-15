"""MemoryStore 구현 동등성(Local JSON vs Postgres) + PostgresSaver 중단 후 재개 (#24).

Postgres 테스트는 DATABASE_URL이 없으면 건너뛴다. 테스트마다 별도 스키마를 만들고 지운다.
"""

from __future__ import annotations

import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer, make_memory_store
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaType,
    AuditLogEntry,
    HumanAction,
    HumanDecision,
    LessonMemory,
    Precedent,
    PrecedentStatus,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

DSN = os.environ.get("DATABASE_URL")
SAY = AgendaType.SAY_ON_PAY


@pytest.fixture
def pg_store():
    if not DSN:
        pytest.skip("DATABASE_URL 미설정")
    from kic_proxy_agent.db.postgres_store import PostgresMemoryStore

    schema = f"test_{uuid.uuid4().hex[:12]}"
    store = PostgresMemoryStore(DSN, schema=schema)
    yield store
    store._conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
    store.close()


@pytest.fixture(params=["local", "postgres"])
def store(request, tmp_path: Path):
    if request.param == "local":
        return LocalJsonMemoryStore(base_dir=tmp_path)
    return request.getfixturevalue("pg_store")


def _prec(pid: str, cik: str, year: int, status=PrecedentStatus.CONFIRMED, rationale="r"):
    return Precedent(
        precedent_id=pid,
        company_cik=cik,
        company_name=cik,
        year=year,
        agenda_type=SAY,
        vote=VoteChoice.AGAINST,
        status=status,
        rationale=rationale,
    )


def _ids(items) -> list[str]:
    return [getattr(x, "precedent_id", None) or x.lesson_id for x in items]


def test_precedents_seed_save_query_transition(store) -> None:
    store.seed_precedents([_prec("P1", "A", 2024), _prec("P2", "B", 2025)])
    store.seed_precedents([_prec("P1", "A", 2024, rationale="덮어쓰면 안 됨")])
    store.save_precedent(_prec("P3", "A", 2025, status=PrecedentStatus.CANDIDATE))

    assert _ids(store.query_precedents(None, SAY)) == ["P2", "P1"]
    assert store.query_precedents("A", SAY)[0].rationale == "r"
    assert _ids(store.query_precedents("A", SAY, only_confirmed=False)) == ["P3", "P1"]
    assert store.query_precedents(None, AgendaType.DIRECTOR_ELECTION) == []

    assert store.transition_precedent_status("P3", PrecedentStatus.CONFIRMED) is True
    assert store.transition_precedent_status("NOPE", PrecedentStatus.CONFIRMED) is False
    store.save_precedent(_prec("P2", "B", 2025, status=PrecedentStatus.EXCLUDED))
    got = store.query_precedents(None, SAY)
    assert _ids(got) == ["P3", "P1"]
    assert got[0].status == PrecedentStatus.CONFIRMED


def test_lessons_and_escalation(store) -> None:
    for lid in ["L1", "L2"]:
        store.save_lesson(
            LessonMemory(lesson_id=lid, agenda_type=SAY, trigger="auditor_failure", lesson_text=lid)
        )
    assert _ids(store.query_lessons(SAY)) == ["L1", "L2"]
    assert store.query_lessons(SAY, only_confirmed=True) == []
    assert store.confirm_lesson("L2") is True
    assert store.confirm_lesson("NOPE") is False
    confirmed = store.query_lessons(SAY, only_confirmed=True)
    assert _ids(confirmed) == ["L2"] and confirmed[0].confirmed_by_human

    assert store.get_escalated_agenda_types() == set()
    store.escalate_agenda_type(SAY)
    store.escalate_agenda_type(SAY)
    assert store.get_escalated_agenda_types() == {SAY}


def test_audit_logs_filter_order_and_threads(store) -> None:
    def write(i: int) -> None:
        store.append_audit_log(
            AuditLogEntry(meeting_id=f"M{i % 2}", block="B", event="e", detail={"i": i})
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(write, range(20)))
    assert len(store.list_audit_logs()) == 20
    m0 = store.list_audit_logs("M0")
    assert len(m0) == 10 and all(e.meeting_id == "M0" for e in m0)
    from kic_proxy_agent.engine.audit_chain import verify_chain

    # 병렬로 써도 해시 체인이 갈라지지 않고, JSONB 숫자 왕복(1e20 → int) 뒤에도 같은 해시 (#190)
    store.append_audit_log(
        AuditLogEntry(meeting_id="F", block="B", event="f", detail={"x": 1e20, "y": 1.0})
    )
    assert verify_chain(store.list_audit_logs()).ok


def test_factories_fall_back_without_database_url(monkeypatch, tmp_path: Path) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(make_memory_store(base_dir=tmp_path), LocalJsonMemoryStore)
    assert isinstance(make_checkpointer(), MemorySaver)


def _graph(memory, checkpointer):
    return build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
        checkpointer=checkpointer,
    )


def test_resume_from_postgres_checkpoint_after_restart(pg_store) -> None:
    cfg = {"configurable": {"thread_id": f"resume-{uuid.uuid4().hex}"}}
    saver1 = make_checkpointer(dsn=DSN)
    graph1 = _graph(pg_store, saver1)
    graph1.invoke({"meeting_ref": "acorp", "user_goal": "A사 반대 후보"}, config=cfg)
    assert graph1.get_state(cfg).next == ("human_approval",)
    saver1.conn.close()  # 프로세스 종료 흉내: 메모리에 남은 상태 없음

    memory2 = type(pg_store)(DSN, schema=pg_store.schema)  # 새 연결
    saver2 = make_checkpointer(dsn=DSN)
    graph2 = _graph(memory2, saver2)
    snapshot = graph2.get_state(cfg)
    assert snapshot.next == ("human_approval",)
    pending = snapshot.tasks[0].interrupts[0].value["pending_agendas"]
    decisions = [
        HumanDecision(
            agenda_id=a["agenda_id"],
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            rationale="재개 후 승인",
        ).model_dump()
        for a in pending
    ]
    final = graph2.invoke(Command(resume=decisions), config=cfg)

    assert graph2.get_state(cfg).next == ()
    assert len(final["deliverable"].voting_instructions) == len(pending)
    events = [e.event for e in memory2.list_audit_logs()]
    assert events[0] == "ingested" and events[-1] == "deliverable_generated"
    saver2.conn.close()
    memory2.close()
