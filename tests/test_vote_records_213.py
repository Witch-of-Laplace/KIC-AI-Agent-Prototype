"""#213 승인한 결정 → N-PX 형식 행사 기록 (추가 전용) + N-PX XML 왕복."""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.db.vote_records import (
    LocalJsonVoteRecordStore,
    build_vote_records,
    cusip_for,
    latest_records,
    render_npx_xml,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.kic_filings import parse_npx_vote_table
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaType,
    HoldingRecord,
    HumanAction,
    HumanDecision,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

F, A = VoteChoice.FOR, VoteChoice.AGAINST
VOTES = {"AG-01": F, "AG-02": A, "AG-03": F, "AG-04": VoteChoice.ABSTAIN}


def _approve(tmp_path: Path):
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )
    cfg = {"configurable": {"thread_id": "test-vote-records"}}
    graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=aid,
            reviewer="담당자",
            action=HumanAction.OVERRIDE,
            final_vote=vote,
            rationale=f"{aid} 원문 확인 완료",
        ).model_dump()
        for aid, vote in VOTES.items()
    ]
    return graph, cfg, graph.invoke(Command(resume=decisions), config=cfg)


@pytest.fixture
def approved(tmp_path: Path) -> dict:
    return _approve(tmp_path)[2]


def _records(state: dict, holdings=None):
    return build_vote_records(
        state["meeting"], state["deliverable"], state["human_decisions"], holdings=holdings
    )


def test_one_record_per_agenda_with_reason_and_evidence(approved: dict) -> None:
    meeting = approved["meeting"]
    recs = _records(approved)
    assert [r.agenda_id for r in recs] == [a.agenda_id for a in meeting.agendas]
    by_id = {r.agenda_id: r for r in recs}
    assert by_id["AG-02"].how_voted == "AGAINST" and by_id["AG-04"].how_voted == "ABSTAIN"
    for r, a in zip(recs, meeting.agendas, strict=True):
        assert r.rationale == f"{a.agenda_id} 원문 확인 완료" and r.reviewer == "담당자"
        assert r.decided_at == approved["human_decisions"][a.agenda_id].decided_at
        assert r.evidence and all(" | " in e for e in r.evidence)  # doc_id | section
        assert r.management_recommendation == (
            a.management_rec.value.upper() if a.management_rec else None
        )
        assert r.shares_voted is None  # 13F에는 주식 수가 없다 — 만들지 않는다
    assert recs[0].cusip is None  # 보유 종목 연결이 없으면 빈 칸


def test_cusip_only_from_13f_when_unique(approved: dict) -> None:
    cik = approved["meeting"].cik
    h = {
        "issuer_name": "A",
        "value_usd_thousands": 1,
        "weight_bps": 1,
        "report_period": "2025-03-31",
    }
    one = [HoldingRecord(cusip="037833100", cik=cik, **h)]
    assert _records(approved, one)[0].cusip == "037833100"
    two = [*one, HoldingRecord(cusip="037833209", cik=cik, **h)]
    assert cusip_for(cik, two) is None  # 둘 이상이면 고르지 않는다


def test_store_is_append_only(approved: dict, tmp_path: Path) -> None:
    store = LocalJsonVoteRecordStore(tmp_path)
    recs = _records(approved)
    assert store.append(recs) == len(recs)
    assert store.append(_records(approved)) == 0  # 같은 결정 다시 저장 → 그대로
    changed = recs[1].model_copy(update={"how_voted": "FOR", "rationale": "재검토 후 찬성"})
    assert store.append([changed]) == 1  # 바뀐 결정은 새 줄, 옛 줄은 남는다
    rows = store.list_records(approved["meeting"].meeting_id)
    assert len(rows) == len(recs) + 1 and rows[1].how_voted == "AGAINST"
    assert {r.agenda_id: r.how_voted for r in latest_records(rows)}["AG-02"] == "FOR"
    assert store.list_records("other-meeting") == []


def test_npx_xml_round_trips_through_kic_parser(approved: dict) -> None:
    recs = _records(approved)
    xml = render_npx_xml(recs).encode("utf-8")
    report = parse_npx_vote_table(xml, accession_number="draft", filing_year=2026)
    assert report.skipped == [] and len(report.records) == len(recs)
    types = {a.agenda_id: a.agenda_type for a in approved["meeting"].agendas}
    for got, want in zip(report.records, recs, strict=True):
        assert got.issuer_name == want.issuer_name and got.meeting_date == want.meeting_date
        assert got.proposal_desc == want.vote_description
        assert got.kic_vote.value.upper() == want.how_voted
        assert (got.management_rec.value.upper() if got.management_rec else None) == (
            want.management_recommendation
        )
        t = types[want.agenda_id]
        known = t in (
            AgendaType.SAY_ON_PAY,
            AgendaType.DIRECTOR_ELECTION,
            AgendaType.AUDITOR_RATIFICATION,
        )
        assert got.agenda_type == (
            t if known or t == AgendaType.SHAREHOLDER_PROPOSAL else AgendaType.OTHER
        )


def test_review_edge_cases(approved: dict, tmp_path: Path) -> None:
    recs = _records(approved)
    odd = recs[0].model_copy(update={"meeting_date": "", "vote_description": "bad\x0bchar & <x>"})
    report = parse_npx_vote_table(
        render_npx_xml([odd, *recs[1:]]).encode(), accession_number="d", filing_year=2026
    )  # 주총일 없음 → 그 행만 파서가 건너뜀, 제어문자는 지워져 XML이 깨지지 않음
    assert len(report.records) == len(recs) - 1 and len(report.skipped) == 1
    newer = recs[1].model_copy(update={"how_voted": "FOR", "decided_at": "2999-01-01T00:00:00"})
    older = recs[1].model_copy(update={"decided_at": "2000-01-01T00:00:00"})
    assert latest_records([newer, older])[0].how_voted == "FOR"  # 저장 순서가 아니라 결정 시각
    store = LocalJsonVoteRecordStore(tmp_path)
    store.append(recs[:1])
    with store.path.open("a", encoding="utf-8") as f:
        f.write('{"issuer_name": "cut')  # 쓰다 끊긴 줄
    assert store.append(recs) == len(recs) - 1 and len(store.list_records()) == len(recs)
