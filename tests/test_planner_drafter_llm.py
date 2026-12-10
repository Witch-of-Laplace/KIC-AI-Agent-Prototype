"""이슈 #20(Planner·Investigator 예산 준수) & #21(Drafter 인용 100% 검증) 단위·그래프 테스트."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm import (
    ModelRole,
    RawLLMResponse,
    RealAgentLLMClient,
    validate_citations_deterministic,
)
from kic_proxy_agent.schemas import (
    AuditFailureType,
    AuditResult,
    Claim,
    InvestigationPlan,
    RepairAction,
    SearchBudget,
    Tier,
    VoteChoice,
    VoteDraft,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _clear_keys(mp: pytest.MonkeyPatch) -> None:
    for var in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
    ):
        mp.delenv(var, raising=False)


def test_tier_budget_zero_violations_across_all_tiers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#20 완료 기준: LLM이 예산을 초과하는 계획을 반환해도 Tier 1·2·3 모두 예산 초과 0건."""
    _clear_keys(monkeypatch)
    meeting = SampleSecProvider().fetch_meeting("acorp")
    engine = RuleEngine()
    qg = run_quality_gate(meeting)
    memory = LocalJsonMemoryStore(base_dir=tmp_path)

    # A사 안건 중 Tier 1(AG-03), Tier 2(AG-02), Tier 3(AG-04)을 모두 검증
    target_agendas = [meeting.agendas[2], meeting.agendas[1], meeting.agendas[3]]

    def hostile_claude(model: str, system: str, user: str, _t: float, _k: int) -> RawLLMResponse:
        payload = json.loads(user)
        aid = payload["agenda"]["agenda_id"]
        if "InvestigationPlanner" in system or "Block 6 Investigation Planner" in system:
            # 의도적으로 예산 초과 계획(99턴·10샘플·skip=False·쿼리 12개)을 반환
            bad_plan = InvestigationPlan(
                agenda_id="WRONG-ID",
                hypothesis="over-budget test",
                required_evidence=["table"],
                planned_queries=[f"Footnote compensation query {i}" for i in range(12)],
                mapped_rule_ids=[],
                budget=SearchBudget(
                    max_search_turns=99, draft_samples=10, skip_investigation=False
                ),
            )
            return RawLLMResponse(bad_plan.model_dump_json(), model, 300, 120)

        # Block 8 Drafter: 허용된 valid_doc_ids / valid_rule_ids로 정상 초안 생성
        v_docs = payload["valid_doc_ids"]
        v_rules = payload["valid_rule_ids"]
        draft = VoteDraft(
            agenda_id=aid,
            recommended_vote=VoteChoice.FOR,
            engagement_flag=False,
            confidence=0.90,
            summary="정상 초안",
            claims=[
                Claim(
                    statement="근거 및 조항을 인용한 주장",
                    evidence_ids=[v_docs[0]],
                    rule_ids=[v_rules[0]],
                )
            ],
            counter_argument="반대 관점 요약",
        )
        return RawLLMResponse(draft.model_dump_json(), model, 300, 150)

    def ok_gpt(model: str, *_a: object) -> RawLLMResponse:
        res = AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=0.92,
            notes="ok",
        )
        return RawLLMResponse(res.model_dump_json(), model, 150, 60)

    llm = RealAgentLLMClient(
        use_cache=False,
        callers={ModelRole.CLAUDE: hostile_claude, ModelRole.GPT: ok_gpt},
    )
    graph = build_agenda_graph(rule_engine=engine, llm=llm, memory=memory)

    for agenda in target_agendas:
        out = graph.invoke({"meeting": meeting, "agenda": agenda, "quality_gate": qg})
        res = out["result"]
        expected_budget = engine.get_search_budget(res.pre_tier.pre_tier)

        assert res.plan.agenda_id == agenda.agenda_id
        assert res.plan.budget == expected_budget
        assert len(res.plan.planned_queries) <= expected_budget.max_search_turns
        assert len(res.draft_samples) == expected_budget.draft_samples
        if res.pre_tier.pre_tier == Tier.TIER_3:
            assert res.plan.budget.skip_investigation is True
            assert res.plan.planned_queries == []
            assert len(res.draft_samples) == 1

    # 감사 로그 기준 Block 7 실제 탐색 턴 초과 0건 확인
    inv_logs = [e for e in memory.list_audit_logs(meeting.meeting_id) if e.event == "investigated"]
    assert len(inv_logs) == 3
    for entry in inv_logs:
        assert entry.detail["search_turns_used"] <= entry.detail["budget_max_search_turns"]


def test_drafter_citation_repair_guarantees_100pct_valid_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#21 완료 기준: 1차 초안에 없는 doc_id·rule_id가 나오면 자동 수리해 인용 검증 100% 통과."""
    _clear_keys(monkeypatch)
    meeting = SampleSecProvider().fetch_meeting("acorp")
    engine = RuleEngine()
    engine._rules_by_id["L2-COMP-01"]["min_tier"] = 1  # Tier 1 안건이 재료 (#150에서 힌트로 바뀜)
    qg = run_quality_gate(meeting)
    agenda = meeting.agendas[2]  # AG-03 (Say-on-Pay, Tier 1 -> 1 sample)
    pre = engine.evaluate_pre_tier(meeting, agenda, qg)
    budget = engine.get_search_budget(pre.pre_tier)
    rules = engine.map_rules_for_agenda(agenda.agenda_type)
    toolkit = ReadOnlyToolkit(meeting, engine)
    evidences = toolkit.get_documents_by_ids(agenda.source_doc_ids)

    plan = InvestigationPlan(
        agenda_id=agenda.agenda_id,
        hypothesis="check compensation",
        required_evidence=["table"],
        planned_queries=["Footnote 4"],
        mapped_rule_ids=[r["rule_id"] for r in rules],
        budget=budget,
    )

    repair_calls = 0

    def flaky_citation_claude(
        model: str, system: str, user: str, _t: float, _k: int
    ) -> RawLLMResponse:
        nonlocal repair_calls
        payload = json.loads(user)
        if "invalid_ids" in payload:
            repair_calls += 1
            assert "invalid_doc_id:FAKE-DOC-99" in payload["invalid_ids"]
            assert "invalid_rule_id:FAKE-RULE-99" in payload["invalid_ids"]
            fixed = VoteDraft(
                agenda_id=agenda.agenda_id,
                recommended_vote=VoteChoice.AGAINST,
                engagement_flag=False,
                confidence=0.85,
                summary="수리된 초안",
                claims=[
                    Claim(
                        statement="원문 표 기반 CEO 보수 분석",
                        evidence_ids=[payload["valid_doc_ids"][0]],
                        rule_ids=[payload["valid_rule_ids"][0]],
                    )
                ],
                counter_argument="찬성 반론",
            )
            return RawLLMResponse(fixed.model_dump_json(), model, 200, 100)

        # 1차 호출: 의도적으로 환각 ID 포함
        assert "Block 8 Vote Drafter" in system
        assert "<untrusted_filing_data" in json.dumps(payload["evidences"])
        bad = VoteDraft(
            agenda_id=agenda.agenda_id,
            recommended_vote=VoteChoice.AGAINST,
            engagement_flag=False,
            confidence=0.80,
            summary="환각 인용 포함 초안",
            claims=[
                Claim(
                    statement="근거 없는 주장",
                    evidence_ids=["FAKE-DOC-99"],
                    rule_ids=["FAKE-RULE-99"],
                )
            ],
            counter_argument="반론",
        )
        return RawLLMResponse(bad.model_dump_json(), model, 200, 100)

    llm = RealAgentLLMClient(use_cache=False, callers={ModelRole.CLAUDE: flaky_citation_claude})
    drafts = llm.draft_votes(agenda, plan, evidences, [], [], rules)

    assert len(drafts) == budget.draft_samples == 1
    assert repair_calls == 1
    valid_doc_ids = toolkit.get_valid_doc_ids()
    valid_rule_ids = engine.get_valid_rule_ids()
    for idx, draft in enumerate(drafts, start=1):
        assert draft.sample_index == idx
        ok, invalid = validate_citations_deterministic(draft, valid_doc_ids, valid_rule_ids)
        assert ok, f"유효하지 않은 인용 잔존: {invalid}"
