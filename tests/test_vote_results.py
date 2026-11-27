"""이슈 #6: 8-K Item 5.07 주총 결과 표 파서 (합성 fixture)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.__main__ import main
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_BASE, SUBMISSIONS_URL, archive_url
from kic_proxy_agent.ingest.vote_results import (
    load_vote_results,
    parse_item_507,
    say_on_pay_result,
)
from kic_proxy_agent.schemas import AgendaType
from tests.edgar_fakes import FakeTransport, make_client

HTML = (Path(__file__).parent / "fixtures" / "8k_item507.htm").read_text(encoding="utf-8")
ACC = "0000000002-25-000003"


def test_parses_simple_vote_tables_and_skips_director_and_frequency() -> None:
    skipped: list[str] = []
    results = parse_item_507(HTML, cik="2222", accession_number=ACC, skipped=skipped)
    assert [r.agenda_type for r in results] == [
        AgendaType.SAY_ON_PAY,
        AgendaType.AUDITOR_RATIFICATION,
        AgendaType.SHAREHOLDER_PROPOSAL,
    ]
    # 이사 후보별 표·빈도 표는 위치와 사유를 남기고 건너뛴다
    assert [s.split(":")[0] for s in skipped] == [
        f"{ACC} Item 5.07 table[0]",
        f"{ACC} Item 5.07 table[2]",
    ]
    auditor = results[1]
    assert (auditor.votes_for, auditor.votes_against, auditor.broker_non_votes) == (
        990_000,
        5_000,
        0,  # 원문 대시(—)는 0
    )


def test_shareholder_proposal_on_compensation_is_not_say_on_pay() -> None:
    # 'Shareholder Proposal Regarding Executive Compensation …'은 주주제안 (머리행 'Votes For' 변형)
    shp = parse_item_507(HTML, cik="2222", accession_number=ACC)[2]
    assert shp.agenda_type is AgendaType.SHAREHOLDER_PROPOSAL
    assert (shp.votes_for, shp.votes_against, shp.abstentions) == (200_000, 750_000, 10_000)
    assert shp.source_section == "Item 5.07 table[4]"
    sop = say_on_pay_result(parse_item_507(HTML, cik="2222", accession_number=ACC))
    assert sop is not None and sop.source_section == "Item 5.07 table[1]"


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


ACC_BAD = "0000000002-24-000007"  # 주총일 문장이 없는 형식 다른 8-K


def _transport(cik: str, docs: dict[str, tuple[str, str, str]]) -> FakeTransport:
    """docs: {accession: (filingDate, items, html)}. e202 8-K(5.07 아님)도 목록에 둔다."""
    sub = {
        "cik": cik,
        "name": "SYNTH",
        "filings": {
            "recent": {
                "form": ["8-K"] * (len(docs) + 1),
                "accessionNumber": [*docs, "0000000002-25-000001"],
                "filingDate": [d for d, _, _ in docs.values()] + ["2025-02-01"],
                "primaryDocument": [f"e{i}.htm" for i in range(len(docs))] + ["e202.htm"],
                "items": [it for _, it, _ in docs.values()] + ["2.02,9.01"],
            }
        },
    }
    routes = {
        SUBMISSIONS_URL.format(cik=f"{int(cik):010d}"): [
            HttpResponse(200, json.dumps(sub).encode())
        ]
    }
    for i, (acc, (_, _, html)) in enumerate(docs.items()):
        routes[archive_url(cik, acc, f"e{i}.htm")] = [HttpResponse(200, html.encode())]
    return FakeTransport(routes)


def test_cli_vote_results_selects_item_507_filings(tmp_path: Path) -> None:
    transport = _transport(
        "2222",
        {
            ACC: ("2025-05-16", "5.07", HTML),
            ACC_BAD: ("2024-05-20", "5.07,9.01", "<p>Item 5.07</p><table></table>"),
        },
    )
    out = tmp_path / "vr"
    code = main(
        ["vote-results", "2222", "--out", str(out)], client=make_client(tmp_path, transport)
    )
    assert code == 0
    saved = json.loads((out / "2222.json").read_text(encoding="utf-8"))
    assert [r["agenda_type"] for r in saved["results"]] == [
        "say_on_pay",
        "auditor_ratification",
        "shareholder_proposal",
    ]
    # 형식이 다른 8-K 하나는 회사 전체를 버리지 않고 skipped로 남는다
    assert any(s.startswith(f"{ACC_BAD}:") for s in saved["skipped"])
    assert not any("e202" in url for url, _ in transport.calls)  # 5.07 아닌 8-K는 안 받음


def test_cli_vote_results_warns_when_no_say_on_pay(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    odd = HTML.replace("Named Executive Officer Compensation", "Something Else")
    transport = _transport("3333", {ACC: ("2025-05-16", "5.07", odd)})
    out = tmp_path / "vr"
    assert (
        main(["vote-results", "3333", "--out", str(out)], client=make_client(tmp_path, transport))
        == 0
    )
    assert "say-on-pay 결과 0건" in capsys.readouterr().err


def test_load_vote_results_reads_older_submission_pages(tmp_path: Path) -> None:
    # 424B2를 많이 내는 회사(WFC 등)는 recent 약 1,000건이 since 이후 일부만 덮는다 → 오래된 페이지도 읽는다
    acc_old = "0000000002-25-000099"
    transport = _transport("2222", {ACC: ("2026-04-30", "5.07", HTML)})
    sub_url = SUBMISSIONS_URL.format(cik="0000002222")
    sub = json.loads(transport.responses[sub_url][0].body)
    sub["filings"]["files"] = [
        {
            "name": "CIK0000002222-submissions-001.json",
            "filingFrom": "2025-01-02",
            "filingTo": "2025-12-30",
        },
        {
            "name": "CIK0000002222-submissions-002.json",
            "filingFrom": "2019-01-02",
            "filingTo": "2023-12-29",
        },
    ]
    transport.responses[sub_url] = [HttpResponse(200, json.dumps(sub).encode())]
    older = {
        "form": ["8-K", "424B2"],
        "accessionNumber": [acc_old, "0000000002-25-000100"],
        "filingDate": ["2025-04-30", "2025-04-29"],
        "primaryDocument": ["old.htm", "p.htm"],
        "items": ["5.07,9.01", ""],
    }
    transport.responses[SUBMISSIONS_BASE + "CIK0000002222-submissions-001.json"] = [
        HttpResponse(200, json.dumps(older).encode())
    ]
    transport.responses[archive_url("2222", acc_old, "old.htm")] = [
        HttpResponse(200, HTML.replace("May 14, 2025", "May 15, 2024").encode())
    ]
    loaded = load_vote_results(make_client(tmp_path, transport), "2222", since="2024-01-01")
    assert {(r.source_accession_number, r.meeting_date) for r in loaded.results} == {
        (ACC, "2025-05-14"),
        (acc_old, "2024-05-15"),
    }
    # since 이전만 담은 페이지(2019~2023)는 받지 않는다
    assert not any("submissions-002" in url for url, _ in transport.calls)
