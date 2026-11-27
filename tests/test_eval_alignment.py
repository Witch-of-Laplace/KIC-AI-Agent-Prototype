"""평가·검색·실모델 런타임 정합성 테스트 (EvalCase None·마스킹·McNemar·실원문 각주·.env)."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.benchmark import (
    EvalCase,
    anonymize_meeting_for_eval,
    compare_b3_vs_b2_prime,
    compute_confidence_calibration,
    mcnemar_exact_p_value,
    run_full_benchmark,
)
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.llm import (
    MockAgentLLMClient,
    ModelRole,
    RawLLMResponse,
    RealAgentLLMClient,
    make_llm_client,
)
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    Claim,
    DocumentChunk,
    MeetingBundle,
    Precedent,
    PrecedentStatus,
    Tier,
    VoteChoice,
    VoteDraft,
)
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_eval_none_vote_fact_masking_mcnemar_and_full_benchmark() -> None:
    c_none = EvalCase("C0", VoteChoice.AGAINST, Tier.TIER_3, None, confidence=0.8)
    assert c_none.predicted_vote is None
    assert compute_confidence_calibration([c_none]).overall_accuracy == 0.0

    doc = DocumentChunk(
        doc_id="SEC-1", section="Apple Inc. 2025 SCT", page=1, kind="table", text="AAPL 2025 pay."
    )
    ag = AgendaItem(
        agenda_id="A1",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        extracted_facts={"board_note": "Apple Inc. (AAPL) FY2025", "proposal_kind": "say_on_pay"},
        source_doc_ids=["SEC-1"],
    )
    mtg = MeetingBundle(
        meeting_id="MTG-EVAL-ALIGN",
        cik="0000320193",
        company_name="Apple Inc.",
        ticker="AAPL",
        meeting_date="2026-02-24",
        filing_url="https://www.sec.gov/Archives/edgar/data/320193/aapl-20260109.htm",
        filing_hash="sha256:test",
        collected_at="2026-01-10T00:00:00Z",
        kic_holding_weight_bps=8.0,
        documents=[doc],
        agendas=[ag],
    )
    anon = anonymize_meeting_for_eval(mtg)
    note = anon.agendas[0].extracted_facts["board_note"]
    assert "Apple" not in note and "AAPL" not in note and "2025" not in note
    assert anon.agendas[0].extracted_facts["proposal_kind"] == "say_on_pay"
    assert "aapl" not in anon.filing_url.lower() and "2026" not in anon.filing_url
    assert mcnemar_exact_p_value(0, 0) == 1.0 and mcnemar_exact_p_value(10, 0) < 0.01

    bcorp = SampleSecProvider().fetch_meeting("bcorp")
    labels = {"MTG-2026-BCORP-002:BG-02": VoteChoice.AGAINST}
    paired = compare_b3_vs_b2_prime([bcorp], labels, llm=MockAgentLLMClient())
    assert 0.0 <= paired.mcnemar_p_value <= 1.0
    assert {"B0", "B1", "B2", "B2'", "B3"} <= set(
        run_full_benchmark([bcorp], labels, llm=MockAgentLLMClient())
    )


def test_sec_footnotes_live_other_rule_fallback_and_dotenv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fns = [
        DocumentChunk(
            doc_id="FN-SEC-SCT-TABLE-1-(1)",
            section="SCT",
            page=40,
            kind="footnote",
            text="(1) Fair value.",
        ),
        DocumentChunk(
            doc_id="FN-SEC-SCT-TABLE-1-(4)",
            section="SCT",
            page=40,
            kind="footnote",
            text="(4) Retention.",
        ),
        DocumentChunk(
            doc_id="FN-SEC-DIR-TABLE-1-(a)",
            section="Dir",
            page=15,
            kind="footnote",
            text="(a) Leave.",
        ),
    ]
    acorp = SampleSecProvider().fetch_meeting("acorp")
    tk = ReadOnlyToolkit(acorp.model_copy(update={"documents": fns}), RuleEngine())
    assert (
        tk.search_sections_and_footnotes("grant Footnote (4)", top_k=2)[0].doc_id
        == "FN-SEC-SCT-TABLE-1-(4)"
    )
    assert (
        tk.search_sections_and_footnotes("director note (a)", top_k=2)[0].doc_id
        == "FN-SEC-DIR-TABLE-1-(a)"
    )

    other = AgendaItem(
        agenda_id="P3",
        proposal_number="3",
        title="Freq",
        agenda_type=AgendaType.OTHER,
        source_doc_ids=["SEC-DIR-01"],
    )

    def fake_claude(model: str, *_a: object) -> RawLLMResponse:
        claim = Claim(statement="s", evidence_ids=["SEC-DIR-01"], rule_ids=["L1-GOV-01"])
        vd = VoteDraft(
            agenda_id="P3",
            recommended_vote=VoteChoice.FOR,
            confidence=0.9,
            summary="ok",
            claims=[claim],
            counter_argument="c",
            cited_precedent_ids=["UNCONF", "CONF"],
        )
        return RawLLMResponse(vd.model_dump_json(), model, 50, 30)

    eng = RuleEngine()
    live = RealAgentLLMClient(use_cache=False, callers={ModelRole.CLAUDE: fake_claude})
    plan = live.plan_investigation(
        other,
        eng.evaluate_pre_tier(acorp, other, run_quality_gate(acorp)),
        [],
        eng.get_search_budget(Tier.TIER_3),
        [],
        [],
    )
    conf = Precedent(
        precedent_id="CONF",
        company_cik="1",
        company_name="A",
        year=2025,
        agenda_type=AgendaType.OTHER,
        vote=VoteChoice.FOR,
        status=PrecedentStatus.CONFIRMED,
        rationale="ok",
    )
    unconf = conf.model_copy(
        update={"precedent_id": "UNCONF", "status": PrecedentStatus.CANDIDATE, "rationale": ""}
    )
    assert "L1-GOV-01" in plan.mapped_rule_ids and live.draft_votes(
        other, plan, [], [conf, unconf], [], []
    )[0].cited_precedent_ids == ["CONF"]

    for k in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "KIC_CLAUDE_MODEL", "AGENT_MODEL"):
        monkeypatch.delenv(k, raising=False)
    env_p = tmp_path / ".env"
    env_p.write_text("ANTHROPIC_API_KEY=sk-test\nAGENT_MODEL=claude-custom\n", encoding="utf-8")
    cli = make_llm_client(load_dotenv=True, dotenv_path=env_p, use_cache=False)
    assert (
        cli.has_live_backend(ModelRole.CLAUDE) and cli.models[ModelRole.CLAUDE] == "claude-custom"
    )
