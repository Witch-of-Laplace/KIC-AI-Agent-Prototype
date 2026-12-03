"""KIC 캐시(13F·N-PX·8-K 5.07) → EdgarSecProvider 주입값 (사전 Tier 입력 연결)."""

import json
from pathlib import Path

from kic_proxy_agent.ingest.kic_context import load_kic_context


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_missing_dir_injects_nothing(tmp_path: Path) -> None:
    ctx = load_kic_context(tmp_path / "none")
    assert ctx.provider_kwargs() == {}
    assert load_kic_context(None).provider_kwargs() == {}


def test_reads_13f_npx_and_vote_results(tmp_path: Path) -> None:
    _write(
        tmp_path / "13f_2026-03-31.json",
        {
            "holdings": [
                {
                    "cusip": "883556102",
                    "issuer_name": "THERMO FISHER",
                    "cik": "0000097745",
                    "value_usd_thousands": 1.0,
                    "weight_bps": 27.1,
                    "report_period": "2026-03-31",
                }
            ]
        },
    )
    _write(
        tmp_path / "npx_2025.json",
        {
            "records": [
                {
                    "issuer_name": "THERMO FISHER",
                    "cik": "0000097745",
                    "meeting_date": "2025-05-21",
                    "proposal_desc": "Advisory vote on executive compensation",
                    "agenda_type": "say_on_pay",
                    "kic_vote": "against",
                    "filing_year": 2025,
                }
            ]
        },
    )
    _write(
        tmp_path / "vote_results" / "0000097745.json",
        {
            "results": [
                {
                    "cik": "0000097745",
                    "meeting_date": "2025-05-21",
                    "agenda_type": "say_on_pay",
                    "proposal_desc": "say on pay",
                    "votes_for": 35,
                    "votes_against": 65,
                }
            ]
        },
    )
    ctx = load_kic_context(tmp_path)
    kw = ctx.provider_kwargs()
    assert set(kw) == {"holdings", "npx_records", "vote_results"}
    assert kw["holdings"][0].weight_bps == 27.1
    assert kw["npx_records"][0].kic_vote.value == "against"
    assert kw["vote_results"][0].votes_against == 65
    assert "13F 1행(1분기)" in ctx.describe()
