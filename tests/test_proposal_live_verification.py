"""기획서 의도 실호출·캐시·누수 방지 정합성 검증 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.benchmark import anonymize_meeting_for_eval, perturb_compensation_yoy, run_agenda_eval
from kic_proxy_agent.engine.baselines import labels_from_meetings
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm import ModelRole, RawLLMResponse, RealAgentLLMClient
from kic_proxy_agent.schemas import (
    AuditFailureType,
    AuditResult,
    Claim,
    InvestigationPlan,
    RepairAction,
    SearchBudget,
    SynthesisReport,
    VoteChoice,
    VoteDraft,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _clear_keys(mp: pytest.MonkeyPatch) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        mp.delenv(v, raising=False)


def test_cached_redraft_receives_audit_feedback_and_busts_stale_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """캐시가 켜진 실호출에서 Auditor REDRAFT 시 피드백이 Drafter로 전달돼 캐시 고착 없이 수리된다."""
    _clear_keys(monkeypatch)
    meeting = SampleSecProvider().fetch_meeting("acorp")
    engine, qg, sop = RuleEngine(), run_quality_gate(meeting), meeting.agendas[2]
    seen_feedback: list[str | None] = []
    gpt_calls = 0

    def claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        payload = json.loads(user)
        aid = payload["agenda"]["agenda_id"]
        if "Block 6 Investigation Planner" in system:
            plan = InvestigationPlan(
                agenda_id=aid,
                hypothesis="check sop",
                required_evidence=["table"],
                planned_queries=[],
                mapped_rule_ids=[r["rule_id"] for r in payload["mapped_rules"]],
                budget=SearchBudget(**payload["budget"]),
            )
            return RawLLMResponse(plan.model_dump_json(), model, 120, 60)
        seen_feedback.append(payload.get("audit_feedback"))
        # Block 5에서 발동한 RISK-003/RISK-004도 valid_rule_ids에 포함되어야 한다
        assert "RISK-003" in payload["valid_rule_ids"]
        fixed = payload.get("audit_feedback") is not None
        draft = VoteDraft(
            agenda_id=aid,
            recommended_vote=VoteChoice.AGAINST if fixed else VoteChoice.FOR,
            engagement_flag=False,
            confidence=0.89,
            summary="수리 완료 초안" if fixed else "1차 모순 초안",
            claims=[
                Claim(
                    statement="근거 인용 주장",
                    evidence_ids=[payload["valid_doc_ids"][0]],
                    rule_ids=["RISK-003"],
                )
            ],
            counter_argument="반대 논거",
        )
        return RawLLMResponse(draft.model_dump_json(), model, 120, 60)

    def gpt(model: str, _s: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        nonlocal gpt_calls
        gpt_calls += 1
        draft_summary = json.loads(user)["draft"]["summary"]
        if "1차 모순" in draft_summary:
            res = AuditResult(
                passed=False,
                failure_type=AuditFailureType.CONTRADICTION,
                repair_action=RepairAction.REDRAFT,
                confidence=0.50,
                notes="결론과 근거가 모순됨",
            )
            return RawLLMResponse(res.model_dump_json(), model, 120, 60)
        ok = AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=0.92,
            notes="모순 해소 확인",
        )
        return RawLLMResponse(ok.model_dump_json(), model, 120, 60)

    # use_cache=True(기본) 상태에서 REDRAFT 루프가 캐시 고착 없이 정상 수리되는지 확인
    llm = RealAgentLLMClient(
        cache_dir=tmp_path / "llm_cache",
        use_cache=True,
        callers={ModelRole.CLAUDE: claude, ModelRole.GPT: gpt},
    )
    out = build_agenda_graph(
        rule_engine=engine, llm=llm, memory=LocalJsonMemoryStore(base_dir=tmp_path / "mem")
    ).invoke({"meeting": meeting, "agenda": sop, "quality_gate": qg})
    assert out["result"].audit.passed is True
    assert out["result"].selected_draft.recommended_vote == VoteChoice.AGAINST
    assert gpt_calls == 2
    assert any(fb and "결론과 근거가 모순됨" in fb for fb in seen_feedback)


def test_tier3_skips_planner_llm_call_and_synthesis_catches_engagement_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """일상 Tier 3는 Planner LLM 호출을 생략(-45% 비용), Synthesis는 관여 플래그 연계도 재검증한다."""
    _clear_keys(monkeypatch)
    planner_aids: list[str] = []

    def claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        payload = json.loads(user)
        if "Block 11 Meeting-Level Synthesis Auditor" in system:
            empty = SynthesisReport(
                meeting_id="MTG", has_contradiction=False, issues=[], recheck_agenda_ids=[]
            )
            return RawLLMResponse(empty.model_dump_json(), model, 120, 60)
        aid = payload["agenda"]["agenda_id"]
        if "Block 6 Investigation Planner" in system:
            planner_aids.append(aid)
            plan = InvestigationPlan(
                agenda_id=aid,
                hypothesis="plan",
                required_evidence=["table"],
                planned_queries=[],
                mapped_rule_ids=[],
                budget=SearchBudget(**payload["budget"]),
            )
            return RawLLMResponse(plan.model_dump_json(), model, 120, 60)
        draft = VoteDraft(
            agenda_id=aid,
            recommended_vote=VoteChoice.FOR,
            engagement_flag=(aid == "AG-03"),  # A사 시나리오 3: 보수안 찬성 + 관여 플래그
            confidence=0.90,
            summary=f"{aid} 초안",
            claims=[
                Claim(
                    statement="근거 인용",
                    evidence_ids=[payload["valid_doc_ids"][0]],
                    rule_ids=[payload["valid_rule_ids"][0]],
                )
            ],
            counter_argument="반론",
        )
        return RawLLMResponse(draft.model_dump_json(), model, 120, 60)

    def gpt(model: str, *_a: object) -> RawLLMResponse:
        ok = AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=0.92,
            notes="ok",
        )
        return RawLLMResponse(ok.model_dump_json(), model, 100, 50)

    llm = RealAgentLLMClient(
        use_cache=False, callers={ModelRole.CLAUDE: claude, ModelRole.GPT: gpt}
    )
    state = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=llm,
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    ).invoke(
        {"meeting_ref": "acorp", "user_goal": "테스트"},
        config={"configurable": {"thread_id": "t3"}},
    )

    # AG-04(Tier 3)는 Planner LLM 호출 없이 생략되어야 한다
    assert "AG-04" not in planner_aids
    # AG-03 관여 플래그 -> 보수위원장(AG-01) SYN-COMP-CHAIR-02 재검증 트리거
    assert state["synthesis"].has_contradiction is True
    assert "AG-01" in state["synthesis"].recheck_agenda_ids
    assert any(i.issue_id == "SYN-COMP-CHAIR-02" for i in state["synthesis"].issues)


def test_leakage_masking_covers_company_alias_prior_votes_and_negative_perturbation(
    tmp_path: Path,
) -> None:
    """기업 약칭('AlphaTech')·prior_kic_votes 누수 차단, 음수 수치 교란 부호, 평가 선례 시드 검증."""
    mtg = SampleSecProvider().fetch_meeting("acorp")
    masked = anonymize_meeting_for_eval(mtg)
    fn_dir = next(d for d in masked.documents if d.doc_id == "FN-DIR-02")
    assert "AlphaTech" not in fn_dir.text
    assert "[COMPANY_MASKED]" in fn_dir.text
    assert masked.prior_kic_votes[0].company_name == "[COMPANY_MASKED]"
    assert "2025" not in masked.prior_kic_votes[0].rationale
    assert "2025" not in masked.prior_kic_votes[0].precedent_id

    # 음수 교란 시 "+-9.7%" 대신 "-9.7%"로 깔끔하게 치환되어야 한다
    neg_perturbed = perturb_compensation_yoy(mtg, delta_yoy_pct=-60.0)
    comp_tbl = next(d for d in neg_perturbed.documents if d.doc_id == "SEC-COMP-TABLE-1")
    assert "+-" not in comp_tbl.text
    assert "-9.7%" in comp_tbl.text

    # run_agenda_eval이 마스킹된 prior_kic_votes를 메모리에 시드하는지 확인
    mem = LocalJsonMemoryStore(base_dir=tmp_path)
    llm = RealAgentLLMClient(force_mock=True, use_cache=False)
    labels = labels_from_meetings([mtg])
    metrics, _ = run_agenda_eval([mtg], labels, llm=llm, anonymize=True, memory=mem)
    assert metrics.total_cases == len(labels)
    assert mem.query_precedents(mtg.cik, mtg.agendas[2].agenda_type) == []
    seeded = mem.query_precedents("[CIK_MASKED]", mtg.agendas[2].agenda_type)
    assert len(seeded) == 1
    assert seeded[0].company_name == "[COMPANY_MASKED]"
    assert seeded[0].company_cik == "[CIK_MASKED]"
