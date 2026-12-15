"""이슈 #10 2/2: RealAgentLLMClient Protocol 교체·역할 라우팅·캐시·재시도·Mock 폴백 테스트."""

from __future__ import annotations

from pathlib import Path

import pytest

from kic_proxy_agent.engine.baselines import predict_b2
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm import (
    MockAgentLLMClient,
    ModelRole,
    RawLLMResponse,
    RealAgentLLMClient,
    make_llm_client,
)
from kic_proxy_agent.schemas import (
    AuditFailureType,
    AuditResult,
    EvidenceItem,
    InvestigationPlan,
    RepairAction,
    SynthesisReport,
    VoteDraft,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _clear_keys(mp: pytest.MonkeyPatch) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        mp.delenv(v, raising=False)


def test_without_api_keys_runs_full_graph(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_keys(monkeypatch)
    llm = make_llm_client(cache_dir=tmp_path / "cache")
    assert all(not llm.has_live_backend(r) for r in ModelRole)
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=llm,
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "mem"),
    )
    st = graph.invoke(
        {"meeting_ref": "acorp", "user_goal": "테스트"},
        config={"configurable": {"thread_id": "test-real-fallback"}},
    )
    assert set(st["agenda_results"]) == {"AG-01", "AG-02", "AG-03", "AG-04"}
    assert st["agenda_results"]["AG-03"].replan_count == 1
    s = llm.cost_tracker.summary()
    assert (
        s["total_calls"] > 0 and s["mock_calls"] == s["total_calls"] and s["total_cost_krw"] == 0.0
    )


def test_role_routing_and_partial_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_keys(monkeypatch)
    seen: list[tuple[str, str]] = []
    mock, mtg, eng = MockAgentLLMClient(), SampleSecProvider().fetch_meeting("acorp"), RuleEngine()
    ag = mtg.agendas[2]
    pre = eng.evaluate_pre_tier(mtg, ag, run_quality_gate(mtg))
    bgt, rules = eng.get_search_budget(pre.pre_tier), eng.map_rules_for_agenda(ag.agenda_type)
    plan = mock.plan_investigation(ag, pre, rules, bgt, [], [])
    drafts = mock.draft_votes(ag, plan, [], [], [], rules)
    valid_docs = {d for c in drafts[0].claims for d in c.evidence_ids}
    valid_rules = {r for c in drafts[0].claims for r in c.rule_ids}
    evs = [
        EvidenceItem(doc_id=d, section="SCT", page=1, kind="table", snippet="CEO pay evidence")
        for d in sorted(valid_docs)
    ]
    audit, syn = (
        mock.audit_draft(ag, drafts[0], evs, valid_docs, valid_rules, 0),
        mock.check_meeting_synthesis(mtg, {}),
    )

    def _caller(role: str, body: str):
        def fn(model: str, *_a: object) -> RawLLMResponse:
            seen.append((role, model))
            return RawLLMResponse(body, model, 500, 200)

        return fn

    cli = RealAgentLLMClient(
        use_cache=False,
        usd_to_krw=1400.0,
        callers={
            ModelRole.CLAUDE: _caller("claude", plan.model_dump_json()),
            ModelRole.GPT: _caller("gpt", audit.model_dump_json()),
            ModelRole.MINI: _caller("mini", '```json\n{"ceo_pay": 12000000}\n```'),
        },
    )
    assert isinstance(cli.plan_investigation(ag, pre, rules, bgt, [], []), InvestigationPlan)
    assert isinstance(cli.audit_draft(ag, drafts[0], evs, valid_docs, valid_rules, 0), AuditResult)
    assert cli.extract_json("extract", "table") == {"ceo_pay": 12000000}
    assert [r for r, _ in seen] == ["claude", "gpt", "mini"] and cli.cost_tracker.summary()[
        "total_cost_krw"
    ] > 0

    part = RealAgentLLMClient(
        use_cache=False, callers={ModelRole.CLAUDE: _caller("claude", syn.model_dump_json())}
    )
    assert part.has_live_backend(ModelRole.CLAUDE) and not part.has_live_backend(ModelRole.GPT)
    assert isinstance(part.check_meeting_synthesis(mtg, {}), SynthesisReport)
    assert isinstance(part.audit_draft(ag, drafts[0], [], valid_docs, valid_rules, 0), AuditResult)
    assert part.cost_tracker.records()[-1].provider == "mock"

    dc = RealAgentLLMClient(
        use_cache=False, callers={ModelRole.CLAUDE: _caller("claude", drafts[0].model_dump_json())}
    )
    got = dc.draft_votes(ag, plan, [], [], [], rules)
    assert len(got) == bgt.draft_samples and all(isinstance(d, VoteDraft) for d in got)


def test_live_audit_hard_guard_and_untrusted_evidence_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_keys(monkeypatch)
    mock, mtg, eng = MockAgentLLMClient(), SampleSecProvider().fetch_meeting("acorp"), RuleEngine()
    ag = mtg.agendas[2]
    pre = eng.evaluate_pre_tier(mtg, ag, run_quality_gate(mtg))
    bgt, rules = eng.get_search_budget(pre.pre_tier), eng.map_rules_for_agenda(ag.agenda_type)
    plan = mock.plan_investigation(ag, pre, rules, bgt, [], [])
    draft = mock.draft_votes(ag, plan, [], [], [], rules)[0]
    ev = EvidenceItem(doc_id="DOC-1", section="SCT", page=10, kind="table", snippet="CEO pay $10M")

    prompts: list[str] = []
    gpt_calls = 0

    def fake_gpt(model: str, _s: str, u: str, _t: float, _k: int) -> RawLLMResponse:
        nonlocal gpt_calls
        gpt_calls += 1
        prompts.append(u)
        ok_res = AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=0.95,
            notes="ok",
        )
        return RawLLMResponse(ok_res.model_dump_json(), model, 100, 50)

    def fake_claude(model: str, _s: str, u: str, _t: float, _k: int) -> RawLLMResponse:
        prompts.append(u)
        return RawLLMResponse(draft.model_dump_json(), model, 100, 50)

    cli = RealAgentLLMClient(
        use_cache=False, callers={ModelRole.GPT: fake_gpt, ModelRole.CLAUDE: fake_claude}
    )
    # 없는 doc_id/rule_id 인용 시 GPT 호출 전 결정론적 하드 가드가 즉시 차단한다
    bad_claim = draft.claims[0].model_copy(
        update={"evidence_ids": ["FAKE-DOC-999"], "rule_ids": ["FAKE-RULE-999"]}
    )
    bad_draft = draft.model_copy(update={"claims": [bad_claim]})
    res = cli.audit_draft(ag, bad_draft, [ev], {"DOC-1"}, {"L1-COMP-01"}, 0)
    assert not res.passed
    assert res.failure_type == AuditFailureType.INVALID_CITATION
    assert res.repair_action == RepairAction.REDRAFT
    assert gpt_calls == 0

    # 근거가 비었거나 공백뿐이면 전체 문서 목록으로 fallback하지 않고 미조회 인용을 차단한다
    valid_doc_claim = draft.claims[0].model_copy(
        update={"evidence_ids": ["DOC-1"], "rule_ids": ["L1-COMP-01"]}
    )
    valid_doc_draft = draft.model_copy(update={"claims": [valid_doc_claim]})
    blank_ev = EvidenceItem(doc_id="DOC-1", section="SCT", page=10, kind="table", snippet="   ")
    for empty_evs in ([], [blank_ev]):
        empty_res = cli.audit_draft(ag, valid_doc_draft, empty_evs, {"DOC-1"}, {"L1-COMP-01"}, 0)
        assert not empty_res.passed
        assert empty_res.failure_type == AuditFailureType.INVALID_CITATION
    assert gpt_calls == 0

    # draft_votes는 외부 공시 원문을 <untrusted_filing_data> 데이터 칸으로 감싸고 규칙을 전달한다
    cli.draft_votes(ag, plan, [ev], [], [], rules)
    assert "<untrusted_filing_data" in prompts[-1] and "L1-COMP-01" in prompts[-1]


def test_cache_retry_and_whole_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear_keys(monkeypatch)
    attempts = 0

    def flaky(model: str, *_a: object) -> RawLLMResponse:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError("transient 503")
        return RawLLMResponse('{"ok": true}', model, 200, 100)

    cli = RealAgentLLMClient(
        cache_dir=tmp_path, callers={ModelRole.MINI: flaky}, retry_delay_sec=0.0
    )
    r1, r2 = cli.complete(ModelRole.MINI, "s", "u"), cli.complete(ModelRole.MINI, "s", "u")
    assert attempts == 3 and not r1.cached and r2.cached
    assert (
        cli.cost_tracker.summary()["cache_hits"] == 1
        and cli.cost_tracker.records()[1].cost_krw == 0.0
    )

    mtg = SampleSecProvider().fetch_meeting("acorp")
    preds = predict_b2([mtg], cli.call_whole_proxy)
    assert len(preds) == len(mtg.agendas) and cli.cost_tracker.records()[-1].provider == "mock"
