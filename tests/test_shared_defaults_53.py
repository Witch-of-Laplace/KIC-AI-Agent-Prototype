"""#53 공동 파일 기본값: meeting_date 연도 파싱·engagement_flag 승계·management_rec None."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.engine import approval as ap
from kic_proxy_agent.engine.baselines import predict_b0
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph, meeting_year
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    HumanAction,
    HumanDecision,
    MeetingBundle,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SAMPLE_REGISTRY, SampleSecProvider


@pytest.mark.parametrize(
    ("date", "year"),
    [("2026-05-14", 2026), ("[DATE]", 0), ("", 0), ("20x6-01-01", 0), ("99", 0)],
)
def test_meeting_year_safe_default(date: str, year: int) -> None:
    assert meeting_year(date) == year


def test_human_decision_engagement_flag_defaults_to_none() -> None:
    dec = HumanDecision(agenda_id="AG-01", reviewer="r", action=HumanAction.APPROVE)
    assert dec.engagement_flag is None


def test_agenda_management_rec_defaults_to_none() -> None:
    a = AgendaItem(agenda_id="X", proposal_number="6", title="t", agenda_type=AgendaType.OTHER)
    assert a.management_rec is None
    m = MeetingBundle.model_construct(meeting_id="M", agendas=[a])
    assert predict_b0([m])[0].vote is None  # None을 FOR로 보지 않는다


def _run(tmp_path: Path, meeting_date: str, decide) -> dict:
    raw = json.loads(Path(SAMPLE_REGISTRY["acorp"]).read_text(encoding="utf-8"))
    raw["meeting_date"] = meeting_date
    path = tmp_path / "meeting.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    memory = LocalJsonMemoryStore(base_dir=tmp_path / "mem")
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
    )
    cfg = {"configurable": {"thread_id": "t53"}}
    state = graph.invoke({"meeting_ref": str(path), "user_goal": "테스트"}, config=cfg)
    decisions = [decide(aid).model_dump() for aid in state["agenda_results"]]
    return graph.invoke(Command(resume=decisions), config=cfg)


def _approve(aid: str, **kw) -> HumanDecision:
    return HumanDecision(
        agenda_id=aid,
        reviewer="담당자",
        action=HumanAction.APPROVE,
        rationale="원문 확인 완료",
        **kw,
    )


@pytest.mark.parametrize("date", ["[DATE]", ""])
def test_block13_masked_or_empty_meeting_date(tmp_path: Path, date: str) -> None:
    state = _run(tmp_path, date, _approve)
    assert state["deliverable"].saved_precedent_ids
    assert all(p.startswith("PREC-0-") for p in state["deliverable"].saved_precedent_ids)


def test_engagement_flag_none_inherits_selected_draft(tmp_path: Path) -> None:
    state = _run(tmp_path, "2026-05-14", _approve)
    rows = {r.agenda_id: r for r in state["deliverable"].voting_instructions}
    drafts = {aid: r.selected_draft for aid, r in state["agenda_results"].items()}
    assert any(d.engagement_flag for d in drafts.values())  # A사 AG-03: 찬성 + 관여
    for aid, row in rows.items():
        assert row.engagement_flag is drafts[aid].engagement_flag


def test_engagement_flag_explicit_false_and_vote_override(tmp_path: Path) -> None:
    res = _run(tmp_path, "2026-05-14", _approve)["agenda_results"]
    aid = next(a for a, r in res.items() if r.selected_draft.engagement_flag)
    r = res[aid]
    assert ap.final_engagement_flag(r, _approve(aid, engagement_flag=False)) is False
    assert ap.final_engagement_flag(r, _approve(aid)) is True
    # 반대로 수정하면서 관여를 따로 정하지 않으면 찬성 전용 플래그를 승계하지 않는다
    against = _approve(aid, final_vote=VoteChoice.AGAINST)
    assert ap.final_engagement_flag(r, against) is False
