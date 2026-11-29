"""이슈 #9·#13·#14·#18 TDD: nil/신임 PEO 보수 라벨·미검수 차단·템플릿 추출·통합 채점 CLI."""

from __future__ import annotations

import json
from pathlib import Path

from eval.evaluate_labels import export_label_template, main, score_batch_against_labels
from eval.label_schema import (
    CompLabel,
    DirectorLabel,
    ExtractionLabelSet,
    FootnoteQueryLabel,
    load_label_set,
    save_label_set,
    score_comp_extraction,
    score_director_extraction,
)
from kic_proxy_agent.schemas import AgendaItem, AgendaType, DocumentChunk, MeetingBundle


def _doc(did: str, sec: str, kind: str, txt: str) -> DocumentChunk:
    return DocumentChunk(doc_id=did, section=sec, page=1, kind=kind, text=txt)


def _make_batch_dir(batch_dir: Path) -> None:
    batch_dir.mkdir(parents=True, exist_ok=True)
    docs = [
        _doc("SEC-SCT-TABLE-1", "SCT", "table", "CEO $12M."),
        _doc("FN-SEC-SCT-TABLE-1-(4)", "SCT", "footnote", "(4) Special retention grant TSR."),
        _doc("SEC-PROP-1", "Directors", "section", "Lee."),
    ]
    dir_facts = {
        "director_name": "Jane Lee",
        "outside_boards": 2,
        "attendance_below_75": False,
        "is_independent": True,
        "is_comp_committee_chair": True,
    }
    dir_ag = AgendaItem(
        agenda_id="1A",
        proposal_number="1A",
        title="Election of Director: Jane Lee",
        agenda_type=AgendaType.DIRECTOR_ELECTION,
        extracted_facts=dir_facts,
        source_doc_ids=["SEC-PROP-1"],
    )
    sop_ag = AgendaItem(
        agenda_id="2",
        proposal_number="2",
        title="Advisory Vote on Executive Compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        extracted_facts={"sct": {"peo_total_usd": 12_000_000.0, "doc_ids": ["SEC-SCT-TABLE-1"]}},
        source_doc_ids=["SEC-SCT-TABLE-1"],
    )
    aapl = MeetingBundle(
        meeting_id="MTG-AAPL",
        cik="0000320193",
        company_name="Apple Inc.",
        ticker="AAPL",
        meeting_date="2026-02-24",
        filing_url="https://www.sec.gov/Archives/edgar/data/320193/def14a.htm",
        filing_hash="sha256:aapl",
        collected_at="2026-01-10T00:00:00Z",
        kic_holding_weight_bps=25.0,
        documents=docs,
        agendas=[dir_ag, sop_ag],
    )
    nil_sop = sop_ag.model_copy(update={"extracted_facts": {"sct": {"peo_total_usd": None}}})
    tsla = aapl.model_copy(update={"meeting_id": "M2", "cik": "0001318605", "agendas": [nil_sop]})
    for stem, cik, mtg in (
        ("320193_2026", "0000320193", aapl),
        ("1318605_2026", "0001318605", tsla),
    ):
        (batch_dir / f"{stem}.meeting.json").write_text(mtg.model_dump_json(), encoding="utf-8")
        (batch_dir / f"{stem}.json").write_text(
            json.dumps({"cik": cik, "year": 2026}), encoding="utf-8"
        )


def test_nil_peo_comp_label_and_evaluate_labels_cli(tmp_path: Path) -> None:
    nil_labels = [
        CompLabel(cik="0001318605", year=2026, peo_name="Elon Musk", peo_total_usd=None),
        CompLabel(cik="0000320193", year=2026, peo_name="Tim Cook", peo_total_usd=12_000_000.0),
    ]
    preds_ok = {("0001318605", 2026): None, ("0000320193", 2026): 12_000_000.0}
    preds_bad = {("0001318605", 2026): 1.0, ("0000320193", 2026): 12_000_000.0}
    assert score_comp_extraction(nil_labels, preds_ok)["meets_target"] is True
    assert score_comp_extraction(nil_labels, preds_bad)["accuracy_pct"] == 50.0

    d_kw = {
        "outside_boards": 2,
        "attendance_below_75": False,
        "is_independent": True,
        "is_comp_committee_chair": True,
    }
    d_lb = [DirectorLabel(cik="0000320193", year=2026, director_name="Jane Lee", **d_kw)]
    d_res = score_director_extraction(d_lb, {("0000320193", 2026, "Jane Lee"): d_kw})
    assert d_res["accuracy_pct"] == 100.0 and d_res["field_accuracy"]["is_independent"] == 100.0

    batch_dir = tmp_path / "batch"
    draft_path, ver_path = tmp_path / "draft.json", tmp_path / "verified.json"
    _make_batch_dir(batch_dir)
    export_label_template(batch_dir, draft_path)
    assert load_label_set(draft_path).verified_by_human is False
    assert main(["score", "--labels", str(draft_path), "--batch-dir", str(batch_dir)]) == 1

    fq = FootnoteQueryLabel(
        query_id="Q1",
        cik="0000320193",
        year=2026,
        query="Footnote (4) special retention grant",
        expected_doc_ids=["FN-SEC-SCT-TABLE-1-(4)"],
    )
    verified = ExtractionLabelSet(
        verified_by_human=True, comp_labels=nil_labels, director_labels=d_lb, footnote_queries=[fq]
    )
    save_label_set(verified, ver_path)
    rep = score_batch_against_labels(ver_path, batch_dir)
    assert rep["comp"]["meets_target"] and rep["directors"]["meets_target"]
    assert rep["footnote_recall_at_5"]["recall_at_k_pct"] == 100.0
    assert main(["score", "--labels", str(ver_path), "--batch-dir", str(batch_dir)]) == 0


def test_multi_peo_total_and_clean_prioritized_footnote_queries(tmp_path: Path) -> None:
    batch_dir = tmp_path / "batch"
    batch_dir.mkdir()
    docs = [
        _doc("FN-SEC-TABLE-OF-CONTENTS-1-STAR", "Table of Contents — Footnote *", "footnote", "*"),
        _doc("FN-SEC-SCT-TABLE-1-1", "Summary Compensation Table — Footnote 1", "footnote", "RSU."),
        _doc("FN-SEC-DIRECTOR-COMP-2", "Director Compensation — Footnote 2", "footnote", "Fee."),
    ]
    sct_rows = [
        {
            "name": "Frank Slootman Former Chief Executive Officer",
            "year": 2025,
            "values": {"total": {"amount": 1_000_000.0}},
        },
        {
            "name": "Andrew R. Jassy President and Chief Executive Officer",
            "year": 2025,
            "values": {"total": {"amount": 40_000_000.0}},
        },
    ]
    sop = AgendaItem(
        agenda_id="2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        extracted_facts={"sct": {"peo_total_usd": None, "extraction": {"rows": sct_rows}}},
        source_doc_ids=["FN-SEC-SCT-TABLE-1-1"],
    )
    amzn = MeetingBundle(
        meeting_id="MTG-AMZN",
        cik="0001018724",
        company_name="Amazon.com, Inc.",
        ticker="AMZN",
        meeting_date="2026-05-20",
        filing_url="https://www.sec.gov/Archives/edgar/data/1018724/def14a.htm",
        filing_hash="sha256:amzn",
        collected_at="2026-01-10T00:00:00Z",
        kic_holding_weight_bps=300.0,
        documents=docs,
        agendas=[sop],
    )
    (batch_dir / "1018724_2026.meeting.json").write_text(amzn.model_dump_json(), encoding="utf-8")
    (batch_dir / "1018724_2026.json").write_text(
        json.dumps({"cik": "0001018724", "year": 2026}), encoding="utf-8"
    )

    draft = export_label_template(batch_dir, tmp_path / "draft.json")
    assert draft.comp_labels[0].peo_total_usd == 40_000_000.0
    assert [q.expected_doc_ids[0] for q in draft.footnote_queries] == [
        "FN-SEC-SCT-TABLE-1-1",
        "FN-SEC-DIRECTOR-COMP-2",
    ]
    assert all(q.query.count("Footnote") == 1 for q in draft.footnote_queries)
    assert draft.footnote_queries[0].query == "Summary Compensation Table Footnote 1"

    verified = draft.model_copy(update={"verified_by_human": True})
    ver_path = tmp_path / "verified.json"
    save_label_set(verified, ver_path)
    rep = score_batch_against_labels(ver_path, batch_dir)
    assert rep["comp"]["accuracy_pct"] == 100.0 and rep["footnote_recall_at_5"]["hits"] == 2


def test_frozen_verified_labels_15_2026_integrity() -> None:
    p = Path(__file__).resolve().parents[1] / "data" / "labels" / "extraction_labels_15_2026.json"
    labels = load_label_set(p)
    assert labels.verified_by_human is True
    assert len(labels.comp_labels) == 15
    assert len({(c.cik, c.year) for c in labels.comp_labels}) == 15
    assert len(labels.director_labels) == 123
    assert len({(d.cik, d.year, d.director_name) for d in labels.director_labels}) == 123
    assert len(labels.footnote_queries) == 32
    assert len({q.query_id for q in labels.footnote_queries}) == 32
    tsla = next(c for c in labels.comp_labels if c.cik == "0001318605")
    assert tsla.peo_total_usd is None
    wfc_dirs = [d for d in labels.director_labels if d.cik == "0000072971"]
    assert len(wfc_dirs) == 12 and all(d.attendance_below_75 is None for d in wfc_dirs)
