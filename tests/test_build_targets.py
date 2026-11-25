"""이슈 #7·#8 일괄 생성 CLI(`eval/build_targets.py`) 단위·E2E 테스트."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from eval.build_targets import build_targets, main
from kic_proxy_agent.schemas import AgendaType, HoldingRecord, NpxVoteRecord, VoteChoice
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=1, default=lambda m: m.model_dump()),
        encoding="utf-8",
    )


def test_build_targets_cli_end_to_end_with_batch_audit(tmp_path: Path) -> None:
    kic_dir = tmp_path / "kic"
    out_dir = tmp_path / "targets"
    batch_dir = tmp_path / "batch"

    mtg = SampleSecProvider().fetch_meeting("acorp")
    _write_json(batch_dir / "acorp_2026.meeting.json", mtg.model_dump(mode="json"))

    holdings = [
        HoldingRecord(
            cusip="037833100",
            issuer_name=mtg.company_name,
            ticker=mtg.ticker,
            cik=mtg.cik,
            value_usd_thousands=2500.0,
            weight_bps=25.0,
            report_period="2025-12-31",
        )
    ]
    npx_records = [
        NpxVoteRecord(
            issuer_name=mtg.company_name,
            cusip="037833100",
            cik=mtg.cik,
            meeting_date=mtg.meeting_date,
            proposal_desc="Advisory Vote on Executive Compensation",
            agenda_type=AgendaType.SAY_ON_PAY,
            management_rec=VoteChoice.FOR,
            kic_vote=VoteChoice.AGAINST,
            filing_year=2026,
        ),
        NpxVoteRecord(
            issuer_name=mtg.company_name,
            cusip="037833100",
            cik=mtg.cik,
            meeting_date=mtg.meeting_date,
            proposal_desc="Elect Director Jane Doe",
            agenda_type=AgendaType.DIRECTOR_ELECTION,
            management_rec=VoteChoice.FOR,
            kic_vote=VoteChoice.FOR,
            filing_year=2026,
        ),
    ]
    for i in range(1, 7):
        cik, cusip = f"{i:010d}", f"{200000000 + i}"
        holdings.append(
            HoldingRecord(
                cusip=cusip,
                issuer_name=f"PeerCo {i}",
                ticker=f"PR{i}",
                cik=cik,
                value_usd_thousands=1000.0,
                weight_bps=float(20 - i),
                report_period="2025-12-31",
            )
        )
        npx_records.append(
            NpxVoteRecord(
                issuer_name=f"PeerCo {i}",
                cusip=cusip,
                cik=cik,
                meeting_date="2026-05-20",
                proposal_desc="Advisory Vote on Executive Compensation",
                agenda_type=AgendaType.SAY_ON_PAY,
                management_rec=VoteChoice.FOR,
                kic_vote=VoteChoice.AGAINST if i == 1 else VoteChoice.FOR,
                filing_year=2026,
            )
        )

    _write_json(kic_dir / "13f_2025-12-31.json", {"holdings": holdings})
    _write_json(kic_dir / "npx_2026.json", {"records": npx_records})

    rc = main(
        [
            "--kic-dir",
            str(kic_dir),
            "--out-dir",
            str(out_dir),
            "--year",
            "2026",
            "--pilot-count",
            "5",
            "--batch-dir",
            str(batch_dir),
            "--audit-size",
            "10",
        ]
    )
    assert rc == 0

    summary = json.loads((out_dir / "us_npx_summary.json").read_text(encoding="utf-8"))
    assert summary["us_npx_records"] == 8

    with (out_dir / "eval_2026.csv").open(encoding="utf-8-sig", newline="") as f:
        eval_rows = list(csv.DictReader(f))
    # 반대 2건(A사 + PeerCo 1) + 동수 찬성 2건 = 총 4곳
    assert len(eval_rows) == 4
    assert {r["ticker"] for r in eval_rows} >= {mtg.ticker, "PR1"}

    with (out_dir / "pilot_5_2026.csv").open(encoding="utf-8-sig", newline="") as f:
        pilot_rows = list(csv.DictReader(f))
    assert len(pilot_rows) == 5

    with (out_dir / "npx_audit_10.csv").open(encoding="utf-8-sig", newline="") as f:
        audit_rows = list(csv.DictReader(f))
    assert len(audit_rows) == 2
    assert {r["agenda_id"] for r in audit_rows} == {"AG-01", "AG-03"}


def test_build_targets_missing_kic_cache_returns_error(tmp_path: Path) -> None:
    rc = main(["--kic-dir", str(tmp_path / "empty"), "--out-dir", str(tmp_path / "out")])
    assert rc == 1
    assert build_targets.__name__ == "build_targets"
