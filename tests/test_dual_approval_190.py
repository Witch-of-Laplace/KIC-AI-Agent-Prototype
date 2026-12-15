"""2인 결재 (#190): 정책이 켜지면 Tier 1 승인·수정은 작성자와 다른 2차 승인자가 필요하다."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.db.vote_records import build_vote_records
from kic_proxy_agent.engine import approval as ap
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, PrecedentStatus, Tier
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

T1, T2 = Tier.TIER_1, Tier.TIER_2


@pytest.mark.parametrize("raw,on", [("1", True), ("true", True), ("", False), ("0", False)])
def test_policy_flag(raw: str, on: bool) -> None:
    assert ap.dual_approval_enabled(raw) is on


def test_second_approver_rules() -> None:
    v = ap.validate_second_approver
    assert v("김", None, T2, "approve", enabled=True) is None  # Tier 2는 필요 없음
    assert v("김", None, T1, "approve", enabled=False) is None  # 정책 꺼짐
    assert v("김", None, T1, "request_reinvestigation", enabled=True) is None  # 결정 아님
    assert v("김", " 박  승호 ", T1, "override", enabled=True) == "박 승호"
    with pytest.raises(ap.ApprovalError):
        v("김", "", T1, "approve", enabled=True)
    with pytest.raises(ap.ApprovalError):
        v("김 영건", "김  영건", T1, "approve", enabled=True)  # 본인 2차 승인 금지


def _run(
    tmp_path: Path,
    second: str | None,
    *,
    action: HumanAction = HumanAction.APPROVE,
    tier: Tier = T1,
    confirm_lessons: bool = False,
) -> tuple[dict, LocalJsonMemoryStore]:
    memory = LocalJsonMemoryStore(base_dir=tmp_path)
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
    )
    cfg = {"configurable": {"thread_id": "dual"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=a.agenda_id,
            reviewer="작성자",
            action=action,
            final_tier=tier,
            rationale="원문 확인 완료",
            second_reviewer=second,
            confirm_lessons=confirm_lessons,
        ).model_dump()
        for a in state["meeting"].agendas
    ]
    return graph.invoke(Command(resume=decisions), config=cfg), memory


def _new_precedents(memory: LocalJsonMemoryStore) -> list:
    return [p for p in memory._load_precedents() if "-AG-" in p.precedent_id]


def test_tier1_without_second_approver_stays_candidate(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(ap.DUAL_APPROVAL_ENV, "1")
    out, memory = _run(tmp_path, None)
    precs = _new_precedents(memory)
    assert out["deliverable"].voting_instructions
    assert precs and all(p.status == PrecedentStatus.CANDIDATE for p in precs)


def test_tier1_with_second_approver_is_confirmed_and_recorded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(ap.DUAL_APPROVAL_ENV, "1")
    out, memory = _run(tmp_path, "승인자")
    rows = out["deliverable"].voting_instructions
    assert {r.second_reviewer for r in rows} == {"승인자"}
    assert "2차 승인 승인자" in out["deliverable"].executive_summary_md
    recs = build_vote_records(out["meeting"], out["deliverable"])
    assert {r.second_reviewer for r in recs} == {"승인자"}
    precs = _new_precedents(memory)
    assert precs and all(p.status == PrecedentStatus.CONFIRMED for p in precs)


def test_vote_record_key_unchanged_without_second_reviewer(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(ap.DUAL_APPROVAL_ENV, raising=False)
    out, _ = _run(tmp_path, None)
    rec = build_vote_records(out["meeting"], out["deliverable"])[0]
    legacy = rec.model_dump(mode="json", exclude={"recorded_at", "second_reviewer"})
    assert rec.key() == hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()


def test_lowering_tier_does_not_bypass_second_approval(tmp_path: Path, monkeypatch) -> None:
    # Agent가 Tier 1로 정한 안건을 작성자가 Tier 3으로 내려도 2차 승인 없이는 확정되지 않는다
    monkeypatch.setenv(ap.DUAL_APPROVAL_ENV, "1")
    out, memory = _run(tmp_path, None, action=HumanAction.OVERRIDE, tier=Tier.TIER_3)
    t1_agendas = {a for a, r in out["agenda_results"].items() if r.final_tier == T1}
    assert t1_agendas  # A사 샘플에는 Agent Tier 1 안건이 있다
    status = {p.precedent_id.rsplit("-", 2)[-2] + "-" + p.precedent_id.rsplit("-", 1)[-1]: p.status
              for p in _new_precedents(memory)}  # fmt: skip
    assert all(status[a] == PrecedentStatus.CANDIDATE for a in t1_agendas)
    meeting = out["meeting"]
    for ag in meeting.agendas:
        if ag.agenda_id not in t1_agendas:
            continue
        ovr = [
            ls
            for ls in memory.query_lessons(ag.agenda_type, only_confirmed=False)
            if ls.lesson_id == f"LES-OVR-{meeting.ticker}-{ag.agenda_id}"
        ]
        assert ovr and not ovr[0].confirmed_by_human
    assert "2차 승인 없음" in out["deliverable"].executive_summary_md


def test_confirm_lessons_needs_second_approval(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv(ap.DUAL_APPROVAL_ENV, "1")
    out, _ = _run(tmp_path, None, confirm_lessons=True)
    assert not out["deliverable"].confirmed_lesson_ids


def test_self_or_blank_second_reviewer_is_not_recorded() -> None:
    dec = HumanDecision(agenda_id="A", reviewer="김 영건", action=HumanAction.APPROVE)
    assert (
        ap.recorded_second_reviewer(dec.model_copy(update={"second_reviewer": " 김  영건 "}))
        is None
    )
    assert ap.recorded_second_reviewer(dec.model_copy(update={"second_reviewer": "  "})) is None
    assert (
        ap.recorded_second_reviewer(dec.model_copy(update={"second_reviewer": " 박  승호"}))
        == "박 승호"
    )
