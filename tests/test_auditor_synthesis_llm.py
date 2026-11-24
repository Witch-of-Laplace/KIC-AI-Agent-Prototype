"""이슈 #22(Auditor GPT 교차 검토·오류 3종 수리 경로) & #23(Synthesis 모순 재검증) 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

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
    Tier,
    VoteChoice,
    VoteDraft,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _clear_keys(mp: pytest.MonkeyPatch) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        mp.delenv(v, raising=False)


def _audit_resp(
    model: str,
    passed: bool,
    ft: AuditFailureType = AuditFailureType.NONE,
    act: RepairAction = RepairAction.ACCEPT,
    notes: str = "ok",
    missing: list[str] | None = None,
) -> RawLLMResponse:
    res = AuditResult(
        passed=passed,
        failure_type=ft,
        repair_action=act,
        confidence=0.91 if passed else 0.52,
        notes=notes,
        missing_queries=missing or [],
    )
    return RawLLMResponse(res.model_dump_json(), model, 140, 60)


def _simple_claude(vote_by_aid: dict[str, VoteChoice] | None = None):
    def caller(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        payload = json.loads(user)
        if "Block 11 Meeting-Level Synthesis Auditor" in system:
            assert payload["agendas"]["AG-01"]["is_comp_committee_chair"] is True
            weak = SynthesisReport(
                meeting_id="WRONG", has_contradiction=False, issues=[], recheck_agenda_ids=["FAKE"]
            )
            return RawLLMResponse(weak.model_dump_json(), model, 180, 70)
        aid = payload["agenda"]["agenda_id"]
        if "Block 6 Investigation Planner" in system:
            plan = InvestigationPlan(
                agenda_id=aid,
                hypothesis="check agenda",
                required_evidence=["table"],
                planned_queries=payload.get("missing_queries") or [],
                mapped_rule_ids=[r["rule_id"] for r in payload["mapped_rules"]],
                budget=SearchBudget(**payload["budget"]),
            )
            return RawLLMResponse(plan.model_dump_json(), model, 140, 70)
        vote = (vote_by_aid or {}).get(aid, VoteChoice.AGAINST)
        draft = VoteDraft(
            agenda_id=aid,
            recommended_vote=vote,
            engagement_flag=False,
            confidence=0.88,
            summary=f"{aid} 초안",
            claims=[
                Claim(
                    statement="근거 인용 주장",
                    evidence_ids=[payload["valid_doc_ids"][0]],
                    rule_ids=[payload["valid_rule_ids"][0]],
                )
            ],
            counter_argument="대안 논거",
        )
        return RawLLMResponse(draft.model_dump_json(), model, 140, 70)

    return caller


def test_auditor_routes_all_three_injected_errors_to_repair_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#22 완료 기준: 일부러 넣은 오류 3종(근거 없음·수치·모순)을 모두 수리 경로로 보낸다."""
    _clear_keys(monkeypatch)
    meeting = SampleSecProvider().fetch_meeting("acorp")
    engine, qg, sop = RuleEngine(), run_quality_gate(meeting), meeting.agendas[2]
    claude = _simple_claude()

    # (1) 근거 없음 -> REPLAN_SEARCH (비일관 ACCEPT 반환도 정규화가 REPLAN_SEARCH로 보정)
    n1 = 0

    def missing_gpt(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        nonlocal n1
        n1 += 1
        assert "Block 9 Independent Cross-Review Auditor" in system
        if n1 == 1:
            return _audit_resp(
                model,
                False,
                AuditFailureType.MISSING_EVIDENCE,
                RepairAction.ACCEPT,
                "Footnote 4 누락",
                ["Footnote 4 retention"],
            )
        assert any(e["doc_id"] == "FN-COMP-4" for e in json.loads(user)["evidences"])
        return _audit_resp(model, True)

    out1 = build_agenda_graph(
        rule_engine=engine,
        llm=RealAgentLLMClient(
            use_cache=False, callers={ModelRole.CLAUDE: claude, ModelRole.GPT: missing_gpt}
        ),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m1"),
    ).invoke({"meeting": meeting, "agenda": sop, "quality_gate": qg})
    assert out1["result"].replan_count == 1
    assert any(e.doc_id == "FN-COMP-4" for e in out1["result"].evidences)

    # (2) 수치 오류 -> 결정론 NUMERIC_ERROR -> RECALCULATE -> node_recalculate -> 재작성
    expected_yoy = float(sop.extracted_facts["ceo_pay_yoy_pct"])
    bad_yoy = sop.model_copy(
        update={"extracted_facts": {**sop.extracted_facts, "ceo_pay_yoy_pct": 5.0}}
    )
    mem2 = LocalJsonMemoryStore(base_dir=tmp_path / "m2")
    out2 = build_agenda_graph(
        rule_engine=engine,
        llm=RealAgentLLMClient(
            use_cache=False,
            callers={ModelRole.CLAUDE: claude, ModelRole.GPT: lambda m, *_: _audit_resp(m, True)},
        ),
        memory=mem2,
    ).invoke({"meeting": meeting, "agenda": bad_yoy, "quality_gate": qg})
    assert abs(out2["result"].recalculated_metrics["ceo_pay_yoy_pct"] - expected_yoy) < 0.5
    assert any(e.event == "recalculated" for e in mem2.list_audit_logs(meeting.meeting_id))

    # (3) 모순 오류 -> CONTRADICTION -> REDRAFT -> Drafter 재작성 후 통과
    n3 = 0

    def contra_gpt(model: str, *_a: object) -> RawLLMResponse:
        nonlocal n3
        n3 += 1
        if n3 == 1:
            return _audit_resp(
                model, False, AuditFailureType.CONTRADICTION, RepairAction.REDRAFT, "모순"
            )
        return _audit_resp(model, True)

    mem3 = LocalJsonMemoryStore(base_dir=tmp_path / "m3")
    out3 = build_agenda_graph(
        rule_engine=engine,
        llm=RealAgentLLMClient(
            use_cache=False, callers={ModelRole.CLAUDE: claude, ModelRole.GPT: contra_gpt}
        ),
        memory=mem3,
    ).invoke({"meeting": meeting, "agenda": sop, "quality_gate": qg})
    assert n3 == 2 and out3["result"].audit.passed is True
    assert sum(1 for e in mem3.list_audit_logs(meeting.meeting_id) if e.event == "drafted") == 2


def test_synthesis_contradiction_triggers_block9_recheck(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#23 완료 기준: 보수안(AGAINST) ↔ 보수위원장(FOR) 모순 시 Block 9 재검증으로 회부된다."""
    _clear_keys(monkeypatch)
    seen_fb: list[str] = []

    def live_gpt(model: str, _s: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        payload = json.loads(user)
        if fb := payload.get("synthesis_feedback"):
            seen_fb.append(f"{payload['agenda']['agenda_id']}:{fb}")
            return _audit_resp(
                model, False, AuditFailureType.RULE_CONFLICT, RepairAction.ESCALATE_TIER1, "상향"
            )
        return _audit_resp(model, True)

    votes = {
        "AG-01": VoteChoice.FOR,
        "AG-02": VoteChoice.FOR,
        "AG-03": VoteChoice.AGAINST,
        "AG-04": VoteChoice.FOR,
    }
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=RealAgentLLMClient(
            use_cache=False,
            callers={ModelRole.CLAUDE: _simple_claude(votes), ModelRole.GPT: live_gpt},
        ),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )
    state = graph.invoke(
        {"meeting_ref": "acorp", "user_goal": "테스트"},
        config={"configurable": {"thread_id": "test-syn-recheck"}},
    )
    assert state["synthesis"].has_contradiction is True
    assert "AG-01" in state["synthesis"].recheck_agenda_ids
    assert "FAKE" not in state["synthesis"].recheck_agenda_ids
    assert any(item.startswith("AG-01:") for item in seen_fb)
    assert state["agenda_results"]["AG-01"].final_tier == Tier.TIER_1
