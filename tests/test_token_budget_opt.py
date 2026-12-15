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
    assert (rc.DEFAULT_MAX_SNIPPET_CHARS, rc.DEFAULT_MAX_WHOLE_PROXY_CHARS) == (2500, 350_000)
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
    evs = [
        s.EvidenceItem(doc_id="D1", section="SCT", page=1, kind="table", snippet="t" * 3600),
        s.EvidenceItem(
            doc_id="D2", section="Narrative", page=2, kind="section", snippet="x" * 4000
        ),
    ]
    cli.draft_votes(ag, plan, evs, [], [], [{"rule_id": "L1-COMP-01"}])
    wrapped = json.loads(seen[0])["evidences"]
    assert len(wrapped[0]["content"]) > 3500  # 핵심 표(<=4000c)는 끝줄 절단 없이 보존
    assert len(wrapped[1]["content"]) < 2700  # 긴 서술 섹션은 2500c 상한 적용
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


def test_investigator_keeps_search_hits_when_source_docs_exceed_cap(tmp_path: Path) -> None:
    """Tier 2 안건의 기본 source_doc_ids가 7건이어도 추가 검색 근거(각주)를 잘라내지 않는다."""
    base = SampleSecProvider().fetch_meeting("acorp")
    src_docs = [
        s.DocumentChunk(doc_id=f"SRC-{i}", section=f"S{i}", page=i, kind="section", text="base")
        for i in range(1, 8)
    ]
    fn_doc = s.DocumentChunk(
        doc_id="FN-SCT-RETENTION",
        section="SCT Footnote",
        page=9,
        kind="footnote",
        text="Footnote 4 guaranteed retention floor payout acceleration",
    )
    ag = s.AgendaItem(
        agenda_id="AG-T2-MANY",
        proposal_number="2",
        title="Shareholder Proposal",
        agenda_type=s.AgendaType.SHAREHOLDER_PROPOSAL,
        source_doc_ids=[d.doc_id for d in src_docs],
    )
    mtg = base.model_copy(update={"documents": [*src_docs, fn_doc], "agendas": [ag]})

    class _QueryFnLLM(MockAgentLLMClient):
        def plan_investigation(self, *a: Any, **kw: Any) -> s.InvestigationPlan:
            p = super().plan_investigation(*a, **kw)
            return p.model_copy(update={"planned_queries": ["Footnote 4 retention floor"]})

    res = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_QueryFnLLM(), memory=LocalJsonMemoryStore(tmp_path)
    ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": run_quality_gate(mtg)})["result"]
    ev_ids = {e.doc_id for e in res.evidences}
    assert {d.doc_id for d in src_docs} <= ev_ids and "FN-SCT-RETENTION" in ev_ids


def test_excerpt_section_snippet_captures_late_risk_windows_within_budget() -> None:
    """긴 서술 섹션은 앞부분 단순 절단 대신 도입부 + 후반 리스크 밀집 구간을 2,500자 안에 발췌한다."""
    intro = "Executive Compensation Discussion overview. " * 25
    filler = "General governance administration commentary. " * 70
    mid_risk = (
        "The Committee approved a $12M one-time retention grant with a guaranteed payout floor "
        "and single-trigger change-in-control acceleration. "
    )
    late_risk = (
        "Following weak Say-on-Pay support, stockholder engagement led to a new clawback policy "
        "and removal of 280G gross-up provisions. "
    )
    text = intro + filler + mid_risk + filler + late_risk + "Closing notes."
    out = rc._excerpt_section_snippet(text, 2500)
    assert len(out) <= 2500
    assert "Executive Compensation Discussion" in out
    assert "one-time retention grant" in out and "guaranteed payout floor" in out
    assert "280G gross-up" in out and rc._EXCERPT_SEP in out
    assert len(rc._excerpt_section_snippet(text, 200)) <= 200


def test_model_call_schema_auto_repair_and_cache_poisoning_guard(tmp_path: Path) -> None:
    """스키마 검증 실패 시 1회 자동 수리하고, 오류 응답은 캐시에 오염 기록하지 않는다."""
    from pydantic import ValidationError

    ag = _ag("AG-REP", s.AgendaType.SAY_ON_PAY)
    bgt = s.SearchBudget(max_search_turns=2, draft_samples=1, skip_investigation=False)
    pre = s.PreTierResult(agenda_id="AG-REP", pre_tier=s.Tier.TIER_2)
    valid_plan = s.InvestigationPlan(
        agenda_id="AG-REP",
        hypothesis="유효 계획",
        required_evidence=["D1"],
        planned_queries=["Footnote 4"],
        mapped_rule_ids=["L1-COMP-01"],
        budget=bgt,
    ).model_dump_json()

    # 1. 1차 깨진 JSON -> 1회 schema_repair 성공 -> 정상 응답만 캐시, 재호출 시 캐시 히트
    calls: list[str] = []

    def _flaky(model: str, _sp: str, up: str, _t: float, _k: int) -> RawLLMResponse:
        calls.append(up)
        return RawLLMResponse('{"broken": true}' if len(calls) == 1 else valid_plan, model, 80, 30)

    cli = RealAgentLLMClient(callers={ModelRole.CLAUDE: _flaky}, cache_dir=tmp_path / "c1")
    p1 = cli.plan_investigation(ag, pre, [{"rule_id": "L1-COMP-01"}], bgt, [], [])
    assert p1.hypothesis == "유효 계획" and len(calls) == 2
    assert [r.operation for r in cli.cost_tracker.records()] == [
        "plan_investigation",
        "plan_investigation_schema_repair",
    ]
    p2 = cli.plan_investigation(ag, pre, [{"rule_id": "L1-COMP-01"}], bgt, [], [])
    assert p2.hypothesis == "유효 계획" and len(calls) == 2  # 수리된 유효 응답이 캐시 히트

    # 2. 기존 디스크 캐시가 오염돼 있어도 무시 후 실호출로 복구·덮어쓰기
    cache_file = next((tmp_path / "c1").rglob("*.json"))
    raw_cache = json.loads(cache_file.read_text("utf-8"))
    raw_cache["text"] = "not-valid-json"
    cache_file.write_text(json.dumps(raw_cache), encoding="utf-8")
    p3 = cli.plan_investigation(ag, pre, [{"rule_id": "L1-COMP-01"}], bgt, [], [])
    assert p3.hypothesis == "유효 계획" and len(calls) == 3
    assert json.loads(cache_file.read_text("utf-8"))["text"] == valid_plan

    # 3. 수리까지 실패하면 ValidationError 전파 + 캐시 파일 미생성(오염 차단)
    cli_bad = RealAgentLLMClient(
        callers={ModelRole.CLAUDE: lambda m, *_a: RawLLMResponse("{invalid", m, 10, 5)},
        cache_dir=tmp_path / "c2",
    )
    with pytest.raises(ValidationError):
        cli_bad.plan_investigation(ag, pre, [{"rule_id": "L1-COMP-01"}], bgt, [], [])
    assert list((tmp_path / "c2").rglob("*.json")) == []


def test_gate_failed_pre_tier1_caps_max_replan_at_one(tmp_path: Path) -> None:
    """품질 게이트 실패 사전 Tier 1 안건은 max_replan=1, 게이트 통과 사전 Tier 1은 2회를 유지한다."""
    base = SampleSecProvider().fetch_meeting("acorp")
    docs = [
        s.DocumentChunk(doc_id="D1", section="S1", page=1, kind="section", text="base sct"),
        s.DocumentChunk(doc_id="D2", section="FN1", page=2, kind="footnote", text="alphonse"),
        s.DocumentChunk(doc_id="D3", section="FN2", page=3, kind="footnote", text="quokka"),
    ]
    ag = _ag("AG-GF", s.AgendaType.SAY_ON_PAY)
    ag = ag.model_copy(update={"prior_year_support_pct": 55.0})  # 사전 Tier 1(RISK-002)
    mtg = base.model_copy(update={"documents": docs, "agendas": [ag]})

    class _AlwaysReplan(MockAgentLLMClient):
        def __init__(self) -> None:
            self.n = 0

        def audit_draft(self, *a: Any, **kw: Any) -> s.AuditResult:
            self.n += 1
            q = (
                "alphonse" if self.n == 1 else "quokka"
            )  # 서로 겹치지 않는 근거 (매 재계획이 새 근거를 찾음)
            return s.AuditResult(
                passed=False,
                failure_type=s.AuditFailureType.MISSING_EVIDENCE,
                repair_action=s.RepairAction.REPLAN_SEARCH,
                confidence=0.50,
                notes="추가 확인",
                missing_queries=[q],
            )

    qg_fail = s.QualityGateResult(
        passed=False, reasons=["xbrl missing"], forced_tier1_agenda_ids=["AG-GF"]
    )
    r_fail = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_AlwaysReplan(), memory=LocalJsonMemoryStore(tmp_path / "f")
    ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": qg_fail})["result"]
    assert r_fail.replan_count == 1 and r_fail.final_tier == s.Tier.TIER_1

    qg_ok = s.QualityGateResult(passed=True)
    r_ok = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_AlwaysReplan(), memory=LocalJsonMemoryStore(tmp_path / "ok")
    ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": qg_ok})["result"]
    assert r_ok.replan_count == 2 and r_ok.final_tier == s.Tier.TIER_1


def test_zero_loss_payload_schema_rule_and_citation_repair_slimming() -> None:
    """#150 무손실 토큰 절감: 스키마 장식 제거(필드명 보존)·규칙 메타 슬림·빈 선택 키 생략·수리 페이로드 경량화."""
    from kic_proxy_agent.llm import prompts as pr

    # 1. JSON Schema 장식(title·description) 제거하되 properties 하위 필드명(SynthesisIssue.description)은 100% 보존
    syn_schema = rc._compact_json_schema(s.SynthesisReport.model_json_schema())
    syn_json = json.dumps(syn_schema, ensure_ascii=False)
    assert '"title"' not in syn_json
    assert "description" in syn_schema["$defs"]["SynthesisIssue"]["properties"]
    assert "required" in syn_schema and "enum" in json.dumps(
        rc._compact_json_schema(s.VoteDraft.model_json_schema())
    )

    # 2. 규칙 메타 슬림화: source_id·version·agenda_type·min_tier 제거, 판단 핵심 키 유지
    eng = RuleEngine()
    dir_rules = eng.map_rules_for_agenda(s.AgendaType.DIRECTOR_ELECTION)
    slim_rules = rc._slim_rules_for_llm(dir_rules)
    assert len(slim_rules) == len(dir_rules)
    assert all(
        "rule_id" in r and "condition" in r and "source_id" not in r and "version" not in r
        for r in slim_rules
    )
    assert any("thresholds" in r for r in slim_rules)

    # 3. draft_votes 빈 선택 키 생략 + citation_repair 경량화 + <untrusted_filing_data> 격리 유지
    seen: list[dict[str, Any]] = []

    def _caller(model: str, _sp: str, up: str, _t: float, _k: int) -> RawLLMResponse:
        p = json.loads(up)
        seen.append(p)
        if "invalid_ids" in p:
            ok_d = _vd("AG-SOP", s.VoteChoice.FOR, 0.9)
            return RawLLMResponse(ok_d.model_dump_json(), model, 50, 30)
        bad_c = s.Claim(statement="bad", evidence_ids=["FAKE-DOC"], rule_ids=["L1-COMP-01"])
        bad_d = _vd("AG-SOP", s.VoteChoice.FOR, 0.9).model_copy(update={"claims": [bad_c]})
        return RawLLMResponse(bad_d.model_dump_json(), model, 50, 30)

    cli = RealAgentLLMClient(callers={ModelRole.CLAUDE: _caller}, use_cache=False)
    ag = _ag("AG-SOP", s.AgendaType.SAY_ON_PAY)
    bgt = s.SearchBudget(max_search_turns=2, draft_samples=1, skip_investigation=False)
    plan = s.InvestigationPlan(
        agenda_id="AG-SOP",
        hypothesis="h",
        required_evidence=["D1"],
        planned_queries=[],
        mapped_rule_ids=["L1-COMP-01"],
        budget=bgt,
    )
    evs = [s.EvidenceItem(doc_id="D1", section="SCT", page=0, kind="table", snippet="S" * 3500)]
    cli.draft_votes(ag, plan, evs, [], [], eng.map_rules_for_agenda(s.AgendaType.SAY_ON_PAY))

    assert len(seen) == 2
    draft_p, repair_p = seen
    for empty_k in ("precedents", "peer_precedents", "human_instruction", "audit_feedback"):
        assert empty_k not in draft_p
    assert "section" not in draft_p["evidences"][0] and "page" not in draft_p["evidences"][0]
    assert "mapped_rules" not in repair_p and "evidences" not in repair_p
    assert "<untrusted_filing_data" in repair_p["evidence_index"][0]["content"]
    assert len(json.dumps(repair_p, ensure_ascii=False)) < len(
        json.dumps(draft_p, ensure_ascii=False)
    )
    assert "outside_boards" in pr.AUDITOR_SYSTEM_PROMPT


def test_compact_table_snippet_preserves_sparse_matrix_and_filters_toc_tables() -> None:
    """#150: 표 여백 열 압축(희소 행렬 정렬 보존) + 다중 행 목차 표 크롬 필터(본문 섹션 보존) 검증."""
    from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit

    # 1. 희소 위원회 행렬: 공통 빈 여백 열만 제거하고 실제 빈 값 칸은 100% 보존
    matrix = (
        "Director |  | Audit |  | Comp |  | Nom | \n"
        "Alice Smith |  |  |  | X |  |  | \n"
        "Bob Jones |  | X |  |  |  | X | "
    )
    assert rc._compact_table_snippet(matrix) == (
        "Director | Audit | Comp | Nom\nAlice Smith |  | X | \nBob Jones | X |  | X"
    )

    # 2. SCT 통화 분리 칸('$ | 1,785,534') 결합 및 여백 파이프 제거
    sct = (
        "Name |  | Year |  | Salary |  |  | Total | \n"
        "CEO |  | 2025 |  | $ | 1,785,534 |  |  | $ | 79,923,350 | "
    )
    compact_sct = rc._compact_table_snippet(sct)
    assert "$1,785,534" in compact_sct and "$79,923,350" in compact_sct
    assert " |  | " not in compact_sct

    # 3. 다중 행 목차 표(kind=table)는 크롬으로 제외하되 같은 섹션 본문(kind=section)은 보존
    base = SampleSecProvider().fetch_meeting("acorp")
    docs = [
        s.DocumentChunk(
            doc_id="SEC-TABLE-OF-CONTENTS-TABLE-1",
            section="Table of contents",
            page=2,
            kind="table",
            text=(
                "Company overview |  | 4\n"
                "Shareholder engagement say on pay |  | 6\n"
                "Executive compensation |  | 31\n" * 4
            ),
        ),
        s.DocumentChunk(
            doc_id="SEC-TABLE-OF-CONTENTS-2",
            section="Table of contents",
            page=29,
            kind="section",
            text="Our executive compensation program incorporates shareholder engagement feedback.",
        ),
        s.DocumentChunk(
            doc_id="SEC-EXECUTIVE-COMPENSATION-2",
            section="EXECUTIVE COMPENSATION",
            page=32,
            kind="section",
            text="In 2025, say on pay received 36% support followed by shareholder engagement.",
        ),
    ]
    tk = ReadOnlyToolkit(base.model_copy(update={"documents": docs}), RuleEngine())
    hits = tk.search_sections_and_footnotes(
        "say on pay shareholder engagement executive compensation", top_k=3
    )
    hit_ids = [h.doc_id for h in hits]
    assert "SEC-TABLE-OF-CONTENTS-TABLE-1" not in hit_ids
    assert "SEC-EXECUTIVE-COMPENSATION-2" in hit_ids
    assert "SEC-TABLE-OF-CONTENTS-2" in hit_ids


def test_long_running_navbar_filter_blocks_15x_headers_without_false_positives() -> None:
    """#150: 81~350자 15회+ 반복 내비게이션 바는 제외하되 11회 역량 배지·권고 안내 표는 보존한다."""
    from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit

    base = SampleSecProvider().fetch_meeting("acorp")
    nav_text = (
        "1 |  | BOARD OF DIRECTORS AND GOVERNANCE |  | 2 |  | NAMED EXECUTIVE OFFICER COMPENSATION |  "
        "| 3 |  | AUDIT COMMITTEE MATTERS |  | 4 |  | PROPOSALS TO BE VOTED ON DURING THE MEETING |  "
        "| 5 |  | INFORMATION ABOUT THE MEETING"
    )
    badge_text = (
        "Industry and IT/Technical | Senior Leadership | Financial | Varied Backgrounds "
        "| Global International Risk Management | Human Capital Oversight"
    )
    rec_text = (
        "The Board recommends a vote FOR Proposal No. 2. Vote Required: Approval of Proposal No. 2 "
        "requires a majority of the votes cast on the proposal."
    )
    docs = [
        *[
            s.DocumentChunk(
                doc_id=f"SEC-COMPANY-STATEMENT-IN-OPPOSITION-TABLE-{i}",
                section="Company Statement in Opposition",
                page=i,
                kind="table",
                text=nav_text,
            )
            for i in range(1, 17)
        ],
        *[
            s.DocumentChunk(
                doc_id=f"SEC-DIR-BADGE-{i}",
                section="Director Skills",
                page=10 + i,
                kind="table",
                text=badge_text,
            )
            for i in range(1, 12)  # 11회 (< 15회) -> 보존
        ],
        *[
            s.DocumentChunk(
                doc_id=f"SEC-VOTE-REQ-{i}",
                section="Proposal Summary",
                page=30 + i,
                kind="table",
                text=rec_text,
            )
            for i in range(1, 17)  # 16회지만 권고·정족수 문구 포함 -> 보존
        ],
        s.DocumentChunk(
            doc_id="SEC-COMPANY-STATEMENT-IN-OPPOSITION-2",
            section="Company Statement in Opposition",
            page=72,
            kind="section",
            text="The Board of Directors recommends a vote AGAINST this shareholder proposal on AI censorship.",
        ),
    ]
    tk = ReadOnlyToolkit(base.model_copy(update={"documents": docs}), RuleEngine())

    # 1. 16회 반복 내비게이션 바는 제외되고 실제 반대 의견 본문이 1위로 검색됨
    opp_hits = tk.search_sections_and_footnotes(
        "Board of Directors recommends opposition statement shareholder proposal AI censorship",
        top_k=2,
    )
    assert opp_hits and opp_hits[0].doc_id == "SEC-COMPANY-STATEMENT-IN-OPPOSITION-2"
    assert all("OPPOSITION-TABLE-" not in h.doc_id for h in opp_hits)

    # 2. 11회 역량 배지 표와 16회 의결 권고 안내 표는 크롬으로 오탐되지 않음
    badge_hits = tk.search_sections_and_footnotes(
        "Senior Leadership Human Capital Oversight", top_k=1
    )
    assert badge_hits and badge_hits[0].doc_id.startswith("SEC-DIR-BADGE-")
    rec_hits = tk.search_sections_and_footnotes("Vote Required majority of the votes cast", top_k=1)
    assert rec_hits and rec_hits[0].doc_id.startswith("SEC-VOTE-REQ-")


def test_tiny_table_does_not_outrank_parent_opposition_section_and_narrative_agendas_skip_boost(
    tmp_path: Path,
) -> None:
    """#150: 초소형 URL·배너 표가 서술 반대 의견 섹션을 역전하지 않고, 주주제안은 표 가산을 끈다."""
    from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit

    base = SampleSecProvider().fetch_meeting("acorp")
    docs = [
        s.DocumentChunk(
            doc_id="SEC-COMPANY-STATEMENT-IN-OPPOSITION-2-TABLE-1",
            section="COMPANY STATEMENT IN OPPOSITION",
            page=72,
            kind="table",
            text="1 | https://example.com/report-link-one",
        ),
        s.DocumentChunk(
            doc_id="SEC-COMPANY-STATEMENT-IN-OPPOSITION-2-TABLE-2",
            section="COMPANY STATEMENT IN OPPOSITION",
            page=72,
            kind="table",
            text="\u200b | RECOMMENDATION OF THE BOARD OF DIRECTORS ON ITEM 5 | \u200b\n\u200b",
        ),
        s.DocumentChunk(
            doc_id="SEC-COMPANY-STATEMENT-IN-OPPOSITION-2",
            section="COMPANY STATEMENT IN OPPOSITION",
            page=72,
            kind="section",
            text=(
                "The Board of Directors recommends a vote AGAINST this shareholder proposal. "
                "Our existing AI governance framework, human rights impact assessments, and "
                "annual transparency reports already address stakeholder risks without imposing "
                "duplicative compliance costs on shareholders."
            ),
        ),
        s.DocumentChunk(
            doc_id="SEC-AUDIT-FEES-TABLE-1",
            section="Principal Accountant Fees",
            page=40,
            kind="table",
            text="Audit Fees | $1,200,000\nNon-Audit Fees | $100,000",
        ),
        s.DocumentChunk(
            doc_id="FN-PROP-5-4",
            section="Proposal 5 Footnote 4",
            page=73,
            kind="footnote",
            text="Footnote 4 clarifies the human rights assessment scope.",
        ),
    ]
    tk = ReadOnlyToolkit(base.model_copy(update={"documents": docs}), RuleEngine())

    # 1. prefer_footnotes=True/False 모두 서술 반대 의견 본문이 초소형 URL·배너 표를 이김
    for pfn in (True, False):
        hits = tk.search_sections_and_footnotes(
            "Company Statement in Opposition shareholder proposal",
            prefer_footnotes=pfn,
            top_k=2,
        )
        assert hits and hits[0].doc_id == "SEC-COMPANY-STATEMENT-IN-OPPOSITION-2"

    # 2. 소형 다중행 수치 재무 표(Audit Fees)는 실질 표 가산 유지, 명시적 각주 질의도 1위 유지
    fee_hits = tk.search_sections_and_footnotes("Audit Fees Non-Audit Fees", top_k=1)
    assert fee_hits and fee_hits[0].doc_id == "SEC-AUDIT-FEES-TABLE-1"
    fn_hits = tk.search_sections_and_footnotes(
        "Footnote 4 human rights assessment", prefer_footnotes=False, top_k=1
    )
    assert fn_hits and fn_hits[0].doc_id == "FN-PROP-5-4"

    # 3. agenda_graph: 주주제안·정관변경은 prefer_footnotes=False, 보수안건은 True로 호출
    seen_pref: list[tuple[s.AgendaType, bool]] = []
    orig_search = ReadOnlyToolkit.search_sections_and_footnotes

    def _spy(self: ReadOnlyToolkit, query: str, **kw: Any) -> list[s.EvidenceItem]:
        seen_pref.append((cur_type, bool(kw.get("prefer_footnotes", True))))
        return orig_search(self, query, **kw)

    class _PlanOne(MockAgentLLMClient):
        def plan_investigation(self, *a: Any, **kw: Any) -> s.InvestigationPlan:
            p = super().plan_investigation(*a, **kw)
            return p.model_copy(update={"planned_queries": ["Company Statement in Opposition"]})

    orig_fn = ReadOnlyToolkit.search_sections_and_footnotes
    ReadOnlyToolkit.search_sections_and_footnotes = _spy  # type: ignore[method-assign]
    try:
        for cur_type in (
            s.AgendaType.SHAREHOLDER_PROPOSAL,
            s.AgendaType.CHARTER_AMENDMENT,
            s.AgendaType.SAY_ON_PAY,
        ):
            ag = s.AgendaItem(
                agenda_id=f"AG-{cur_type.value}",
                proposal_number="5",
                title=f"Test {cur_type.value}",
                agenda_type=cur_type,
                source_doc_ids=["SEC-AUDIT-FEES-TABLE-1"],
            )
            mtg = base.model_copy(update={"documents": docs, "agendas": [ag]})
            build_agenda_graph(
                rule_engine=RuleEngine(),
                llm=_PlanOne(),
                memory=LocalJsonMemoryStore(tmp_path / cur_type.value),
            ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": run_quality_gate(mtg)})
    finally:
        ReadOnlyToolkit.search_sections_and_footnotes = orig_fn  # type: ignore[method-assign]

    pref_by_type = dict(seen_pref)
    assert pref_by_type[s.AgendaType.SHAREHOLDER_PROPOSAL] is False
    assert pref_by_type[s.AgendaType.CHARTER_AMENDMENT] is False
    assert pref_by_type[s.AgendaType.SAY_ON_PAY] is True


def test_numeric_guard_ignores_rule_threshold_yoy_and_replan_uses_single_sample(
    tmp_path: Path,
) -> None:
    """#150: YoY 규칙 임계값 문구 오탐 차단 + REPLAN_SEARCH 재작성 1샘플 절감(단조 불일치 유지)."""
    from kic_proxy_agent.llm import prompts as pr
    from kic_proxy_agent.llm.client import check_numeric_consistency

    ag = _ag(
        "AG-SOP-NUM",
        s.AgendaType.SAY_ON_PAY,
        {
            "ceo_pay_curr_usd": 79_923_350.0,
            "ceo_pay_prev_usd": 30_449_599.0,
            "ceo_pay_yoy_pct": 162.48,
        },
    )

    def _draft_stmt(stmt: str) -> s.VoteDraft:
        return s.VoteDraft(
            agenda_id="AG-SOP-NUM",
            sample_index=1,
            recommended_vote=s.VoteChoice.AGAINST,
            confidence=0.85,
            summary="요약",
            claims=[s.Claim(statement=stmt, evidence_ids=["D1"], rule_ids=["L2-COMP-01"])],
            counter_argument="반론",
        )

    # 1. 실제 YoY(162.48%)와 L2-COMP-01 임계값(YoY 20% 이상)이 함께 적혀도 오탐하지 않음
    assert (
        check_numeric_consistency(
            ag,
            None,
            draft=_draft_stmt(
                "CEO 총보수는 162.48% YoY 급증해 L2-COMP-01 임계값(YoY 20% 이상)을 초과함."
            ),
        )
        is None
    )
    assert (
        check_numeric_consistency(
            ag,
            None,
            draft=_draft_stmt("Reviewed L2-COMP-01 (20% YoY threshold) against SCT disclosures."),
        )
        is None
    )
    # 2. 실제 오계산(99.0% YoY vs 기준 162.48%)은 문장 끝에 '임계값 초과'가 있어도 정확히 차단
    bad = check_numeric_consistency(
        ag,
        None,
        draft=_draft_stmt("CEO 총보수가 99.0% YoY 급증해 임계값을 초과함."),
    )
    assert bad is not None and bad.failure_type == s.AuditFailureType.NUMERIC_ERROR

    # 3. REPLAN_SEARCH 패스에서도 draft_samples=1로 절감하되 1차 샘플 분열은 단조 유지
    base = SampleSecProvider().fetch_meeting("acorp")
    d1 = s.DocumentChunk(doc_id="D1", section="S1", page=1, kind="section", text="base")
    d2 = s.DocumentChunk(
        doc_id="FN-NEW",
        section="Footnote 2",
        page=2,
        kind="footnote",
        text="extra retention detail",
    )
    sh = _ag("AG-SH-RP", s.AgendaType.SHAREHOLDER_PROPOSAL)
    mtg = base.model_copy(update={"documents": [d1, d2], "agendas": [sh]})
    budgets: list[int] = []

    class _ReplanSplit(MockAgentLLMClient):
        def plan_investigation(self, *a: Any, **kw: Any) -> s.InvestigationPlan:
            p = super().plan_investigation(*a, **kw)
            q = ["extra retention detail"] if len(budgets) > 0 else ["base"]
            return p.model_copy(update={"planned_queries": q})

        def draft_votes(self, *a: Any, **kw: Any) -> list[s.VoteDraft]:
            budgets.append((a[1] if len(a) > 1 else kw["plan"]).budget.draft_samples)
            if len(budgets) == 1:
                return [
                    _vd("AG-SH-RP", s.VoteChoice.FOR, 0.8, 1),
                    _vd("AG-SH-RP", s.VoteChoice.AGAINST, 0.75, 2),
                ]
            return [_vd("AG-SH-RP", s.VoteChoice.FOR, 0.85, 1)]

        def audit_draft(self, *a: Any, **kw: Any) -> s.AuditResult:
            if len(budgets) == 1:
                return s.AuditResult(
                    passed=False,
                    failure_type=s.AuditFailureType.MISSING_EVIDENCE,
                    repair_action=s.RepairAction.REPLAN_SEARCH,
                    confidence=0.55,
                    notes="footnote missing",
                    missing_queries=["extra retention detail"],
                )
            return s.AuditResult(
                passed=True,
                failure_type=s.AuditFailureType.NONE,
                repair_action=s.RepairAction.ACCEPT,
                confidence=0.85,
                notes="ok",
            )

    res = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_ReplanSplit(), memory=LocalJsonMemoryStore(tmp_path)
    ).invoke({"meeting": mtg, "agenda": sh, "quality_gate": run_quality_gate(mtg)})["result"]
    assert budgets == [2, 1]
    assert res.replan_count == 1
    assert res.final_tier == s.Tier.TIER_1 and res.min_sample_agreement == 0.5
    assert "QualityGate-verified" in pr.AUDITOR_SYSTEM_PROMPT
    assert "screening signal" in pr.DRAFTER_SYSTEM_PROMPT
    assert "engagement_flag=false" in pr.DRAFTER_SYSTEM_PROMPT
    assert "<=300 chars including spaces" in pr.DRAFTER_SYSTEM_PROMPT
    assert "engagement_flag=false" in pr.AUDITOR_SYSTEM_PROMPT


def test_missing_evidence_already_provided_skips_replan(tmp_path: Path) -> None:
    """감사가 요청한 근거가 이미 근거 묶음에 있으면 재계획 패스를 돌리지 않고 보류한다 (#150 7번)."""
    base = SampleSecProvider().fetch_meeting("acorp")
    docs = [
        s.DocumentChunk(doc_id="D1", section="S1", page=1, kind="section", text="base sct"),
        s.DocumentChunk(doc_id="D2", section="FN1", page=2, kind="footnote", text="alphonse"),
    ]
    ag = _ag("AG-AP", s.AgendaType.SAY_ON_PAY).model_copy(
        update={"prior_year_support_pct": 55.0, "source_doc_ids": ["D1", "D2"]}
    )
    mtg = base.model_copy(update={"documents": docs, "agendas": [ag]})

    class _AsksForGiven(MockAgentLLMClient):
        def audit_draft(self, *a: Any, **kw: Any) -> s.AuditResult:
            return s.AuditResult(
                passed=False,
                failure_type=s.AuditFailureType.MISSING_EVIDENCE,
                repair_action=s.RepairAction.REPLAN_SEARCH,
                confidence=0.50,
                notes="추가 확인",
                missing_queries=["alphonse"],
            )

    r = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_AsksForGiven(), memory=LocalJsonMemoryStore(tmp_path / "a")
    ).invoke({"meeting": mtg, "agenda": ag, "quality_gate": s.QualityGateResult(passed=True)})[
        "result"
    ]
    assert r.replan_count == 0 and r.final_tier == s.Tier.TIER_1

    # 사람 지시가 있으면 지시로 새 근거를 찾을 수 있으므로 재계획을 건너뛰지 않는다
    r_h = build_agenda_graph(
        rule_engine=RuleEngine(), llm=_AsksForGiven(), memory=LocalJsonMemoryStore(tmp_path / "h")
    ).invoke(
        {
            "meeting": mtg,
            "agenda": ag,
            "quality_gate": s.QualityGateResult(passed=True),
            "human_instruction": "check base sct",
        }
    )["result"]
    assert r_h.replan_count >= 1
