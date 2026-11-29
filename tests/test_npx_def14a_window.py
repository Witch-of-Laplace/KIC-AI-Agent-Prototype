"""이슈 #7·#8 실데이터 보완 TDD: 주총일 1년 윈도우 DEF 14A 필터·다년도 배치 매칭·교차 유형·검수 채점."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from eval.build_targets import build_targets, main
from eval.npx_matcher import (
    SUBMISSIONS_URL,
    export_audit_sample_csv,
    has_def14a_in_submissions,
    load_def14a_eligibility_from_cache,
    match_npx_to_agendas,
    score_audit_sample_csv,
)
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    HoldingRecord,
    MeetingBundle,
    NpxVoteRecord,
    VoteChoice,
)


def _sub(forms: list[str], dates: list[str]) -> dict:
    return {"filings": {"recent": {"form": forms, "filingDate": dates}, "files": []}}


def _put(root: Path, url: str, payload: dict) -> None:
    key = hashlib.sha256(url.encode()).hexdigest()
    p = root / key[:2] / key
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload), encoding="utf-8")


def _rec(
    issuer: str,
    cik: str | None,
    mdate: str,
    desc: str,
    kind: AgendaType = AgendaType.SAY_ON_PAY,
    vote: VoteChoice = VoteChoice.FOR,
    year: int = 2026,
    cusip: str | None = None,
) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name=issuer,
        cik=cik,
        cusip=cusip,
        meeting_date=mdate,
        proposal_desc=desc,
        agenda_type=kind,
        kic_vote=vote,
        filing_year=year,
    )


def _mtg(cik: str, name: str, mdate: str, agendas: list[AgendaItem]) -> MeetingBundle:
    doc = DocumentChunk(doc_id="S1", section="Proposals", page=1, kind="section", text="Body.")
    return MeetingBundle(
        meeting_id=f"MTG-{cik}",
        cik=cik,
        company_name=name,
        ticker="TKR",
        meeting_date=mdate,
        filing_url="https://www.sec.gov/Archives/edgar/data/1/def14a.htm",
        filing_hash="sha256:x",
        collected_at="2026-01-01T00:00:00Z",
        kic_holding_weight_bps=10.0,
        documents=[doc],
        agendas=agendas,
    )


def test_def14a_meeting_date_one_year_window_excludes_post_meeting_filer(tmp_path: Path) -> None:
    # CIK 0001159152 (James Hardie 유형): 2025-10-29 주총 시점에는 20-F만 있고 2026-06에 첫 DEF 14A 접수
    jhx_sub = _sub(["DEF 14A", "20-F"], ["2026-06-15", "2025-05-20"])
    assert has_def14a_in_submissions(jhx_sub, since="2024-01-01") is True
    assert has_def14a_in_submissions(jhx_sub, meeting_date="2025-10-29") is False
    assert has_def14a_in_submissions(jhx_sub, meeting_date="2026-08-01") is True
    assert (
        has_def14a_in_submissions(_sub(["DEF 14A"], ["2024-09-01"]), meeting_date="2025-10-29")
        is False
    )

    cdir, jhx, aapl = tmp_path / "edgar", "0001159152", "0000320193"
    _put(cdir, SUBMISSIONS_URL.format(cik=jhx), jhx_sub)
    _put(cdir, SUBMISSIONS_URL.format(cik=aapl), _sub(["DEF 14A"], ["2026-01-09"]))
    elig, excl, unk = load_def14a_eligibility_from_cache(
        [jhx, aapl], cdir, since="2024-01-01", meeting_dates={jhx: "2025-10-29", aapl: "2026-02-24"}
    )
    assert elig == {aapl} and excl == {jhx} and unk == set()


def test_match_npx_cross_type_accented_numbered_director_and_audit_scorer(tmp_path: Path) -> None:
    agendas = [
        AgendaItem(
            agenda_id="1A",
            proposal_number="1A",
            title="Election of Director: Stéphane de La Faverie",
            agenda_type=AgendaType.DIRECTOR_ELECTION,
            extracted_facts={"director_name": "Stéphane de La Faverie"},
            source_doc_ids=["S1"],
        ),
        AgendaItem(
            agenda_id="3",
            proposal_number="3",
            title="Advisory Vote on the Frequency of Future Advisory Votes on Executive Compensation",
            agenda_type=AgendaType.OTHER,
            extracted_facts={"proposal_kind": "say_on_frequency"},
            source_doc_ids=["S1"],
        ),
        AgendaItem(
            agenda_id="4",
            proposal_number="4",
            title="Approve Amendment to Certificate of Incorporation to Eliminate Supermajority Voting",
            agenda_type=AgendaType.CHARTER_AMENDMENT,
            source_doc_ids=["S1"],
        ),
    ]
    mtg = _mtg("0001001250", "Estee Lauder Companies Inc.", "2025-11-14", agendas)
    recs = [
        _rec(
            "EL",
            "0001001250",
            "2025-12-10",
            "1a. Elect Director Stephane de La Faverie",
            AgendaType.DIRECTOR_ELECTION,
        ),
        _rec(
            "EL",
            "0001001250",
            "2025-12-10",
            "Advisory Vote on Frequency of Future Advisory Votes on Executive Compensation",
            AgendaType.SAY_ON_PAY,
        ),
        _rec(
            "EL",
            "0001001250",
            "2025-12-10",
            "Approve Amendment to Certificate of Incorporation to Eliminate Supermajority",
            AgendaType.OTHER,
        ),
    ]
    recs.append(
        _rec(
            "EL",
            "0001001250",
            "2025-12-10",
            "Advisory vote on the compensation of named executive officers every year",
            AgendaType.SAY_ON_PAY,
        )
    )
    matches = match_npx_to_agendas(recs, mtg)
    assert [m.agenda_id for m in matches] == ["1A", "3", "4", "3"]
    assert all(m.matched and m.matched_agenda_title for m in matches)
    assert matches[3].reason == "say_on_frequency"

    csv_path = tmp_path / "audit.csv"
    export_audit_sample_csv(matches, csv_path, sample_size=4, seed=1)
    rows = list(csv.DictReader(csv_path.open(encoding="utf-8-sig", newline="")))
    assert all(r["matched_agenda_title"] for r in rows)
    for r in rows:
        r["human_verified_correct"] = "true"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    scored = score_audit_sample_csv(csv_path)
    assert scored["total"] == 4 and scored["accuracy_pct"] == 100.0 and scored["meets_target"]
    assert main(["--score-audit", str(csv_path)]) == 0


def test_build_targets_filters_batch_audit_to_meeting_year_and_reports_breakdown(
    tmp_path: Path,
) -> None:
    kic, out, batch, cdir = (
        tmp_path / "kic",
        tmp_path / "targets",
        tmp_path / "batch",
        tmp_path / "edgar",
    )
    kic.mkdir()
    batch.mkdir()
    sop_ag = AgendaItem(
        agenda_id="P2",
        proposal_number="2",
        title="Advisory Vote on Executive Compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["S1"],
    )
    (batch / "320193_2026.meeting.json").write_text(
        _mtg("0000320193", "Apple Inc.", "2026-02-24", [sop_ag]).model_dump_json(), encoding="utf-8"
    )
    sop = "Advisory Vote on Executive Compensation"
    recs = [
        _rec("APPLE INC", "0000320193", "2024-02-28", sop, year=2024, cusip="037833100"),
        _rec(
            "APPLE INC", "0000320193", "2026-02-24", sop, vote=VoteChoice.AGAINST, cusip="037833100"
        ),
        _rec("AVALONBAY", None, "2026-05-14", sop, cusip="053484101"),
        _rec(
            "JAMES HARDIE",
            "0001159152",
            "2025-10-29",
            sop,
            vote=VoteChoice.AGAINST,
            cusip="47030M106",
        ),
        _rec("PEER FOR CORP", "0000789019", "2026-05-10", sop, cusip="594918104"),
    ]
    holdings = [
        HoldingRecord(
            cusip="053484101",
            issuer_name="AVALONBAY",
            cik=None,
            value_usd_thousands=500.0,
            weight_bps=5.0,
            report_period="2025-12-31",
        )
    ]
    _put(
        cdir,
        SUBMISSIONS_URL.format(cik="0001159152"),
        _sub(["DEF 14A", "20-F"], ["2026-06-15", "2025-05-20"]),
    )
    _put(cdir, SUBMISSIONS_URL.format(cik="0000320193"), _sub(["DEF 14A"], ["2026-01-09"]))
    _put(cdir, SUBMISSIONS_URL.format(cik="0000789019"), _sub(["DEF 14A"], ["2026-03-25"]))
    (kic / "13f_2025-12-31.json").write_text(
        json.dumps({"holdings": [h.model_dump() for h in holdings]}), encoding="utf-8"
    )
    (kic / "npx_2026.json").write_text(
        json.dumps({"records": [r.model_dump() for r in recs]}), encoding="utf-8"
    )

    res = build_targets(
        kic_dir=kic,
        out_dir=out,
        target_year=2026,
        pilot_count=2,
        batch_dir=batch,
        edgar_cache_dir=cdir,
    )
    assert res["eval_against"] == 1 and res["eval_for_sampled"] == 1
    eval_ciks = {
        r["cik"]
        for r in csv.DictReader((out / "eval_2026.csv").open(encoding="utf-8-sig", newline=""))
    }
    assert eval_ciks == {"0000320193", "0000789019"}
    audit_rows = list(
        csv.DictReader((out / "npx_audit_100.csv").open(encoding="utf-8-sig", newline=""))
    )
    assert len(audit_rows) == 1 and audit_rows[0]["matched"] == "True"
    sm = json.loads((out / "us_npx_summary.json").read_text(encoding="utf-8"))
    assert sm["unmapped_13f_cusip_npx_records"] == 1
