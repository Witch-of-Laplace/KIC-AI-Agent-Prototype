"""담당자 흐름 보조 (#35): 처리할 주총 정렬, 결재 요약 미리보기, 사유 안내 글, 숨은 체크 표시."""

import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from korean import korean
from user_flow import (
    UNSAVED_MARK,
    checked_options_line,
    hide_view_events,
    reason_placeholder,
    sort_inbox,
)


def _r(name, day, weight=0.0):
    return SimpleNamespace(name=name, meeting_date=day, holding_weight_bps=weight)


def test_inbox_upcoming_first_then_past_recent_first():
    rows = [
        _r("past_old", "2026-05-01"),
        _r("soon_b", "2026-12-20"),
        _r("none", None),
        _r("later", "2027-01-10"),
        _r("past_new", "2026-12-01"),
        _r("soon_a", "2026-12-20"),
    ]
    got = [r.name for r in sort_inbox(rows, "date", date(2026, 12, 18))]
    # 같은 날은 들어온 순서(Tier 1 건수 순)를 지킨다
    assert got == ["soon_b", "soon_a", "later", "past_new", "past_old", "none"]


def test_inbox_other_orders():
    rows = [_r("a", "2026-12-20", 1.0), _r("b", "2026-12-19", 9.0)]
    assert [r.name for r in sort_inbox(rows, "tier1", date(2026, 12, 18))] == ["a", "b"]
    assert [r.name for r in sort_inbox(rows, "weight", date(2026, 12, 18))] == ["b", "a"]


def test_reason_placeholder_first_sentence_truncated():
    assert (
        reason_placeholder("보수 구조가 양호합니다. 다른 문장.")
        == "AI 판단 참고: 보수 구조가 양호합니다."
    )
    long = reason_placeholder("가" * 200)
    assert long.endswith("…") and len(long) <= len("AI 판단 참고: ") + 81
    assert reason_placeholder("") == ""


def test_checked_options_line_marks_ai_suggestion():
    line = checked_options_line(
        {"관여 대상으로 등록": True, "교훈 반영": False}, ["관여 대상으로 등록"]
    )
    assert line.startswith("☑ 관여 대상으로 등록 (AI 제안)") and "교훈" not in line
    assert checked_options_line({"관여 대상으로 등록": False}) == ""


def test_view_events_hidden_by_default():
    logs = [SimpleNamespace(event="adopt"), SimpleNamespace(event="approve")]
    assert [e.event for e in hide_view_events(logs, False)] == ["approve"]
    assert len(hide_view_events(logs, True)) == 2


def test_vote_label_without_english_duplicate():
    assert korean("우려가 커 반대(AGAINST) 권고.") == "우려가 커 반대 권고."
    assert korean("양호해 찬성 (FOR)을 권고") == "양호해 찬성을 권고"
    assert korean("Board makes no recommendation (FOR)") == "Board makes no recommendation (FOR)"


def test_preview_marks_unsaved_agendas(tmp_path):
    from user_flow import PREVIEW_HEAD, preview_summary_md

    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.schemas import HumanAction, HumanDecision
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
    from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )
    cfg = {"configurable": {"thread_id": "t-preview"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    first = min(state["agenda_results"])
    saved = HumanDecision(
        agenda_id=first, reviewer="담당자", action=HumanAction.APPROVE, rationale="원문 확인 완료"
    )
    md = preview_summary_md({**state, "human_decisions": {first: saved}})
    assert md.startswith(PREVIEW_HEAD)
    unsaved = len(state["agenda_results"]) - 1
    assert md.count(f"| {UNSAVED_MARK} |") == unsaved  # 표의 사유 칸
    assert "원문 확인 완료" in md and "결재: 담당자" in md
    assert md.count("- 결재: 아직 없음") == unsaved
