"""주총 그래프 핵심 불변식 및 $0 pre_tier 진단 회귀 테스트 (그룹 2)."""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaType,
    AuditResult,
    HumanAction,
    HumanDecision,
    LessonMemory,
    RepairAction,
    Tier,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider
from scripts import diagnose_pretier as dp


def test_synthesis_recheck_allows_tier_resolution_while_keeping_unresolved_tier2(
    tmp_path: Path,
) -> None:
    """재검증에서 모순이 해소되면 pre_tier 기준으로 재산정되고, 미해소 시 Round 2에서 Tier 2 확정된다."""

    class _PassRecheckMock(MockAgentLLMClient):
        def __init__(self, resolve_on_second: bool) -> None:
            super().__init__()
            self._resolve_on_second = resolve_on_second
            self._syn_calls = 0

        def audit_draft(self, *args, **kwargs):
            syn_fb = args[7] if len(args) > 7 else kwargs.get("synthesis_feedback")
            if syn_fb:
                return AuditResult(
                    passed=True, repair_action=RepairAction.ACCEPT, confidence=0.95, notes="통과"
                )
            return super().audit_draft(*args, **kwargs)

        def check_meeting_synthesis(self, *args, **kwargs):
            self._syn_calls += 1
            rep = super().check_meeting_synthesis(*args, **kwargs)
            if self._resolve_on_second and self._syn_calls >= 2:
                return rep.model_copy(
                    update={"has_contradiction": False, "issues": [], "recheck_agenda_ids": []}
                )
            return rep

    class _LowWeightSec(SampleSecProvider):
        def fetch_meeting(self, meeting_ref: str = "acorp"):
            return (
                super()
                .fetch_meeting(meeting_ref)
                .model_copy(update={"kic_holding_weight_bps": 5.0})
            )

    # 1) 모순이 2라운드까지 미해소 -> 여전히 Tier 2 확정
    g_persist = build_meeting_graph(
        sec_provider=_LowWeightSec(),
        rule_engine=RuleEngine(),
        llm=_PassRecheckMock(resolve_on_second=False),
        memory=LocalJsonMemoryStore(tmp_path / "mem1"),
    )
    st1 = g_persist.invoke(
        {"meeting_ref": "acorp", "user_goal": "미해소 모순 검증"},
        config={"configurable": {"thread_id": "syn-persist"}},
    )
    assert st1["agenda_results"]["AG-01"].pre_tier.pre_tier == Tier.TIER_3
    assert st1["agenda_results"]["AG-01"].final_tier == Tier.TIER_2

    # 2) 재검증으로 모순이 해소 -> pre_tier(Tier 3)로 불필요한 상향 없이 복원
    g_resolve = build_meeting_graph(
        sec_provider=_LowWeightSec(),
        rule_engine=RuleEngine(),
        llm=_PassRecheckMock(resolve_on_second=True),
        memory=LocalJsonMemoryStore(tmp_path / "mem2"),
    )
    st2 = g_resolve.invoke(
        {"meeting_ref": "acorp", "user_goal": "모순 해소 재산정 검증"},
        config={"configurable": {"thread_id": "syn-resolve"}},
    )
    assert st2["agenda_results"]["AG-01"].pre_tier.pre_tier == Tier.TIER_3
    assert st2["agenda_results"]["AG-01"].final_tier == Tier.TIER_3


def test_synthesis_guards_double_retry_and_quota_error(tmp_path: Path) -> None:
    """node_synthesis는 max_retries>1 시 1회만 호출하고 ClaudeCLIQuotaError는 재시도하지 않는다."""
    calls = 0

    class _QuotaLLM(MockAgentLLMClient):
        max_retries = 1

        def check_meeting_synthesis(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            raise ClaudeCLIQuotaError("5-hour limit")

    g = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=_QuotaLLM(),
        memory=LocalJsonMemoryStore(tmp_path / "mem"),
    )
    with pytest.raises(ClaudeCLIQuotaError):
        g.invoke(
            {"meeting_ref": "acorp", "user_goal": "한도 테스트"},
            config={"configurable": {"thread_id": "q1"}},
        )
    assert calls == 1


def test_deliverable_filters_invalid_citations_short_rationale_and_scopes_lessons(
    tmp_path: Path,
) -> None:
    """Block 13은 무효 인용 제거, 5자 미만 사유 candidate 유지, 해당 안건 생성 교훈만 확정한다."""
    mem = LocalJsonMemoryStore(tmp_path / "mem")
    mem.save_lesson(
        LessonMemory(
            lesson_id="LES-OTHER-MEETING",
            agenda_type=AgendaType.SAY_ON_PAY,
            trigger="auditor_failure",
            lesson_text="타 주총 미확정 교훈",
            confirmed_by_human=False,
        )
    )

    class _BadCiteMock(MockAgentLLMClient):
        def draft_votes(self, *args, **kwargs):
            out = super().draft_votes(*args, **kwargs)
            ag = args[0] if args else kwargs["agenda"]
            if ag.agenda_id != "AG-04":
                return out
            cl = (
                out[0]
                .claims[0]
                .model_copy(
                    update={
                        "evidence_ids": [*out[0].claims[0].evidence_ids, "FAKE-DOC-99"],
                        "rule_ids": [*out[0].claims[0].rule_ids, "FAKE-RULE-99"],
                    }
                )
            )
            return [out[0].model_copy(update={"claims": [cl]})]

        def audit_draft(self, *args, **kwargs):
            ag = args[0] if args else kwargs["agenda"]
            if ag.agenda_id == "AG-04":
                return AuditResult(
                    passed=True, repair_action=RepairAction.ACCEPT, confidence=0.9, notes="ok"
                )
            return super().audit_draft(*args, **kwargs)

    g = build_meeting_graph(
        sec_provider=SampleSecProvider(), rule_engine=RuleEngine(), llm=_BadCiteMock(), memory=mem
    )
    cfg = {"configurable": {"thread_id": "deliv-hyg"}}
    g.invoke({"meeting_ref": "acorp", "user_goal": "검토"}, config=cfg)
    decs = [
        HumanDecision(
            agenda_id="AG-01",
            reviewer="r",
            action=HumanAction.APPROVE,
            rationale="충분한 승인 사유입니다",
        ),
        HumanDecision(agenda_id="AG-02", reviewer="r", action=HumanAction.APPROVE, rationale="."),
        HumanDecision(
            agenda_id="AG-03",
            reviewer="r",
            action=HumanAction.APPROVE,
            confirm_lessons=True,
            rationale="보수 각주 원문 확인 완료",
        ),
        HumanDecision(
            agenda_id="AG-04",
            reviewer="r",
            action=HumanAction.APPROVE,
            rationale="감사인 기준 충족 확인",
        ),
    ]
    final = g.invoke(Command(resume=[d.model_dump() for d in decs]), config=cfg)
    deliv = final["deliverable"]
    ag04_row = next(r for r in deliv.voting_instructions if r.agenda_id == "AG-04")
    assert "FAKE-DOC-99" not in ag04_row.evidence_ids and "FAKE-RULE-99" not in ag04_row.rule_ids
    assert "PREC-2026-ACRP-AG-02" in deliv.candidate_precedent_ids
    assert "LES-say_on_pay-FN" in deliv.confirmed_lesson_ids
    assert "LES-OTHER-MEETING" not in deliv.confirmed_lesson_ids
    other = next(
        ls
        for ls in mem.query_lessons(AgendaType.SAY_ON_PAY, only_confirmed=False)
        if ls.lesson_id == "LES-OTHER-MEETING"
    )
    assert other.confirmed_by_human is False


def test_diagnose_pretier_cli_reports_ceiling_and_triggers(tmp_path: Path) -> None:
    ac = SampleSecProvider().fetch_meeting("acorp")
    bc = SampleSecProvider().fetch_meeting("bcorp")
    lbl = {
        f"{m.meeting_id}:{a.agenda_id}": m.ground_truth_npx_votes[a.agenda_id]
        for m in (ac, bc)
        for a in m.agendas
        if a.agenda_type == AgendaType.SAY_ON_PAY
    }
    rep = dp.diagnose_pre_tier([ac, bc], lbl)
    assert rep["total_cases"] == 2 and "b3_minus_b2_prime_tier_or_vote_ceiling_pp" in rep
    bdir = tmp_path / "batch"
    bdir.mkdir()
    for m in (ac, bc):
        (bdir / f"{int(m.cik)}_2026.meeting.json").write_text(m.model_dump_json(), encoding="utf-8")
    out_p = tmp_path / "diag.json"
    assert dp.main(["--batch-dir", str(bdir), "--out", str(out_p)]) == 0 and out_p.exists()


def test_recheck_preserves_prior_signals_and_clears_tier3_sampling_on_escalation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#226: 재검증 시 이전 패스 신호(반대·불일치) 유지 + Tier 3 상향 뒤 표본 표시 해제 검증."""
    from kic_proxy_agent.schemas import AuditFailureType, VoteChoice

    monkeypatch.setattr(RuleEngine, "should_sample_tier3", lambda self, mid, aid: True)

    class _LowWeightSec(SampleSecProvider):
        def fetch_meeting(self, meeting_ref: str = "acorp"):
            return (
                super()
                .fetch_meeting(meeting_ref)
                .model_copy(update={"kic_holding_weight_bps": 5.0})
            )

    class _RedraftThenResolveLLM(MockAgentLLMClient):
        def __init__(self) -> None:
            super().__init__()
            self._ag01_drafts = 0
            self._ag02_drafts = 0
            self._syn_calls = 0

        def draft_votes(self, agenda, *args, **kwargs):
            out = super().draft_votes(agenda, *args, **kwargs)
            if agenda.agenda_id == "AG-01":
                self._ag01_drafts += 1
                if self._ag01_drafts == 1:
                    return [out[0].model_copy(update={"recommended_vote": VoteChoice.AGAINST})]
                return [out[0].model_copy(update={"recommended_vote": VoteChoice.FOR})]
            if agenda.agenda_id == "AG-02":
                self._ag02_drafts += 1
                if self._ag02_drafts == 1:
                    return [
                        out[0].model_copy(
                            update={"sample_index": 1, "recommended_vote": VoteChoice.FOR}
                        ),
                        out[0].model_copy(
                            update={"sample_index": 2, "recommended_vote": VoteChoice.AGAINST}
                        ),
                    ]
                return [
                    out[0].model_copy(
                        update={"sample_index": 1, "recommended_vote": VoteChoice.FOR}
                    )
                ]
            return out

        def audit_draft(self, agenda, draft, *args, **kwargs):
            syn_fb = args[5] if len(args) > 5 else kwargs.get("synthesis_feedback")
            if syn_fb:
                return AuditResult(
                    passed=True, repair_action=RepairAction.ACCEPT, confidence=0.95, notes="통과"
                )
            if agenda.agenda_id == "AG-01" and self._ag01_drafts == 1:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.CONTRADICTION,
                    repair_action=RepairAction.REDRAFT,
                    confidence=0.60,
                    notes="재작성 유도",
                )
            if agenda.agenda_id == "AG-02" and self._ag02_drafts == 1:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.CONTRADICTION,
                    repair_action=RepairAction.REDRAFT,
                    confidence=0.60,
                    notes="불일치 후 재작성",
                )
            return super().audit_draft(agenda, draft, *args, **kwargs)

        def check_meeting_synthesis(self, *args, **kwargs):
            self._syn_calls += 1
            rep = super().check_meeting_synthesis(*args, **kwargs)
            if self._syn_calls == 1:
                return rep.model_copy(
                    update={
                        "has_contradiction": True,
                        "recheck_agenda_ids": ["AG-01", "AG-02"],
                    }
                )
            return rep.model_copy(
                update={"has_contradiction": False, "issues": [], "recheck_agenda_ids": []}
            )

    g1 = build_meeting_graph(
        sec_provider=_LowWeightSec(),
        rule_engine=RuleEngine(),
        llm=_RedraftThenResolveLLM(),
        memory=LocalJsonMemoryStore(tmp_path / "m1"),
    )
    st1 = g1.invoke(
        {"meeting_ref": "acorp", "user_goal": "재검증 신호 유지"},
        config={"configurable": {"thread_id": "t226-1"}},
    )
    ag01 = st1["agenda_results"]["AG-01"]
    assert ag01.pre_tier.pre_tier == Tier.TIER_3
    assert [d.recommended_vote for d in ag01.draft_samples] == [VoteChoice.FOR]
    assert ag01.had_against_sample is True
    assert ag01.final_tier == Tier.TIER_2
    assert ag01.tier3_audit_sampled is False
    assert "Tier 3 무작위 표본 검사(10%) 대상으로 선정" not in ag01.tier_escalation_reasons

    ag02 = st1["agenda_results"]["AG-02"]
    assert ag02.had_sample_disagreement is True
    assert ag02.min_sample_agreement == pytest.approx(0.5)
    assert ag02.final_tier == Tier.TIER_1
    assert ag02.judgment_deferred is True
    assert ag02.tier3_audit_sampled is False

    # Synthesis 미해소 연동 상향 시에도 Tier 3 표본 표시가 꺼져야 한다
    class _UnresolvedSynLLM(MockAgentLLMClient):
        def audit_draft(self, *args, **kwargs):
            syn_fb = args[7] if len(args) > 7 else kwargs.get("synthesis_feedback")
            if syn_fb:
                return AuditResult(
                    passed=True, repair_action=RepairAction.ACCEPT, confidence=0.95, notes="통과"
                )
            return super().audit_draft(*args, **kwargs)

    g2 = build_meeting_graph(
        sec_provider=_LowWeightSec(),
        rule_engine=RuleEngine(),
        llm=_UnresolvedSynLLM(),
        memory=LocalJsonMemoryStore(tmp_path / "m2"),
    )
    st2 = g2.invoke(
        {"meeting_ref": "acorp", "user_goal": "종합 상향 표본 해제"},
        config={"configurable": {"thread_id": "t226-2"}},
    )
    ag01_syn = st2["agenda_results"]["AG-01"]
    assert ag01_syn.final_tier == Tier.TIER_2
    assert ag01_syn.tier3_audit_sampled is False
    assert "Tier 3 무작위 표본 검사(10%) 대상으로 선정" not in ag01_syn.tier_escalation_reasons
