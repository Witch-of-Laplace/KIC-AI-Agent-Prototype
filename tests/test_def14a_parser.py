"""이슈 #12: DEF 14A 파서 — 섹션 분할·표·각주 ID·Inline XBRL (합성 fixture, 네트워크 없음)."""

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.def14a_parser import classify_heading, parse_def14a, parse_number
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import archive_url
from kic_proxy_agent.schemas import DocumentChunk
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.edgar_fakes import FakeTransport, make_client

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def bold():
    return parse_def14a((FIXTURES / "def14a_bold.htm").read_bytes())


@pytest.fixture(scope="module")
def tables():
    return parse_def14a((FIXTURES / "def14a_tables.htm").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def edge():
    return parse_def14a((FIXTURES / "def14a_edge.htm").read_bytes())


# --- 섹션 분할 ---------------------------------------------------------------


def test_bold_and_style_headings_split_sections(bold) -> None:
    """<b>, style font-weight:bold/700 헤딩으로 나누고 본문 중 굵은 머리말은 헤딩이 아니다."""
    assert [s.doc_id for s in bold.sections] == [
        "SEC-NOTICE-OF-2026-ANNUAL-MEETING-OF-SHAREHO",
        "SEC-PROP-1",
        "SEC-BOARD-MEETINGS",
        "SEC-CDA",
        "SEC-SCT",
        "SEC-PVP",
        "SEC-PROP-3",
        "SEC-AUDIT-FEES",
    ]
    cda = bold.section("CDA")
    assert cda is not None and cda.name == "Compensation Discussion and Analysis"
    assert "Base Salary." in cda.text
    assert bold.section("PROP-1").heading == "PROPOSAL NO. 1 — ELECTION OF DIRECTORS"


def test_headings_in_tables_and_h_tags_and_toc_skipped(tables) -> None:
    """한 칸짜리 표 헤딩·h태그를 인식하고, 목차 표는 섹션을 만들지 않는다. 중복 키는 -2."""
    assert [s.doc_id for s in tables.sections] == [
        "SEC-COVER",
        "SEC-DIRECTOR-NOMINEES",
        "SEC-SCT",
        "SEC-PROP-4",
        "SEC-PROP-4-2",
    ]
    assert tables.tables[0].section_doc_id == "SEC-COVER"  # 목차 표는 앞부분에 남는다


def test_pages_follow_page_breaks(bold) -> None:
    assert bold.section("NOTICE-OF-2026-ANNUAL-MEETING-OF-SHAREHO").page == 1
    assert bold.section("PROP-1").page == 2
    assert bold.section("SCT").page == 3


def test_parse_is_deterministic(bold) -> None:
    again = parse_def14a((FIXTURES / "def14a_bold.htm").read_bytes())
    assert again.to_chunks() == bold.to_chunks()


def test_meeting_date_from_source_only(bold, tables) -> None:
    assert bold.meeting_date == "2026-05-14"
    assert tables.meeting_date is None  # 원문에 없으면 만들지 않는다


# --- 표·각주 ------------------------------------------------------------------


def test_table_rows_and_columns_preserved(bold) -> None:
    sct = bold.tables_in("SCT")[0]
    assert sct.doc_id == "SEC-SCT-TABLE-1"
    assert len(sct.rows) == 3 and all(len(r) == 5 for r in sct.rows)
    assert sct.rows[1] == ["Jane Roe, CEO", "2025", "1,000,000", "8,500,000", "9,800,000"]
    assert sct.rows[0][3] == "Stock Awards ($)(1)"


def test_table_footnotes_linked_by_marker(bold) -> None:
    sct = bold.tables_in("SCT")[0]
    refs = {(r.row, r.col): r.footnote_doc_id for r in sct.footnote_refs}
    assert refs == {(0, 3): "FN-SEC-SCT-TABLE-1-1", (2, 0): "FN-SEC-SCT-TABLE-1-2"}
    fn = bold.footnote("FN-SEC-SCT-TABLE-1-2")
    assert fn is not None and fn.text == "Mr. Poe joined on March 1, 2025."
    assert fn.section == "Summary Compensation Table — Footnote 2"
    # 각주 문단은 섹션 본문에 섞이지 않는다
    assert "joined" not in bold.section("SCT").text


def test_body_footnote_linked_to_section(bold) -> None:
    sec = bold.section("BOARD-MEETINGS")
    assert [r.footnote_doc_id for r in sec.footnote_refs] == ["FN-SEC-BOARD-MEETINGS-STAR"]
    assert "71%" in bold.footnote("FN-SEC-BOARD-MEETINGS-STAR").text


def test_footnote_table_after_table(tables) -> None:
    sct = tables.tables_in("SCT")[0]
    refs = {(r.row, r.col): r.footnote_doc_id for r in sct.footnote_refs}
    assert refs == {(1, 2): "FN-SEC-SCT-TABLE-1-STAR", (2, 2): "FN-SEC-SCT-TABLE-1-DAGGER"}
    assert len(tables.tables_in("SCT")) == 1  # 각주 표는 표로 따로 세지 않는다


def test_to_chunks_matches_document_chunk_contract(bold) -> None:
    chunks = bold.to_chunks()
    assert all(isinstance(c, DocumentChunk) for c in chunks)
    ids = [c.doc_id for c in chunks]
    assert len(ids) == len(set(ids))
    kinds = {c.doc_id: c.kind for c in chunks}
    assert kinds["SEC-SCT"] == "section"
    assert kinds["SEC-SCT-TABLE-1"] == "table"
    assert kinds["FN-SEC-SCT-TABLE-1-1"] == "footnote"
    table = next(c for c in chunks if c.doc_id == "SEC-AUDIT-FEES-TABLE-1")
    assert "Audit fees | $3,100,000" in table.text


# --- Inline XBRL ---------------------------------------------------------------


def test_ix_facts_with_scale_sign_and_location(bold) -> None:
    facts = {f.name: f for f in bold.facts}
    peo = facts["ecd:PeoTotalCompAmt"]
    assert peo.value == 9_800_000 and peo.context_ref == "c-1"
    assert (peo.doc_id, peo.row, peo.col) == ("SEC-SCT-TABLE-1", 1, 4)
    assert facts["ecd:PeoActuallyPaidCompAmt"].value == 7_250_000  # scale=3
    assert facts["ecd:TotalShareholderRtnAmt"].value == pytest.approx(112.40)
    ni = facts["us-gaap:NetIncomeLoss"]
    assert ni.value == -45_300_000 and ni.section == "Pay Versus Performance"  # sign="-"
    name = facts["ecd:PeoName"]
    assert name.kind == "nonNumeric" and name.text == "Jane Roe" and name.doc_id == "SEC-PVP"
    hidden = facts["dei:EntityRegistrantName"]
    assert hidden.doc_id is None and hidden.section == "ix:hidden"


def test_ix_contexts_and_ecd_filter(bold) -> None:
    ctx = bold.contexts["c-2"]
    assert ctx.end_date == "2025-12-31"
    assert ctx.dims == {"ecd:IndividualAxis": "syn:JaneRoeMember"}
    assert {f.name for f in bold.ecd_facts()} == {
        "ecd:PeoTotalCompAmt",
        "ecd:PeoActuallyPaidCompAmt",
        "ecd:TotalShareholderRtnAmt",
        "ecd:PeoName",
    }


# --- 숫자 정규화 ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("$1,234", 1234.0),
        ("(12,500)", -12500.0),
        ("(45)", -45.0),
        ("8,500,000(1)", 8_500_000.0),
        ("5,000,000 *", 5_000_000.0),
        ("12.5%", 12.5),
        ("—", None),
        ("", None),
        ("N/A", None),
    ],
)
def test_parse_number(text: str, expected: float | None) -> None:
    assert parse_number(text) == expected


# --- EdgarSecProvider 연결 (가짜 전송) ------------------------------------------


def test_edgar_provider_fills_documents_from_parser(tmp_path: Path) -> None:
    from tests.test_edgar_filings import CIK, _routes

    routes = _routes(CIK, "TEST CORP")
    doc_url = archive_url(CIK, "0000000003-26-000003", "def14a.htm")
    routes[doc_url] = [HttpResponse(200, (FIXTURES / "def14a_bold.htm").read_bytes())]
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(routes)))
    bundle = provider.fetch_meeting(CIK)

    assert bundle.meeting_date == "2026-05-14"
    assert "SEC-SCT-TABLE-1" in {d.doc_id for d in bundle.documents}
    parsed = provider.parsed_documents[bundle.meeting_id]
    assert parsed.tables_in("SCT")[0].rows[1][4] == "9,800,000"


# --- 리뷰 반영: 줄바꿈·여러 문단 각주·분류·ix 텍스트 블록 ----------------------


def test_br_inside_bold_heading_keeps_one_proposal_section(edge) -> None:
    """'<b>PROPOSAL NO. 1<br>ELECTION OF DIRECTORS</b>'는 헤딩 하나, 본문은 PROP-1에 붙는다."""
    prop = edge.section("PROP-1")
    assert prop is not None and prop.heading == "PROPOSAL NO. 1 ELECTION OF DIRECTORS"
    assert "vote FOR each nominee" in prop.text
    assert "recommended by the committee" in prop.text
    assert edge.section("DIRECTOR-NOMINEES") is None


def test_br_and_block_tags_inside_cells_insert_separator(edge) -> None:
    rows = edge.tables_in("SCT")[0].rows
    assert rows[0][0] == "Name and Principal Position"
    assert rows[1][0] == "Jane Roe Chief Executive Officer"
    assert rows[2][0] == "John Poe Chief Financial Officer"


def test_multi_paragraph_footnote_keeps_table_link(edge) -> None:
    sct = edge.tables_in("SCT")[0]
    refs = {(r.row, r.col): r.footnote_doc_id for r in sct.footnote_refs}
    assert refs == {(1, 2): "FN-SEC-SCT-TABLE-1-3", (2, 2): "FN-SEC-SCT-TABLE-1-1"}
    assert "second paragraph" in edge.footnote("FN-SEC-SCT-TABLE-1-1").text
    assert "second paragraph" not in edge.section("SCT").text
    assert edge.footnote("FN-SEC-SCT-3") is None


@pytest.mark.parametrize(
    ("title", "key"),
    [
        (
            "Admission and Attendance at the Annual Meeting",
            "ADMISSION-AND-ATTENDANCE-AT-THE-ANNUAL-M",
        ),
        ("Attendance at the Virtual Meeting", "ATTENDANCE-AT-THE-VIRTUAL-MEETING"),
        ("Director Attendance at Board Meetings", "BOARD-MEETINGS"),
        ("Board and Committee Attendance", "BOARD-MEETINGS"),
        ("Attendance of Directors", "BOARD-MEETINGS"),
    ],
)
def test_attendance_only_with_board_or_director(title: str, key: str) -> None:
    assert classify_heading(title)[0] == key


def test_ix_text_block_wrapping_blocks_keeps_location(edge) -> None:
    facts = {f.name: f for f in edge.facts}
    block = facts["ecd:PvpTableTextBlock"]
    assert (block.doc_id, block.section) == ("SEC-PVP", "Pay Versus Performance")
    assert "112.40" in block.text
    policy = facts["ecd:PvpTablePolicy"]
    assert (policy.doc_id, policy.section) == ("SEC-PVP-TABLE-2", "Pay Versus Performance")


def test_meeting_date_ignores_next_years_meeting() -> None:
    """다음 해 주총 안내(주주제안 마감 등)의 날짜가 먼저 나와도 이번 주총일을 고른다 (HAL·NDSN 실원문)."""
    html = (
        b"<html><body><p><b>NOTICE OF ANNUAL MEETING</b></p>"
        b"<p>Our 2027 Annual Meeting of Shareholders is expected to be held on May 19, 2027.</p>"
        b"<p>The 2026 Annual Meeting of Shareholders will be held on Wednesday, May 20, 2026.</p>"
        b"</body></html>"
    )
    assert parse_def14a(html).meeting_date == "2026-05-20"


def test_meeting_date_conducted_format() -> None:
    html = (
        b"<html><body><p>The annual meeting will be conducted in an audio-only format on "
        b"Monday, March 2, 2026, at 8:30 a.m.</p>"
        b"<p>The 2027 annual meeting will be held on March 2, 2027.</p></body></html>"
    )
    assert parse_def14a(html).meeting_date == "2026-03-02"


def test_non_meeting_events_are_not_meeting_dates() -> None:
    """'meeting' 문맥 없는 일정(액면분할·실적발표·CEO 교체)은 주총일 후보가 아니다."""
    html = (
        b"<html><body><p>The 2026 Annual Meeting will be held on May 20, 2026.</p>"
        b"<p>The reverse stock split will take place on January 5, 2026.</p>"
        b"<p>Our earnings call will be hosted by our CFO on February 3, 2026.</p>"
        b"<p>The CEO transition will take place effective on April 1, 2026.</p></body></html>"
    )
    parsed = parse_def14a(html)
    assert parsed.meeting_date == "2026-05-20"
    assert parsed.meeting_date_candidates == ["2026-05-20"]


def test_capitalized_to_be_held_heading() -> None:
    """표지 제목 'To Be Held on May 20, 2026'(AMZN·SNOW·TMO 실원문 형식)."""
    html = b"<html><body><p>Annual Meeting of Shareholders To Be Held on May 20, 2026</p></body></html>"
    assert parse_def14a(html).meeting_date == "2026-05-20"
