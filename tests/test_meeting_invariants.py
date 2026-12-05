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


def test_meeting_rerun_preserves_prior_final_tier_monotonically(tmp_path: Path) -> None:
    """Block 11 Synthesis 상향(Tier 3 -> Tier 2) 후 재검증 통과 시에도 Agent가 하향할 수 없다."""

    class _PassRecheckMock(MockAgentLLMClient):
        def audit_draft(self, *args, **kwargs):
            syn_fb = args[7] if len(args) > 7 else kwargs.get("synthesis_feedback")
            if syn_fb:
                return AuditResult(
                    passed=True, repair_action=RepairAction.ACCEPT, confidence=0.95, notes="통과"
                )
            return super().audit_draft(*args, **kwargs)

    class _LowWeightSec(SampleSecProvider):
        def fetch_meeting(self, meeting_ref: str = "acorp"):
            return (
                super()
                .fetch_meeting(meeting_ref)
                .model_copy(update={"kic_holding_weight_bps": 5.0})
            )

    g = build_meeting_graph(
        sec_provider=_LowWeightSec(),
        rule_engine=RuleEngine(),
        llm=_PassRecheckMock(),
        memory=LocalJsonMemoryStore(tmp_path / "mem"),
    )
    cfg = {"configurable": {"thread_id": "mono-check"}}
    st = g.invoke({"meeting_ref": "acorp", "user_goal": "단조 상향 검증"}, config=cfg)
    ag01 = st["agenda_results"]["AG-01"]
    assert ag01.pre_tier.pre_tier == Tier.TIER_3 and ag01.final_tier == Tier.TIER_2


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
