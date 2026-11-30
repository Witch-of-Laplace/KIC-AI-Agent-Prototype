"""코드 전수 검증에서 발굴한 충돌·버그 6건 회귀 TDD."""

from __future__ import annotations

from pathlib import Path

from eval.benchmark import anonymize_meeting_for_eval, run_agenda_eval
from eval.evaluate_labels import export_label_template
from eval.label_schema import DirectorLabel, score_director_extraction
from eval.npx_matcher import match_npx_to_agendas
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.real_client import RealAgentLLMClient
from kic_proxy_agent.llm.runtime import ModelRole, RawLLMResponse
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    LessonMemory,
    MeetingBundle,
    NpxVoteRecord,
    Precedent,
    PrecedentStatus,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _dir_ag(aid: str, name: str) -> AgendaItem:
    return AgendaItem(
        agenda_id=aid,
        proposal_number=aid,
        title=f"Election of Director: {name}",
        agenda_type=AgendaType.DIRECTOR_ELECTION,
        extracted_facts={"director_name": name},
        source_doc_ids=["S1"],
    )


def _npx_dir(desc: str, vote: VoteChoice) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name="ESTEE LAUDER",
        cik="0001001250",
        meeting_date="2025-11-14",
        proposal_desc=desc,
        agenda_type=AgendaType.DIRECTOR_ELECTION,
        kic_vote=vote,
        filing_year=2026,
    )


def test_same_surname_directors_match_without_float_precision_drop() -> None:
    # 0.95 - 0.85 == 0.09999999999999998 < 0.10 부동소수점 함정 회귀 검증
    doc = DocumentChunk(doc_id="S1", section="Directors", page=1, kind="section", text="Board.")
    mtg = MeetingBundle(
        meeting_id="MTG-EL",
        cik="0001001250",
        company_name="Estee Lauder",
        ticker="EL",
        meeting_date="2025-11-14",
        filing_url="https://www.sec.gov/Archives/edgar/data/1001250/def14a.htm",
        filing_hash="sha256:el",
        collected_at="2025-10-01T00:00:00Z",
        documents=[doc],
        agendas=[_dir_ag("1A", "Jane Lauder"), _dir_ag("1B", "William P. Lauder")],
    )
    recs = [
        _npx_dir("1a. Elect Director Jane Lauder", VoteChoice.FOR),
        _npx_dir("1b. Elect Director William P. Lauder", VoteChoice.AGAINST),
    ]
    matches = match_npx_to_agendas(recs, mtg)
    assert [m.agenda_id for m in matches] == ["1A", "1B"] and all(m.matched for m in matches)


def test_confirmed_lesson_not_overwritten_and_eval_isolates_meetings(tmp_path: Path) -> None:
    eng = RuleEngine()
    mem = LocalJsonMemoryStore(base_dir=tmp_path / "mem")
    mem.save_lesson(
        LessonMemory(
            lesson_id="LES-say_on_pay-FN",
            agenda_type=AgendaType.SAY_ON_PAY,
            trigger="auditor_failure",
            lesson_text="확정 교훈 보존",
            confirmed_by_human=True,
        )
    )
    acorp = SampleSecProvider().fetch_meeting("acorp")
    sop = next(a for a in acorp.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    build_agenda_graph(rule_engine=eng, llm=MockAgentLLMClient(), memory=mem).invoke(
        {"meeting": acorp, "agenda": sop, "quality_gate": run_quality_gate(acorp)}
    )
    by_id = {ls.lesson_id: ls for ls in mem.query_lessons(AgendaType.SAY_ON_PAY)}
    assert by_id["LES-say_on_pay-FN"].confirmed_by_human is True
    assert by_id["LES-say_on_pay-FN"].lesson_text == "확정 교훈 보존"

    a2 = acorp.model_copy(update={"meeting_id": "MTG-A2", "cik": "0009999999"})
    labels = {f"{m.meeting_id}:{sop.agenda_id}": VoteChoice.FOR for m in (acorp, a2)}
    _, cases = run_agenda_eval([acorp, a2], labels, llm=MockAgentLLMClient(), anonymize=False)
    assert cases[0].llm_calls == cases[1].llm_calls


def test_anonymize_masks_meeting_id_and_whole_proxy_truncates() -> None:
    masked = anonymize_meeting_for_eval(SampleSecProvider().fetch_meeting("acorp"))
    assert "ACORP" not in masked.meeting_id and "2026" not in masked.meeting_id

    seen: list[str] = []

    def _caller(model: str, sp: str, up: str, temp: float, max_tok: int) -> RawLLMResponse:
        seen.append(up)
        return RawLLMResponse('{"AG-01": "for"}', model, 10, 5, False, "anthropic")

    cli = RealAgentLLMClient(callers={ModelRole.CLAUDE: _caller}, use_cache=False)
    assert cli.call_whole_proxy("X" * 500_000, max_prompt_chars=500) == {"AG-01": "for"}
    assert len(seen[0]) <= 500


def test_labels_peo_name_year_accent_empty_evidence_and_cik_padding(tmp_path: Path) -> None:
    lb = [
        DirectorLabel(
            cik="0001001250", year=2026, director_name="Stéphane de La Faverie", outside_boards=1
        )
    ]
    preds = {("0001001250", 2026, "Stephane de La Faverie"): {"outside_boards": 1}}
    assert score_director_extraction(lb, preds)["accuracy_pct"] == 100.0

    bdir = tmp_path / "batch"
    bdir.mkdir()
    doc = DocumentChunk(doc_id="SEC-SCT-1", section="SCT", page=1, kind="table", text="SCT.")
    row = {"name": "Timothy D. Cook", "year": 2025, "values": {"total": {"amount": 15_000_000.0}}}
    sct = {"peo_total_usd": 15_000_000.0, "doc_ids": ["SEC-SCT-1"], "extraction": {"rows": [row]}}
    sop = AgendaItem(
        agenda_id="AG-1",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        extracted_facts={"sct": sct},
        source_doc_ids=["SEC-SCT-1"],
    )
    prior = Precedent(
        precedent_id="P1",
        company_cik="0000320193",
        company_name="Apple",
        year=2024,
        agenda_type=AgendaType.SAY_ON_PAY,
        vote=VoteChoice.AGAINST,
        status=PrecedentStatus.CANDIDATE,
        rationale="",
    )
    mtg = MeetingBundle(
        meeting_id="MTG-1",
        cik="320193",
        company_name="Apple Inc.",
        ticker="AAPL",
        meeting_date="2025-02-25",
        filing_url="https://www.sec.gov/Archives/edgar/data/320193/def14a.htm",
        filing_hash="sha256:1",
        collected_at="2025-01-10T00:00:00Z",
        documents=[doc],
        agendas=[sop],
        prior_kic_votes=[prior],
    )
    (bdir / "320193_latest.meeting.json").write_text(mtg.model_dump_json(), encoding="utf-8")
    draft = export_label_template(bdir, tmp_path / "draft.json")
    assert draft.comp_labels[0].peo_name == "Timothy D. Cook" and draft.comp_labels[0].year == 2025

    eng, mock = RuleEngine(), MockAgentLLMClient()
    empty_sop = sop.model_copy(update={"source_doc_ids": []})
    pre = eng.evaluate_pre_tier(mtg, empty_sop, run_quality_gate(mtg))
    plan = mock.plan_investigation(empty_sop, pre, [], eng.get_search_budget(1), [], [])
    assert mock.draft_votes(empty_sop, plan, [], [], [], [])[0].claims
    out = build_agenda_graph(
        rule_engine=eng, llm=mock, memory=LocalJsonMemoryStore(base_dir=tmp_path / "m2")
    ).invoke({"meeting": mtg, "agenda": sop, "quality_gate": run_quality_gate(mtg)})
    assert int(out["result"].final_tier) == 1


def test_non_numeric_fee_ratio_no_planner_rules_and_drafter_cik_norm(tmp_path: Path) -> None:
    """비수치 비감사 비율 방어·Planner 비활성 triggered 규칙 유지·Drafter 정규화 CIK 조회 검증."""
    from eval.benchmark import B2_PRIME_CONFIG
    from kic_proxy_agent.llm.client import check_numeric_consistency

    aud_ag = AgendaItem(
        agenda_id="AG-AUD",
        proposal_number="2",
        title="Ratify Auditor",
        agenda_type=AgendaType.AUDITOR_RATIFICATION,
        extracted_facts={
            "audit_fees_usd": 100.0,
            "non_audit_fees_usd": 20.0,
            "non_audit_fee_ratio": "45%",
        },
        source_doc_ids=["D1"],
    )
    assert check_numeric_consistency(aud_ag, None) is None

    doc = DocumentChunk(doc_id="D1", section="Audit", page=1, kind="table", text="Audit fees.")
    mtg = MeetingBundle(
        meeting_id="MTG-AUD",
        cik="320193",
        company_name="Apple Inc.",
        ticker="AAPL",
        meeting_date="2026-02-25",
        filing_url="https://www.sec.gov/Archives/edgar/data/320193/def14a.htm",
        filing_hash="sha256:aud",
        collected_at="2026-01-10T00:00:00Z",
        is_proxy_contest=True,
        documents=[doc],
        agendas=[aud_ag],
    )
    mem = LocalJsonMemoryStore(base_dir=tmp_path / "m3")
    mem.save_precedent(
        Precedent(
            precedent_id="PREC-2025-AAPL-AUD",
            company_cik="0000320193",
            company_name="Apple Inc.",
            year=2025,
            agenda_type=AgendaType.AUDITOR_RATIFICATION,
            vote=VoteChoice.FOR,
            status=PrecedentStatus.CONFIRMED,
            rationale="비감사 비율 기준 충족",
        )
    )
    eng, mock = RuleEngine(), MockAgentLLMClient()
    out = build_agenda_graph(
        rule_engine=eng, llm=mock, memory=mem, ablation=B2_PRIME_CONFIG
    ).invoke({"meeting": mtg, "agenda": aud_ag, "quality_gate": run_quality_gate(mtg)})
    res = out["result"]
    assert "RISK-001" in res.plan.mapped_rule_ids
    assert "PREC-2025-AAPL-AUD" in res.selected_draft.cited_precedent_ids
