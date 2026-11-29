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
