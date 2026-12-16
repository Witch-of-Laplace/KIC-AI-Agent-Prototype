"""#184 지난 결정·선례·감사 로그 보기 (읽기 전용)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from kic_proxy_agent.db.runs import LocalJsonRunStore, start_run
from kic_proxy_agent.engine.history import (
    all_precedents,
    decision_rows,
    precedent_citations,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, PrecedentStatus
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

APP = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")
DSN = os.environ.get("DATABASE_URL")


def _approved_runs(memory, tmp_path: Path):
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
        checkpointer=MemorySaver(),
    )
    runs = LocalJsonRunStore(base_dir=tmp_path)
    out = []
    for ref, who in (("acorp", "김영건"), ("bcorp", "박승호")):
        record, state = start_run(graph, runs, meeting_ref=ref, user_goal="g")
        decisions = [
            HumanDecision(
                agenda_id=a, reviewer=who, action=HumanAction.APPROVE, rationale="원문 확인 후 동의"
            ).model_dump()
            for a in state["agenda_results"]
        ]
        state = graph.invoke(Command(resume=decisions), config=record_cfg(record))
        out.append((record.with_state(state), state))
    return out


def record_cfg(record) -> dict:
    return {"configurable": {"thread_id": record.thread_id}}


def test_decisions_precedents_and_citations(tmp_path: Path) -> None:
    memory = LocalJsonMemoryStore(base_dir=tmp_path / "m")
    runs = _approved_runs(memory, tmp_path)
    companies = {r.meeting_id: r.company_name for r, _ in runs}

    rows = decision_rows(memory.list_audit_logs(), companies)
    assert {r["담당자"] for r in rows} == {"김영건", "박승호"}
    assert all(r["사유"] == "원문 확인 후 동의" for r in rows)
    assert rows[0]["담당자"] == "박승호"  # 같은 초에 저장돼도 나중 결정(B사)이 위로
    assert all(r["찬반"] == "초안 그대로" for r in rows)
    assert set(companies.values()) <= {r["회사"] for r in rows}

    every = all_precedents(memory)
    assert every and len({p.precedent_id for p in every}) == len(every)
    for status in PrecedentStatus:
        assert all(p.status == status for p in all_precedents(memory, status))

    cited = precedent_citations(runs)
    assert cited  # 샘플에서 B사 초안이 A사 선례를 인용한다
    known = {p.precedent_id for p in every}
    for pid, where in cited.items():
        assert where and all(c.agenda_id for c in where)
        assert pid in known or pid.startswith("PREC-")


def test_postgres_history_matches_local(tmp_path: Path) -> None:
    if not DSN:
        pytest.skip("DATABASE_URL 미설정")
    from kic_proxy_agent.db.postgres_store import PostgresMemoryStore

    schema = f"test_{uuid.uuid4().hex[:12]}"
    pg = PostgresMemoryStore(DSN, schema=schema)
    try:
        local = LocalJsonMemoryStore(base_dir=tmp_path / "m")
        _approved_runs(local, tmp_path / "a")
        _approved_runs(pg, tmp_path / "b")

        def strip(rows):
            return [{k: v for k, v in r.items() if k != "시각"} for r in rows]

        assert sorted(map(str, strip(decision_rows(pg.list_audit_logs())))) == sorted(
            map(str, strip(decision_rows(local.list_audit_logs())))
        )
        assert [p.precedent_id for p in all_precedents(pg)] == [
            p.precedent_id for p in all_precedents(local)
        ]
    finally:
        pg._conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
        pg.close()


def test_history_screen_shows_reviewer(monkeypatch) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_REVIEWERS", "김영건,박승호")
    at = testing.AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.sidebar.button[0].click().run()
    next(s for s in at.sidebar.selectbox if s.key == "reviewer").select("박승호").run()
    box = next(t for t in at.text_area if t.key.startswith("rat_"))
    box.input("원문 위치 확인 후 초안 동의").run()
    at.button(key="approve_" + box.key[4:]).click().run()
    at.sidebar.radio[0].set_value("history").run()
    assert not at.exception
    assert len([b for b in at.button if (b.key or "").startswith("edit_")]) == 1
    at.sidebar.radio[0].set_value("audit").run()
    assert not at.exception
    table = at.dataframe[0].value
    saved = table[table["담당자"] == "박승호"]
    assert list(saved["사유"]) == ["원문 위치 확인 후 초안 동의"]


def test_citation_button_opens_run_in_live_mode(monkeypatch) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    at = testing.AppTest.from_file(APP, default_timeout=60)
    at.run()
    for ref in ("acorp", "bcorp"):
        at.sidebar.selectbox[0].select(ref).run()
        at.sidebar.button[0].click().run()
    at.sidebar.radio[0].set_value("precedents").run()
    cite = next(b for b in at.button if (b.key or "").startswith("cite_"))
    cite.click().run()
    assert not at.exception
    # 인용한 안건 하나만 펼쳐 보여 준다 (#260)
    assert at.session_state["focus_agenda"] in at.session_state["state"]["agenda_results"]
    assert len([e for e in at.expander if "Tier " in e.label]) == 1
