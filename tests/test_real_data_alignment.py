"""실데이터 안건 그래프·Mock LLM 정합성 회귀 테스트 (N-PX 후보 선례·다수결 순서·전 안건 유형)."""

from __future__ import annotations

from pathlib import Path

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm import MockAgentLLMClient
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    MeetingBundle,
    Precedent,
    PrecedentStatus,
    Tier,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _ag(aid: str, title: str, kind: AgendaType, doc_id: str, **kw) -> AgendaItem:
    return AgendaItem(
        agenda_id=aid,
        proposal_number=aid,
        title=title,
        agenda_type=kind,
        source_doc_ids=[doc_id],
        **kw,
    )


def _mtg(
    agendas: list[AgendaItem], docs: list[DocumentChunk], priors: list[Precedent] | None = None
) -> MeetingBundle:
    return MeetingBundle(
        meeting_id="MTG-REAL-ALIGN",
        cik="0000320193",
        company_name="Apple Inc.",
        ticker="AAPL",
        meeting_date="2026-02-24",
        filing_url="https://www.sec.gov/Archives/edgar/data/320193/aapl-20260109.htm",
        filing_hash="sha256:test",
        collected_at="2026-01-10T00:00:00Z",
        kic_holding_weight_bps=8.0,
        documents=docs,
        agendas=agendas,
        prior_kic_votes=priors or [],
    )


def test_candidate_precedent_tier1_and_majority_draft_order(tmp_path: Path) -> None:
    sop = _ag("2", "Say on Pay", AgendaType.SAY_ON_PAY, "SEC-SCT", prior_year_support_pct=92.0)
    cand = Precedent(
        precedent_id="NPX-25-5",
        company_cik="0000320193",
        company_name="APPLE INC.",
        year=2025,
        agenda_type=AgendaType.SAY_ON_PAY,
        vote=VoteChoice.AGAINST,
        status=PrecedentStatus.CANDIDATE,
        rationale="",
    )
    doc = DocumentChunk(
        doc_id="SEC-SCT", section="SCT", page=10, kind="table", text="CEO Total $12M."
    )
    mtg = _mtg([sop], [doc], [cand])
    g1 = build_agenda_graph(
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m1"),
    )
    res = g1.invoke({"meeting": mtg, "agenda": sop, "quality_gate": run_quality_gate(mtg)})[
        "result"
    ]
    assert res.selected_draft.recommended_vote == VoteChoice.FOR
    assert res.selected_draft.cited_precedent_ids == [] and res.final_tier == Tier.TIER_1

    acorp = SampleSecProvider().fetch_meeting("acorp")
    ag0 = acorp.agendas[0].model_copy(update={"mock_agency_rec": VoteChoice.FOR})

    class SplitMock(MockAgentLLMClient):
        def draft_votes(self, *args, **kwargs):
            d = super().draft_votes(*args, **kwargs)
            flips = [VoteChoice.FOR, VoteChoice.AGAINST, VoteChoice.AGAINST]
            return [
                x.model_copy(update={"recommended_vote": v}) for x, v in zip(d, flips, strict=True)
            ]

    eng2 = RuleEngine()
    eng2.config["search_budget_by_tier"][2]["draft_samples"] = 3
    g2 = build_agenda_graph(
        rule_engine=eng2,
        llm=SplitMock(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m2"),
    )
    r2 = g2.invoke({"meeting": acorp, "agenda": ag0, "quality_gate": run_quality_gate(acorp)})[
        "result"
    ]
    assert r2.draft_samples[0].recommended_vote == VoteChoice.AGAINST and r2.differs_from_agency


def test_mock_llm_real_agenda_types_and_missing_facts(tmp_path: Path) -> None:
    docs = [
        DocumentChunk(doc_id=f"S{i}", section=f"Prop {i}", page=10, kind="section", text="Body.")
        for i in range(1, 6)
    ]
    ags = [
        _ag("1", "Shareholder", AgendaType.SHAREHOLDER_PROPOSAL, "S1").model_copy(
            update={"management_rec": None}
        ),
        _ag("2", "Charter", AgendaType.CHARTER_AMENDMENT, "S2"),
        _ag(
            "3",
            "Freq",
            AgendaType.OTHER,
            "S3",
            extracted_facts={"proposal_kind": "say_on_frequency"},
        ).model_copy(update={"management_rec": None}),
        _ag("4", "Auditor", AgendaType.AUDITOR_RATIFICATION, "S4"),
        _ag(
            "5",
            "Lee",
            AgendaType.DIRECTOR_ELECTION,
            "S5",
            extracted_facts={"director_name": "Lee", "attendance_below_75": True},
        ),
    ]
    mtg = _mtg(ags, docs)
    g = build_agenda_graph(
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m3"),
    )
    qg = run_quality_gate(mtg)
    out = {
        a.agenda_id: g.invoke({"meeting": mtg, "agenda": a, "quality_gate": qg})["result"]
        for a in ags
    }
    assert (
        "L3-AUD-01" not in out["1"].selected_draft.claims[0].rule_ids
        and "L1-GOV-02" in out["2"].selected_draft.claims[0].rule_ids
    )
    assert (
        "비감사 보수" not in out["3"].selected_draft.summary
        and "0.0%" not in out["4"].selected_draft.summary
    )
    assert (
        out["5"].selected_draft.recommended_vote == VoteChoice.AGAINST
        and "100%" not in out["5"].selected_draft.summary
    )
