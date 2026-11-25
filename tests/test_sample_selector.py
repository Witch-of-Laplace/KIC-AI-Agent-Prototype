"""이슈 #8: 대상 15곳 + 평가 표본 확정(KIC 반대 전수 + 동수 찬성 무작위) 및 batch CSV 테스트."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from eval.sample_selector import select_eval_sample, select_pilot_targets, write_target_csv
from kic_proxy_agent.schemas import AgendaType, HoldingRecord, NpxVoteRecord, VoteChoice


def _npx(
    issuer: str, cik: str, cusip: str, vote: VoteChoice, year: int = 2026, desc: str = "Say on Pay"
) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name=issuer,
        cik=cik,
        cusip=cusip,
        meeting_date=f"{year}-05-14",
        proposal_desc=desc,
        agenda_type=AgendaType.SAY_ON_PAY,
        management_rec=VoteChoice.FOR,
        kic_vote=vote,
        filing_year=year,
        source_accession_number=f"0001441689-{str(year)[2:]}-000001",
        source_section="proxyTable[0]",
    )


def _holding(cik: str, cusip: str, weight_bps: float, name: str) -> HoldingRecord:
    return HoldingRecord(
        cusip=cusip,
        issuer_name=name,
        cik=cik,
        value_usd_thousands=1000.0,
        weight_bps=weight_bps,
        report_period="2025-12-31",
    )


def test_sample_selector_all_against_equal_random_for_and_batch_csv(tmp_path: Path) -> None:
    recs: list[NpxVoteRecord] = []
    holdings: list[HoldingRecord] = []
    for i in range(1, 21):
        cik, cusip = f"{i:010d}", f"{100000000 + i}"
        vote = VoteChoice.AGAINST if i <= 4 else VoteChoice.FOR
        recs.append(_npx(f"Co{i}", cik, cusip, vote, year=2026))
        holdings.append(_holding(cik, cusip, weight_bps=float(30 - i), name=f"Co{i}"))
    # 2025년 레코드와 frequency 레코드는 2026 평가 표본에서 제외
    recs.append(_npx("OldCo", "0000000099", "999999999", VoteChoice.AGAINST, year=2025))
    recs.append(
        _npx(
            "FreqCo",
            "0000000098",
            "888888888",
            VoteChoice.AGAINST,
            year=2026,
            desc="Advisory Vote on Frequency of Say-on-Pay",
        )
    )
    tickers = {f"{i:010d}": f"T{i:02d}" for i in range(1, 21)}

    sel1 = select_eval_sample(
        recs, target_year=2026, seed=2026, cik_tickers=tickers, holdings=holdings
    )
    sel2 = select_eval_sample(
        recs, target_year=2026, seed=2026, cik_tickers=tickers, holdings=holdings
    )
    assert sel1 == sel2
    assert sel1.against_count == 4 and sel1.for_sampled_count == 4 and len(sel1.rows) == 8
    assert {r.cik for r in sel1.rows if r.stratum == "against_all"} == {
        f"{i:010d}" for i in range(1, 5)
    }

    pilot = select_pilot_targets(recs, holdings, target_year=2026, count=15, cik_tickers=tickers)
    assert len(pilot) == 15
    assert all(f"{i:010d}" in {r.cik for r in pilot} for i in range(1, 5))

    csv_path = tmp_path / "eval_2026.csv"
    manifest_path = tmp_path / "eval_2026.manifest.json"
    write_target_csv(sel1.rows, csv_path, manifest_path=manifest_path, seed=2026)
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert len(parsed) == 8
    assert {"cik", "ticker", "year"} <= set(parsed[0].keys())
    assert all(r["cik"].isdigit() and r["year"] == "2026" for r in parsed)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["total"] == 8 and manifest["seed"] == 2026 and len(manifest["csv_sha256"]) == 64
