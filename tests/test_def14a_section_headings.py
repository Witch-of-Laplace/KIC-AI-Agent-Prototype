"""이슈 #86: 굵지 않은 SCT·CD&A 헤딩 섹션 분리, 목차 링크 제외, CD&A 하위 섹션 묶기.

실원문 발췌(tests/fixtures/real_excerpts/*_soft_headings.htm, 출처는 각 파일 머리 주석)와 합성 HTML.
"""

from pathlib import Path

from kic_proxy_agent.ingest.comp_extract import CompExtraction, enrich_say_on_pay
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType

EXCERPTS = Path(__file__).parent / "fixtures" / "real_excerpts"


def _keys(html: str | bytes) -> list[str]:
    return [s.key for s in parse_def14a(html).sections]


def test_snow_uppercase_non_bold_headings_split_sections() -> None:
    # 유형: font-weight:400, 글꼴(Lato Black)·크기·대문자로만 구분되는 헤딩
    parsed = parse_def14a((EXCERPTS / "snow_soft_headings.htm").read_bytes())
    cda, sct = parsed.section("CDA"), parsed.section("SCT")
    assert cda is not None and cda.heading == "COMPENSATION DISCUSSION AND ANALYSIS"
    assert cda.text.startswith("OVERVIEW\nThis Compensation Discussion and Analysis provides")
    assert sct is not None and sct.heading == "SUMMARY COMPENSATION TABLE"
    assert sct.text.startswith("The following table presents all of the compensation")
    assert "SUMMARY COMPENSATION TABLE" not in cda.text


def test_amzn_soft_sct_heading_then_bold_table_title_stays_one_section() -> None:
    # 유형: 크기·색만 다른 "Summary Compensation Table" 뒤 굵은 "2025 Summary Compensation Table"
    parsed = parse_def14a((EXCERPTS / "amzn_soft_headings.htm").read_bytes())
    keys = [s.key for s in parsed.sections]
    assert "CDA" in keys and keys.count("SCT") == 1 and "SCT-2" not in keys
    sct = parsed.section("SCT")
    assert sct.heading == "Summary Compensation Table"
    assert sct.text.splitlines()[-1] == "2025 Summary Compensation Table"
    assert parsed.section("CDA").text.startswith("Overview\nOur executive compensation philosophy")


def test_toc_link_and_sentences_are_not_headings() -> None:
    html = (
        "<p><a href='#cda'>Compensation Discussion and Analysis</a></p>"
        "<p><a href='#sct'>2025 Summary Compensation Table</a></p>"
        "<p>See our Compensation Discussion and Analysis for details.</p>"
        "<p>Summary Compensation Table (continued)</p>"
        "<p>Amounts reported in the Summary Compensation Table.</p>"
    )
    assert _keys(html) == ["COVER"]


def test_external_link_title_paragraph_is_still_a_heading() -> None:
    # href가 문서 밖(#이 아닌) 링크면 목차 항목이 아니다
    html = (
        "<p><a href='https://example.com/cda'>Compensation Discussion and Analysis</a></p><p>x</p>"
    )
    assert "CDA" in _keys(html)


def test_repeated_soft_header_does_not_split_section() -> None:
    html = (
        "<p>Compensation Discussion and Analysis</p><p>Body one.</p>"
        "<table><tr><td>a</td><td>b</td></tr></table>"
        "<p>Compensation Discussion and Analysis</p><p>Body two.</p>"
    )
    parsed = parse_def14a(html)
    assert [s.key for s in parsed.sections] == ["CDA"]
    assert "Body one." in parsed.section("CDA").text and "Body two." in parsed.section("CDA").text


def test_bold_headings_and_proposals_unchanged() -> None:
    html = (
        "<p><b>Proposal 2 — Advisory Vote on Executive Compensation</b></p><p>Vote FOR.</p>"
        "<p><b>Compensation Discussion and Analysis</b></p><p>Text.</p>"
        "<p><b>Summary Compensation Table</b></p><p>Table intro.</p>"
    )
    assert _keys(html) == ["PROP-2", "CDA", "SCT"]


_SPAN_HTML = (
    "<p><b>Compensation Discussion and Analysis</b></p>"
    "<p><b>Executive Summary</b></p><p>The committee approved a one-time retention award.</p>"
    "<p><b>Pay Elements</b></p><p>Base salary.</p>"
    "<p><b>Summary Compensation Table</b></p><p>SCT intro.</p>"
    "<p><b>Other Matters</b></p><p>Later.</p>"
)


def test_section_span_collects_cda_subsections_until_next_known_section() -> None:
    parsed = parse_def14a(_SPAN_HTML)
    assert [s.key for s in parsed.section_span("CDA")] == [
        "CDA",
        "EXECUTIVE-SUMMARY",
        "PAY-ELEMENTS",
    ]
    assert parsed.section_span("MISSING") == []
    # 쪽마다 반복되는 굵은 CD&A 쪽머리(CDA-2)는 같은 묶음으로 이어지고, 안건 헤딩에서 멈춘다
    html = (
        "<p><b>Compensation Discussion and Analysis</b></p><p>Intro.</p>"
        "<p><b>Executive Summary</b></p><p>A.</p>"
        "<p><b>Compensation Discussion and Analysis</b></p><p>Page two.</p>"
        "<p><b>Proposal 3 — Ratification of Auditors</b></p><p>Vote FOR.</p>"
    )
    span = [s.key for s in parse_def14a(html).section_span("CDA")]
    assert span == ["CDA", "EXECUTIVE-SUMMARY", "CDA-2"]


def test_say_on_pay_red_flags_read_cda_subsections_with_their_doc_ids() -> None:
    parsed = parse_def14a(_SPAN_HTML)
    assert parsed.section("CDA").text == ""  # 헤딩 바로 뒤가 굵은 소제목이라 CDA 자체 본문은 빔
    agenda = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
    )
    out = enrich_say_on_pay(agenda, parsed, CompExtraction())
    assert "RF-COMP-03" in out.detected_red_flags
    assert "SEC-EXECUTIVE-SUMMARY" in out.source_doc_ids
