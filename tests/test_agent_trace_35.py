"""안건 카드의 'Agent가 한 일'과 주총 머리 요약은 저장된 상태의 값만 한국어로 보인다 (#35)."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from agent_trace import agenda_steps, meeting_summary
from demo_cache import BUNDLED_CACHE_DIR, load_cache

from kic_proxy_agent import schemas as s
from kic_proxy_agent.db.runs import RunRecord

ENUMS = re.compile(r"missing_evidence|invalid_citation|replan_search|escalate_tier1|Auditor|Block")


def _result(**kw) -> s.AgendaAnalysisResult:
    agenda = s.AgendaItem(
        agenda_id="AG-02", proposal_number="2", title="Say on Pay", agenda_type="say_on_pay"
    )
    draft = s.VoteDraft(
        agenda_id="AG-02",
        recommended_vote=s.VoteChoice.FOR,
        confidence=0.5,
        summary="요약",
        counter_argument="반론",
    )
    base = {
        "agenda": agenda,
        "pre_tier": s.PreTierResult(
            agenda_id="AG-02",
            pre_tier=s.Tier.TIER_2,
            triggered_rule_ids=["RISK-003"],
            reasons=["전년 보수 지지율 77.9% (70~80%) -> 최소 Tier 2"],
        ),
        "plan": s.InvestigationPlan(
            agenda_id="AG-02",
            hypothesis="CEO pay rose while TSR lagged peers.",
            required_evidence=["보수 요약표"],
            planned_queries=["Summary Compensation Table CEO", "Pay Versus Performance TSR"],
            budget=s.SearchBudget(max_search_turns=2, draft_samples=3, skip_investigation=False),
            replan_reason="AG-02 근거 부족으로 재검색",
        ),
        "evidences": [
            s.EvidenceItem(doc_id=f"D{i}", section="SCT", page=1, kind="table", snippet="x")
            for i in range(3)
        ],
        "draft_samples": [draft, draft, draft],
        "had_sample_disagreement": True,
        "selected_draft": draft,
        "audit": s.AuditResult(
            passed=False,
            failure_type=s.AuditFailureType.MISSING_EVIDENCE,
            repair_action=s.RepairAction.ESCALATE_TIER1,
            confidence=0.5,
            missing_queries=["q1", "q2"],
            invalid_ids=["D9"],
        ),
        "final_tier": s.Tier.TIER_1,
        "tier_escalation_reasons": [
            "Auditor 미해결 실패(missing_evidence) -> 판단 보류 및 Tier 1 상향"
        ],
        "replan_count": 2,
        "judgment_deferred": True,
    }
    return s.AgendaAnalysisResult(**{**base, **kw})


def test_steps_follow_agent_order_in_korean() -> None:
    res = _result()
    steps = agenda_steps(res, {"AG-02": res.agenda})
    titles = [st.title for st in steps]
    assert titles == [
        "사전 등급 Tier 2",
        "조사 계획",
        "조사",
        "감사 실패: 근거 누락",
        "재계획 2회",
        "최종 등급 Tier 1 (사전 Tier 2에서 올림)",
    ]
    text = "\n".join(line for st in steps for line in [st.title, *st.lines])
    assert "걸린 기준: 전년 보수안 찬성률 70~80%" in text
    assert "검색 2회 (마지막 계획 기준)" in text
    assert "원문 근거 3건 확보" in text
    assert "찾을 근거 1가지: 보수 요약표" in text
    assert "가설: 아래 'AI가 쓴 영어 원문'에 있습니다." in text
    assert "초안 3개를 따로 써서 비교: 찬반이 갈림" in text
    assert "조치: Tier 1로 올려 담당자 확인" in text
    assert "빠진 근거 2건" in text and "잘못된 인용 1건" in text
    assert "이유: 안건 2 근거 부족으로 재검색" in text
    assert "검증 단계 미해결 실패(근거 누락) → 판단 보류 및 Tier 1 상향" in text
    assert not ENUMS.search(text)
    # 번역 없는 영어 가설·검색어는 지어 옮기지 않고 원문으로 둔다
    plan = steps[1]
    assert "CEO pay rose while TSR lagged peers." in plan.originals
    assert "Pay Versus Performance TSR" in plan.originals


def test_skipped_investigation_and_passed_audit_have_no_empty_steps() -> None:
    res = _result(
        plan=s.InvestigationPlan(
            agenda_id="AG-02",
            hypothesis="사전 Tier 3 안건으로 탐색 생략",
            budget=s.SearchBudget(max_search_turns=0, draft_samples=1, skip_investigation=True),
        ),
        evidences=[],
        draft_samples=[],
        audit=s.AuditResult(passed=True, confidence=0.93),
        final_tier=s.Tier.TIER_2,
        tier_escalation_reasons=[],
        replan_count=0,
        judgment_deferred=False,
    )
    titles = [st.title for st in agenda_steps(res, {})]
    assert titles == [
        "사전 등급 Tier 2",
        "조사 계획",
        "감사 통과",
        "최종 등급 Tier 2 (사전 등급 유지)",
    ]


def test_meeting_summary_uses_only_available_values() -> None:
    res = _result()
    state = {"agenda_results": {"AG-02": res}}
    assert meeting_summary(state) == "Agent 작업: 안건 1개 · 검색 2회 · 감사 실패 1건 → 재계획 2회"
    record = RunRecord(
        thread_id="t",
        meeting_ref="x",
        run_seq=1,
        llm_calls=7,
        input_tokens=1000,
        output_tokens=234,
        cost_usd=0.4567,
    )
    line = meeting_summary(state, record)
    assert line.endswith("LLM 호출 7회 · 토큰 1,234개 · 비용 $0.46")
    assert meeting_summary({}) == ""


@pytest.mark.parametrize("ticker", ["AMZN", "MU"])
def test_real_demo_cache_trace(ticker: str) -> None:
    state, _ = load_cache(BUNDLED_CACHE_DIR / f"real_{ticker}.json.gz")
    results = state["agenda_results"]
    agendas = {aid: r.agenda for aid, r in results.items()}
    for res in results.values():
        steps = agenda_steps(res, agendas)
        assert steps[0].title.startswith("사전 등급 Tier ")
        assert steps[-1].title.startswith(f"최종 등급 Tier {int(res.final_tier)}")
        text = "\n".join(line for st in steps for line in [st.title, *st.lines])
        assert not ENUMS.search(text), text
    line = meeting_summary(state)
    assert line.startswith(f"Agent 작업: 안건 {len(results)}개")
    replans = sum(r.replan_count for r in results.values())
    assert f"재계획 {replans}회" in line


def test_detail_page_renders_agent_trace(monkeypatch, tmp_path: Path) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("KIC_APP_LLM", "")  # 저장된 실제 분석만 보이는 배포 모드
    monkeypatch.setenv("KIC_DEMO_CACHE_DIR", str(tmp_path / "cache"))
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=120)
    at.run()
    at.button(key="open_saved:real_MU.json.gz").click().run()
    assert not at.exception
    traces = [e for e in at.expander if e.label == "Agent가 한 일"]
    assert len(traces) == len(at.session_state["state"]["agenda_results"])
    assert any(c.value.startswith("Agent 작업: 안건 ") for c in at.caption)
