"""#150 TMO 진단에서 나온 수집 단계 구조 문제 (LLM 없음).

1. 글머리표 한 줄짜리 표(`• Chubb Limited`)가 따로 떨어져 누구의 값인지 모르는 조각이 됐다
   → 섹션 본문에도 `• …` 줄로 함께 싣고, 이사 겸직 근거는 이름이 든 섹션으로 단다.
2. 쪽마다 반복되는 `<a href="#toc">Table of Contents</a>`를 제목으로 읽어 본문이 쪽마다 끊겼다.
3. 쪽 꼬리말 표("2025 Proxy Statement | 3")가 검색 조각으로 남았다.
"""

from kic_proxy_agent.ingest.def14a_parser import is_page_footer, parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors


def _bullet(v: str) -> str:
    return f"<table><tr><td>•</td><td></td><td>{v}</td></tr></table>"


BIO = (
    "<p><b>Election of Directors</b></p>"
    "<table><tr><th>Nominee</th><th>Independent</th></tr><tr><td>Nelson J. Chai</td><td></td></tr></table>"
    "<p><b>Director Nominees</b></p>"
    "<p>Professional highlights</p>"
    + _bullet("DailyPay")
    + "<p>Other current directorships:</p>"
    + _bullet("Chubb Limited")
    + "<p>Director qualifications</p>"
    "<p>Mr. Chai currently serves as the Chief Executive Officer of DailyPay, a worktech platform, "
    "where he previously served as Executive Chair.</p>"
)


def test_bullet_rows_stay_in_section_text_and_director_source_names_director() -> None:
    parsed = parse_def14a(BIO)
    sec = next(s for s in parsed.sections if "Chubb" in s.text)
    assert "Other current directorships:\n• Chubb Limited\nDirector qualifications" in sec.text
    assert any(t.rows == [["•", "", "Chubb Limited"]] for t in parsed.tables)  # 표도 남는다
    chai = extract_directors(parsed).get("Nelson J. Chai")
    assert chai.outside_board_names == ["Chubb Limited"]
    src = chai.sources["outside_boards"].doc_id
    text = {c.doc_id: c.text for c in parsed.to_chunks()}[src]
    assert "Chai" in text and "Chubb Limited" in text


def test_repeated_toc_link_is_not_a_heading() -> None:
    page_head = '<p><b><a href="#toc">Table of Contents</a></b></p>'
    html = (
        "<p><b>Table of Contents</b></p><p>Proposal 1 ..... 5</p>"
        "<p><b>Compensation Discussion and Analysis</b></p><p>First page of CD&amp;A.</p>"
        + page_head
        + "<p>Second page of CD&amp;A continues here.</p>"
    )
    parsed = parse_def14a(html)
    keys = [s.key for s in parsed.sections]
    assert keys.count("TABLE-OF-CONTENTS") == 1  # 문서 앞 진짜 목차만
    cda = next(s for s in parsed.sections if "First page" in s.text)
    assert "Second page of CD&A continues here." in cda.text


def test_page_footer_tables_are_not_chunks() -> None:
    assert is_page_footer([["2025 Proxy Statement", "", "3"]])
    assert is_page_footer([["4", "", "Thermo Fisher Scientific 2026 Proxy Statement"]])
    assert not is_page_footer([["Total", "", "3"]])
    assert not is_page_footer([["2025 Proxy Statement", "3"], ["x", "y"]])
    html = (
        "<p><b>Executive Compensation</b></p><p>Body.</p>"
        "<table><tr><td>2025 Proxy Statement</td><td></td><td>3</td></tr></table>"
        "<table><tr><td>Name</td><td>Salary</td></tr><tr><td>A</td><td>1</td></tr></table>"
    )
    parsed = parse_def14a(html)
    assert len(parsed.tables) == 2  # 추출기용 표는 그대로
    texts = [c.text for c in parsed.to_chunks() if c.kind == "table"]
    assert texts == ["Name | Salary\nA | 1"]


def test_bio_heading_label_collects_every_bullet_line() -> None:
    """이사 이름이 제목인 약력: 'Other Public Company Boards:' 다음 글머리표 표 두 개 → 두 곳 모두."""
    html = (
        "<p><b>Election of Directors</b></p>"
        "<table><tr><th>Nominee</th><th>Independent</th></tr>"
        "<tr><td>Nelson J. Chai</td><td></td></tr></table>"
        "<p><b>Nelson J. Chai</b></p><p>Other Public Company Boards:</p>"
        + _bullet("Chubb Limited")
        + _bullet("Uber Technologies, Inc.")
        + "<p>Mr. Chai served as Chief Financial Officer of Uber Technologies, Inc. from 2018 to "
        "2024 and before that led The Warranty Group.</p>"
    )
    chai = extract_directors(parse_def14a(html)).get("Nelson J. Chai")
    assert chai.outside_board_names == ["Chubb Limited", "Uber Technologies, Inc."]
    assert chai.outside_boards == 2
