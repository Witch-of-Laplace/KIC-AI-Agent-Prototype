"""이슈 #6: 8-K Item 5.07 주총 결과 표 파서 (합성 fixture)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.__main__ import main
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_URL, archive_url
from kic_proxy_agent.ingest.vote_results import parse_item_507, say_on_pay_result
from kic_proxy_agent.schemas import AgendaType
from tests.edgar_fakes import FakeTransport, make_client

HTML = (Path(__file__).parent / "fixtures" / "8k_item507.htm").read_text(encoding="utf-8")
ACC = "0000000002-25-000003"


def test_parses_simple_vote_tables_and_skips_director_and_frequency() -> None:
    results = parse_item_507(HTML, cik="2222", accession_number=ACC)
    assert [r.agenda_type for r in results] == [
        AgendaType.SAY_ON_PAY,
        AgendaType.AUDITOR_RATIFICATION,
    ]
    auditor = results[1]
    assert (auditor.votes_for, auditor.votes_against, auditor.broker_non_votes) == (
        990_000,
        5_000,
        0,  # 원문 대시(—)는 0
    )


def test_say_on_pay_support_and_source() -> None:
    sop = say_on_pay_result(parse_item_507(HTML, cik="2222", accession_number=ACC))
    assert sop is not None
    assert sop.cik == "0000002222" and sop.meeting_date == "2025-05-14"
    assert (sop.votes_for, sop.votes_against, sop.abstentions, sop.broker_non_votes) == (
        650_000,
        300_000,
        10_000,
        40_000,
    )
    assert sop.support_pct() == 68.42
    assert sop.support_pct(include_abstentions=True) == 67.71
    assert sop.source_accession_number == ACC
    assert sop.source_section == "Item 5.07 table[1]"
    assert "Named Executive Officer Compensation" in sop.proposal_desc


def test_missing_meeting_date_raises_and_no_sop_returns_none() -> None:
    with pytest.raises(ValueError):
        parse_item_507("<p>Item 5.07</p><table></table>", cik="1", accession_number=ACC)
    assert say_on_pay_result([]) is None


def test_cli_vote_results_selects_item_507_filings(tmp_path: Path) -> None:
    sub = {
        "cik": "2222",
        "name": "SYNTH",
        "filings": {
            "recent": {
                "form": ["8-K", "8-K"],
                "accessionNumber": [ACC, "0000000002-25-000001"],
                "filingDate": ["2025-05-16", "2025-02-01"],
                "primaryDocument": ["e507.htm", "e202.htm"],
                "items": ["5.07", "2.02,9.01"],
            }
        },
    }
    routes = {
        SUBMISSIONS_URL.format(cik="0000002222"): [HttpResponse(200, json.dumps(sub).encode())],
        archive_url("2222", ACC, "e507.htm"): [HttpResponse(200, HTML.encode())],
    }
    transport = FakeTransport(routes)
    out = tmp_path / "vr"
    code = main(
        ["vote-results", "2222", "--out", str(out)], client=make_client(tmp_path, transport)
    )
    assert code == 0
    saved = json.loads((out / "2222.json").read_text(encoding="utf-8"))
    assert [r["agenda_type"] for r in saved] == ["say_on_pay", "auditor_ratification"]
    assert not any("e202" in url for url, _ in transport.calls)  # 5.07 아닌 8-K는 안 받음
