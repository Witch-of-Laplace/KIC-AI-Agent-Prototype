"""이슈 #150 Case A 토큰·호출 최적화 및 불변식 회귀 테스트."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kic_proxy_agent import schemas as s
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm import ModelRole, RealAgentLLMClient
from kic_proxy_agent.llm import claude_cli as cc
from kic_proxy_agent.llm import real_client as rc
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.runtime import RawLLMResponse
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _vd(aid: str, vote: s.VoteChoice, conf: float, idx: int = 1) -> s.VoteDraft:
    c = s.Claim(statement="근거", evidence_ids=["D1"], rule_ids=["L1-COMP-01"])
    return s.VoteDraft(
        agenda_id=aid,
        sample_index=idx,
        recommended_vote=vote,
        confidence=conf,
        summary="요약",
        claims=[c],
        counter_argument="반론",
    )


def _ag(aid: str, at: s.AgendaType, facts: dict[str, Any] | None = None) -> s.AgendaItem:
    return s.AgendaItem(
        agenda_id=aid,
        proposal_number="1",
        title=aid,
        agenda_type=at,
        source_doc_ids=["D1"],
        extracted_facts=facts or {},
    )


def test_case_a_budget_slimming_cache_op_and_role_effort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Case A: 1/2/1 예산, sct.extraction·중복 sources 제거, compact JSON, B2 120k, op, 역할 effort."""
    eng = RuleEngine()
    assert [eng.get_search_budget(t).draft_samples for t in (1, 2, 3)] == [1, 2, 1]
    assert (rc.DEFAULT_MAX_SNIPPET_CHARS, rc.DEFAULT_MAX_WHOLE_PROXY_CHARS) == (2500, 120_000)
    facts = {
        "ceo_pay_curr_usd": 20e6,
        "ceo_pay_sources": [{"doc_id": "D1"}],
        "tsr_sources": [{"tag": "ecd:TSR"}],
        "fact_sources": {"x": {"doc_id": "D1"}},
        "sct": {"confidence": "high", "peo_total_usd": 20e6, "extraction": {"rows": [1] * 500}},
    }
    ag, seen = _ag("AG-SOP", s.AgendaType.SAY_ON_PAY, facts), []

    def _caller(model: str, _sp: str, up: str, _t: float, _k: int) -> RawLLMResponse:
        seen.append(up)
        assert not any(
            k in up
            for k in ('"extraction"', '"fact_sources"', '"tsr_sources"', '"planned_queries"')
        )
        assert '"ceo_pay_curr_usd":20000000.0' in up
        out = _vd("AG-SOP", s.VoteChoice.AGAINST, 0.85).model_dump_json()
        return RawLLMResponse(out, model, 100, 40)

    cli = RealAgentLLMClient(callers={ModelRole.CLAUDE: _caller}, cache_dir=tmp_path)
    bgt = s.SearchBudget(max_search_turns=2, draft_samples=1, skip_investigation=False)
    plan = s.InvestigationPlan(
        agenda_id="AG-SOP",
        hypothesis="점검",
        required_evidence=["D1"],
        planned_queries=["q1"],
        mapped_rule_ids=["L1-COMP-01"],
        budget=bgt,
    )
    ev = s.EvidenceItem(doc_id="D1", section="SCT", page=1, kind="table", snippet="x" * 4000)
    cli.draft_votes(ag, plan, [ev], [], [], [{"rule_id": "L1-COMP-01"}])
    assert len(json.loads(seen[0])["evidences"][0]["content"]) < 2700
    cf = list(tmp_path.rglob("*.json"))
    assert len(cf) == 1 and json.loads(cf[0].read_text("utf-8"))["operation"] == "draft_votes"

    for v in ("CLAUDE_CLI_EFFORT", "CLAUDE_CLI_AGENT_EFFORT", "CLAUDE_CLI_AUDITOR_EFFORT"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("LLM_BACKEND", "claude_cli")
    cmds: list[list[str]] = []
    ok = json.dumps({"is_error": False, "subtype": "success", "result": "{}", "usage": {}}).encode()
    monkeypatch.setattr(
        cc.subprocess,
        "run",
        lambda cmd, **_kw: cmds.append(cmd) or SimpleNamespace(returncode=0, stdout=ok, stderr=b""),
    )
    monkeypatch.setattr(cc, "resolve_claude_executable", lambda explicit=None: ["claude"])
    cli2 = RealAgentLLMClient(cache_dir=tmp_path, use_cache=False)
    cli2.complete(ModelRole.CLAUDE, "s", "u")
    cli2.complete(ModelRole.GPT, "s", "u")
    assert "--effort" in cmds[0] and cmds[0][cmds[0].index("--effort") + 1] == "low"
    assert "--effort" not in cmds[1]


def test_short_circuit_and_redraft_preserves_split(tmp_path: Path) -> None:
    """신규 근거 0건 재탐색 단락 + REDRAFT 1샘플 시 이전 패스 불일치 단조 유지 (#150)."""
    base = SampleSecProvider().fetch_meeting("acorp")
    doc = s.DocumentChunk(doc_id="D1", section="S1", page=1, kind="section", text="hello")
    ag1 = _ag("AG-SC", s.AgendaType.DIRECTOR_ELECTION)
    m1 = base.model_copy(update={"documents": [doc], "agendas": [ag1]})
    calls, budgets = {"d": 0, "a": 0}, []

    class _NoNew(MockAgentLLMClient):
        def draft_votes(self, *a: Any, **kw: Any) -> list[s.VoteDraft]:
            calls["d"] += 1
            return super().draft_votes(*a, **kw)

        def audit_draft(self, *a: Any, **kw: Any) -> s.AuditResult:
            calls["a"] += 1
            return s.AuditResult(
                passed=False,
                failure_type=s.AuditFailureType.MISSING_EVIDENCE,
                repair_action=s.RepairAction.REPLAN_SEARCH,
                confidence=0.45,
                notes="없음",
                missing_queries=["zzzz_nonexistent_999"],
            )

    r1 = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_NoNew(), memory=LocalJsonMemoryStore(tmp_path / "m1")
    ).invoke({"meeting": m1, "agenda": ag1, "quality_gate": run_quality_gate(m1)})["result"]
    assert calls == {"d": 1, "a": 1} and r1.final_tier == s.Tier.TIER_1 and r1.judgment_deferred

    sh = _ag("AG-SH", s.AgendaType.SHAREHOLDER_PROPOSAL)
    m2 = base.model_copy(
        update={"documents": [*base.documents, doc], "agendas": [*base.agendas, sh]}
    )

    class _Split(MockAgentLLMClient):
        def draft_votes(self, *a: Any, **kw: Any) -> list[s.VoteDraft]:
            budgets.append((a[1] if len(a) > 1 else kw["plan"]).budget.draft_samples)
            if len(budgets) == 1:
                return [
                    _vd("AG-SH", s.VoteChoice.FOR, 0.8, 1),
                    _vd("AG-SH", s.VoteChoice.AGAINST, 0.75, 2),
                ]
            return [_vd("AG-SH", s.VoteChoice.FOR, 0.9, 1)]

        def audit_draft(self, *a: Any, **kw: Any) -> s.AuditResult:
            ok = len(budgets) > 1
            ft = s.AuditFailureType.NONE if ok else s.AuditFailureType.CONTRADICTION
            act = s.RepairAction.ACCEPT if ok else s.RepairAction.REDRAFT
            return s.AuditResult(
                passed=ok,
                failure_type=ft,
                repair_action=act,
                confidence=0.92 if ok else 0.5,
                notes="ok",
            )

    mem2 = LocalJsonMemoryStore(tmp_path / "m2")
    r2 = build_agenda_graph(rule_engine=RuleEngine(), llm=_Split(), memory=mem2).invoke(
        {"meeting": m2, "agenda": sh, "quality_gate": run_quality_gate(m2)}
    )["result"]
    assert budgets == [2, 1] and r2.final_tier == s.Tier.TIER_1 and r2.judgment_deferred
    assert r2.audit.confidence <= 0.50
    fin = [e for e in mem2.list_audit_logs(m2.meeting_id) if e.event == "tier_finalized"][-1]
    assert fin.detail["claims_count"] == 1 and fin.detail["min_sample_agreement"] == 0.5
