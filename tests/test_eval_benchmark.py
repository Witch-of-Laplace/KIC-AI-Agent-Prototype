"""eval/benchmark.py 누수 방지 마스킹 회귀 테스트 (빈 티커·1글자 티커·연도)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from eval.benchmark import (
    anonymize_meeting_for_eval,
    audit_anonymization_leaks,
    load_real_eval_dataset,
    perturb_compensation_yoy,
)
from eval.benchmark import (
    main as benchmark_main,
)
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    MeetingBundle,
    PeoReconciliation,
    VoteChoice,
    XBRLReconciliation,
)
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_anonymize_handles_empty_ticker_and_company_without_corrupting_text() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    empty_meta = meeting.model_copy(update={"ticker": "", "company_name": ""})
    masked = anonymize_meeting_for_eval(empty_meta)
    text = masked.documents[0].text
    assert "[TICKER]" not in text and "[COMPANY_MASKED]" not in text
    assert "CEO Total Compensation" in text
    assert "2025" not in text and "FY20XX" in text


def test_anonymize_single_char_ticker_uses_word_boundary() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    doc = meeting.documents[0].model_copy(
        update={"text": "CEO Total Compensation for (T) in FY2025 rose 20%."}
    )
    m = meeting.model_copy(update={"ticker": "T", "documents": [doc, *meeting.documents[1:]]})
    masked = anonymize_meeting_for_eval(m)
    text = masked.documents[0].text
    assert "CEO Total Compensation" in text
    assert "([TICKER])" in text
    assert "2025" not in text


def _real_style_bundle(*, multi_peo: bool = False) -> MeetingBundle:
    txt = (
        "Wells Fargo & Company (WFC) paid Charles W. Scharf $94,522,642 in 2025 "
        "(vs $30,313,559 in 2024). See https://investors.wellsfargo.com and ir@wellsfargo.com. "
        "Mr. Scharf led Wells Fargo through FY2025."
    )
    rows = [
        {
            "name": "Charles W. Scharf Chairman and CEO",
            "year": 2025,
            "values": {"total": {"amount": 94_522_642.0, "raw": "$94,522,642"}},
        },
        {
            "name": "Charles W. Scharf Chairman and CEO",
            "year": 2024,
            "values": {"total": {"amount": 30_313_559.0, "raw": "$30,313,559"}},
        },
    ]
    facts: dict[str, object] = {
        "proposal_kind": "say_on_pay",
        "sct": {
            "confidence": "high",
            "peo_total_usd": None if multi_peo else 94_522_642.0,
            "doc_ids": ["SEC-SCT-TABLE-1"],
            "extraction": {"rows": rows},
        },
    }
    if not multi_peo:
        facts.update(
            {
                "ceo_pay_curr_usd": 94_522_642.0,
                "ceo_pay_prev_usd": 30_313_559.0,
                "ceo_pay_yoy_pct": 211.82,
            }
        )
    peo = PeoReconciliation(
        name="Charles W. Scharf Chairman and CEO",
        member="wfc:ScharfMember",
        year=2025,
        sct_usd=94_522_642.0,
        xbrl_usd=94_522_642.0,
        status="matched",
    )
    return MeetingBundle(
        meeting_id="MTG-0000072971-2026",
        cik="0000072971",
        company_name="WELLS FARGO & COMPANY/MN",
        ticker="WFC",
        meeting_date="2026-04-28",
        filing_url="https://www.sec.gov/Archives/edgar/data/72971/wfc-2026.htm",
        filing_hash="sha256:realtest",
        collected_at="2026-03-16T00:00:00Z",
        xbrl_reconciliation=XBRLReconciliation(
            ceo_total_comp_sct_usd=None if multi_peo else 94_522_642.0,
            ceo_total_comp_xbrl_usd=None if multi_peo else 94_522_642.0,
            status="matched",
            peo_reconciliations=[peo],
        ),
        documents=[
            DocumentChunk(
                doc_id="SEC-SCT-TABLE-1",
                section="WELLS FARGO & COMPANY/MN 2025 SCT",
                page=40,
                kind="table",
                text=txt,
            )
        ],
        agendas=[
            AgendaItem(
                agenda_id="AG-SOP",
                proposal_number="2",
                title="Say on Pay",
                agenda_type=AgendaType.SAY_ON_PAY,
                extracted_facts=facts,
                source_doc_ids=["SEC-SCT-TABLE-1"],
            )
        ],
        ground_truth_npx_votes={"AG-SOP": VoteChoice.AGAINST},
    )


def test_real_def14a_anonymize_perturb_and_cli(tmp_path: Path) -> None:
    raw = _real_style_bundle()
    anon = anonymize_meeting_for_eval(raw)
    assert audit_anonymization_leaks(raw, anon) == []
    assert run_quality_gate(anon).passed == run_quality_gate(raw).passed
    assert {"[URL_MASKED]", "[EMAIL_MASKED]", "[EXEC_MASKED]"} <= set(
        anon.documents[0].text.split()
    ) or (
        "[URL_MASKED]" in anon.documents[0].text
        and "[EMAIL_MASKED]" in anon.documents[0].text
        and "[EXEC_MASKED]" in anon.documents[0].text
    )
    assert anon.agendas[0].extracted_facts["sct"]["doc_ids"] == ["SEC-SCT-TABLE-1"]
    assert anon.ground_truth_npx_votes == {}

    for multi in (False, True):
        pert = perturb_compensation_yoy(_real_style_bundle(multi_peo=multi), target_yoy_pct=10.0)
        assert run_quality_gate(pert).passed is True
        new_curr = pert.agendas[0].extracted_facts["ceo_pay_curr_usd"]
        assert new_curr == round(30_313_559.0 * 1.10, 2)
        assert (
            f"{round(new_curr):,}" in pert.documents[0].text
            and "94,522,642" not in pert.documents[0].text
        )
        assert pert.xbrl_reconciliation.peo_reconciliations[0].sct_usd == new_curr

    bdir = tmp_path / "batch"
    bdir.mkdir()
    (bdir / "72971_2026.meeting.json").write_text(raw.model_dump_json(), encoding="utf-8")
    csv_p = tmp_path / "targets.csv"
    csv_p.write_text("cik,kic_vote\n0000072971,against\n", encoding="utf-8")
    mtgs, lbls = load_real_eval_dataset(bdir, csv_p)
    assert len(mtgs) == 1 and lbls == {"MTG-0000072971-2026:AG-SOP": VoteChoice.AGAINST}
    assert (
        benchmark_main(["--batch-dir", str(bdir), "--targets", str(csv_p), "--mode", "verify"]) == 0
    )


def test_anonymize_none_peo_name_english_tickers_and_year_scoped_load(tmp_path: Path) -> None:
    """PeoReconciliation.name=None·일반 영단어/1~2글자 티커·다년도 배치 연도 필터 회귀 검증."""
    from kic_proxy_agent.engine.baselines import MockWholeProxyLLM, predict_b2

    # 1. PeoReconciliation(name=None) → anonymize·audit·baselines.predict_b2 크래시 없음
    raw_none = _real_style_bundle().model_copy(
        update={
            "xbrl_reconciliation": XBRLReconciliation(
                status="missing",
                peo_reconciliations=[
                    PeoReconciliation(name=None, member="wfc:Peo1Member", status="missing")
                ],
            )
        }
    )
    anon_none = anonymize_meeting_for_eval(raw_none)
    assert anon_none.xbrl_reconciliation.peo_reconciliations[0].name is None
    assert audit_anonymization_leaks(raw_none, anon_none) == []
    assert len(predict_b2([raw_none], MockWholeProxyLLM())) == 1

    # 2. WELL/NET/V/MATCH: 일반 영단어·로마자·S&P 500 보존 + 실제 티커·bare URL 마스킹 + footnote_doc_ids 보호
    well_doc = DocumentChunk(
        doc_id="FN-WELL-1",
        section="Summary",
        page=1,
        kind="footnote",
        text=(
            "Welltower Inc. (NYSE: WELL) performs well, as well as peers. "
            "Visit www.welltower.com or ir.welltower.com. WELL 2025 TSR rose."
        ),
    )
    well_ag = AgendaItem(
        agenda_id="AG-1",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        extracted_facts={"footnote_doc_ids": ["FN-WELL-1"]},
        source_doc_ids=["FN-WELL-1"],
    )
    well_mtg = _real_style_bundle().model_copy(
        update={
            "company_name": "WELLTOWER INC.",
            "ticker": "WELL",
            "documents": [well_doc],
            "agendas": [well_ag],
        }
    )
    well_anon = anonymize_meeting_for_eval(well_mtg)
    w_txt = well_anon.documents[0].text
    assert "performs well, as well as peers." in w_txt
    assert "NYSE: [TICKER]" in w_txt and "[TICKER] 20XX TSR" in w_txt
    assert "welltower.com" not in w_txt and "[URL_MASKED]" in w_txt
    assert well_anon.agendas[0].extracted_facts["footnote_doc_ids"] == ["FN-WELL-1"]
    assert audit_anonymization_leaks(well_mtg, well_anon) == []

    # 1글자 티커 V·P 및 일반 단어 약칭 MATCH GROUP 보존 검증
    vp_doc = DocumentChunk(
        doc_id="D-1",
        section="S",
        page=1,
        kind="section",
        text="Article V of S&P 500 and NYSE: V (V) for Match Group company match.",
    )
    v_mtg = well_mtg.model_copy(
        update={"company_name": "MATCH GROUP, INC.", "ticker": "V", "documents": [vp_doc]}
    )
    v_anon = anonymize_meeting_for_eval(v_mtg)
    v_txt = v_anon.documents[0].text
    assert "Article V of S&P 500" in v_txt
    assert "NYSE: [TICKER] ([TICKER])" in v_txt
    assert "[COMPANY_MASKED] company match." in v_txt
    assert audit_anonymization_leaks(v_mtg, v_anon) == []

    # 3. 다년도 배치 캐시에서 targets_csv의 year 컬럼이 다르면 교차 연도 오라벨링 차단
    bdir = tmp_path / "multi_year"
    bdir.mkdir()
    m25 = _real_style_bundle().model_copy(
        update={"meeting_id": "MTG-0000072971-2025", "meeting_date": "2025-04-29"}
    )
    m26 = _real_style_bundle()
    (bdir / "72971_2025.meeting.json").write_text(m25.model_dump_json(), encoding="utf-8")
    (bdir / "72971_2026.meeting.json").write_text(m26.model_dump_json(), encoding="utf-8")
    csv_y = tmp_path / "targets_2026.csv"
    csv_y.write_text("cik,year,kic_vote\n0000072971,2026,against\n", encoding="utf-8")
    mtgs, lbls = load_real_eval_dataset(bdir, csv_y)
    assert [m.meeting_id for m in mtgs] == ["MTG-0000072971-2026"]
    assert lbls == {"MTG-0000072971-2026:AG-SOP": VoteChoice.AGAINST}


def test_anonymize_masks_bundle_and_precedent_cik_and_detects_cik_leaks() -> None:
    """#226: 번들 cik과 선례 company_cik도 마스킹되고, 원시 CIK 잔류 시 누수 감사가 탐지한다."""
    from kic_proxy_agent.graph.agenda_graph import _prior_company_votes
    from kic_proxy_agent.schemas import Precedent, PrecedentStatus
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    prior = Precedent(
        precedent_id="PREC-0000072971-2025",
        company_cik="0000072971",
        company_name="WELLS FARGO & COMPANY/MN",
        year=2025,
        agenda_type=AgendaType.SAY_ON_PAY,
        vote=VoteChoice.AGAINST,
        status=PrecedentStatus.CANDIDATE,
        rationale="2025 Wells Fargo (WFC) CIK 0000072971 보수 반대",
    )
    raw = _real_style_bundle().model_copy(update={"prior_kic_votes": [prior]})
    anon = anonymize_meeting_for_eval(raw)

    assert anon.cik == "[CIK_MASKED]"
    assert anon.prior_kic_votes[0].company_cik == "[CIK_MASKED]"
    assert audit_anonymization_leaks(raw, anon) == []

    # 동일 기업 선례 매칭은 마스킹 뒤에도 유지된다
    matched = _prior_company_votes(anon, AgendaType.SAY_ON_PAY, LocalJsonMemoryStore())
    assert len(matched) == 1 and matched[0].vote == VoteChoice.AGAINST

    # 원시 CIK가 번들 또는 선례 칸에 남으면 누수 감사가 잡아야 한다
    leaked_bundle = anon.model_copy(update={"cik": raw.cik})
    assert "cik_leak" in audit_anonymization_leaks(raw, leaked_bundle)
    leaked_prior = anon.model_copy(
        update={
            "prior_kic_votes": [anon.prior_kic_votes[0].model_copy(update={"company_cik": raw.cik})]
        }
    )
    assert "cik_leak" in audit_anonymization_leaks(raw, leaked_prior)


def test_anonymize_masks_standalone_surnames_titles_and_keeps_ambiguous_words() -> None:
    """임원 단독 성·비-CEO 임원·비표준 직함/학위 접미사 마스킹과 일반 영단어 보존, 누수 감사 일치를 검증."""
    doc = DocumentChunk(
        doc_id="SEC-SCT-TABLE-1",
        section="Executive Compensation",
        page=50,
        kind="section",
        text=(
            "Scharf said pay rose. Santomassimo reviewed metrics. "
            "Musk and Skovronsky and McHugh attended. "
            "Grant Date Fair Value was audited by Ernst & Young, while Mr. Grant spoke."
        ),
    )
    sct_rows = [
        {"name": "Charles W. Scharf, Chief Executive Officer", "year": 2025, "values": {}},
        {"name": "Michael P. Santomassimo, Chief Financial Officer", "year": 2025, "values": {}},
        {
            "name": "Elon Musk Technoking of Tesla and Chief Executive Officer",
            "year": 2025,
            "values": {},
        },
        {"name": "Daniel M. Skovronsky, M.D., Ph.D.", "year": 2025, "values": {}},
        {"name": "Timothy G. McHugh Co-President", "year": 2025, "values": {}},
        {"name": "Jane Grant, EVP", "year": 2025, "values": {}},
        {"name": "Alex Young, SVP", "year": 2025, "values": {}},
    ]
    raw = _real_style_bundle()
    ag = raw.agendas[0].model_copy(
        update={
            "extracted_facts": {
                **raw.agendas[0].extracted_facts,
                "sct": {"doc_ids": ["SEC-SCT-TABLE-1"], "extraction": {"rows": sct_rows}},
            }
        }
    )
    raw = raw.model_copy(update={"documents": [doc], "agendas": [ag]})
    anon = anonymize_meeting_for_eval(raw)
    txt = anon.documents[0].text

    for leaked in ("Scharf", "Santomassimo", "Musk", "Skovronsky", "McHugh", "Mr. Grant"):
        assert leaked not in txt
    assert "Grant Date Fair Value" in txt and "Ernst & Young" in txt
    assert audit_anonymization_leaks(raw, anon) == []

    # 단독 성이나 비-CEO 임원 성이 남으면 누수 감사가 탐지해야 한다
    for leak_str in ("Scharf said", "Santomassimo noted"):
        bad = anon.model_copy(
            update={"documents": [anon.documents[0].model_copy(update={"text": leak_str})]}
        )
        assert any(lk.startswith("exec_name:") for lk in audit_anonymization_leaks(raw, bad))


def test_eval_strict_citation_rejects_empty_evidences_without_valid_docs_fallback() -> None:
    """평가 지표 집계도 근거 본문이 전부 비었을 때 전체 문서 목록으로 fallback하지 않는다."""
    from eval.benchmark import ABLATION_PRESETS, run_agenda_eval
    from kic_proxy_agent.llm.client import MockAgentLLMClient

    raw = _real_style_bundle()
    blank_doc = raw.documents[0].model_copy(update={"text": "   "})
    other_doc = DocumentChunk(
        doc_id="SEC-UNREAD-99",
        section="Appendix Z",
        page=99,
        kind="section",
        text="Unrelated logistics notice.",
    )
    ag = raw.agendas[0].model_copy(update={"source_doc_ids": [blank_doc.doc_id]})
    mtg = raw.model_copy(update={"documents": [blank_doc, other_doc], "agendas": [ag]})
    labels = {f"{mtg.meeting_id}:{ag.agenda_id}": VoteChoice.AGAINST}

    class _UnreadCitingMock(MockAgentLLMClient):
        def draft_votes(self, *args, **kwargs):
            drafts = super().draft_votes(*args, **kwargs)
            return [
                d.model_copy(
                    update={
                        "claims": [
                            c.model_copy(update={"evidence_ids": ["SEC-UNREAD-99"]})
                            for c in d.claims
                        ]
                    }
                )
                for d in drafts
            ]

    cfg = next(c for c in ABLATION_PRESETS if c.name == "B3_no_planner")
    metrics, cases = run_agenda_eval(
        [mtg], labels, llm=_UnreadCitingMock(), ablation=cfg, anonymize=False
    )
    assert len(cases) == 1 and cases[0].supported_claims == 0
    assert metrics.citation_support_rate_pct == 0.0
