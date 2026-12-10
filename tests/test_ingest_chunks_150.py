"""#150 TMO 진단에서 나온 수집 단계 구조 문제 (LLM 없음).

1. 글머리표 한 줄짜리 표(`• Chubb Limited`)가 따로 떨어져 누구의 값인지 모르는 조각이 됐다
   → 섹션 본문에도 `• …` 줄로 함께 싣고, 이사 겸직 근거는 이름이 든 섹션으로 단다.
2. 쪽마다 반복되는 `<a href="#toc">Table of Contents</a>`를 제목으로 읽어 본문이 쪽마다 끊겼다.
3. 쪽 꼬리말 표("2025 Proxy Statement | 3")가 검색 조각으로 남았다.
"""

import pytest

from kic_proxy_agent.ingest.def14a_parser import is_page_footer, parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors
from kic_proxy_agent.ingest.security_map import org_key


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


PUBLIC = frozenset(
    org_key(n)
    for n in (
        "MCKESSON CORP", "WOLVERINE WORLD WIDE INC /DE/", "VULCAN MATERIALS CO", "GILEAD SCIENCES, INC.",
        "Coinbase Global, Inc.", "AECOM", "QuantumScape Corp", "CHEVRON CORP", "ERICSSON LM TELEPHONE CO",
        "QUALCOMM INC/DE", "Hewlett Packard Enterprise Co", "Micron Technology Inc", "EASTMAN CHEMICAL CO",
        "AUTOMATIC DATA PROCESSING INC", "GOLDMAN SACHS GROUP INC", "APPLE INC",
    )
)  # fmt: skip


def _docs(name: str, *bios: str, own: str = "Example Corp", keys: frozenset[str] = PUBLIC):
    html = (
        "<p><b>Election of Directors</b></p><table><tr><th>Nominee</th></tr>"
        f"<tr><td>{name}</td></tr></table>"
        + "".join(f"<p><b>Section {i}</b></p><p>{b}</p>" for i, b in enumerate(bios))
    )
    return extract_directors(parse_def14a(html), keys, own).get(name)


# (이사, 약력 문장, 기대 겸직 이름 — None이면 비워 둠)
BOARD_CASES = [
    ("Kathleen Wilson-Thompson", ("Ms. Wilson-Thompson currently serves as a director of McKesson "
     "Corporation, Wolverine World Wide, Inc., and Health Care Service Corporation, and she previously "
     "served as a director of Ashland Global Holdings Inc. and Vulcan Materials Company."),
     ["McKesson Corporation", "Wolverine World Wide, Inc."]),  # 비상장·과거 제외
    ("Brad W. Buss", ("Mr. Buss currently serves on the boards of directors of AECOM and QuantumScape "
     "Corporation as well as private company boards."), ["AECOM", "QuantumScape Corporation"]),
    ("Kelly A. Kramer", ("Ms. Kramer currently serves on the board of directors of Gilead Sciences, Inc. "
     "and Coinbase Global, Inc. She holds a B.S. degree."), ["Gilead Sciences, Inc.", "Coinbase Global, Inc."]),
    ("Marachel L. Knight", "Ms. Knight serves on the board of directors of LM Ericsson Telephone Company.",
     ["LM Ericsson Telephone Company"]),  # SEC 이름과 낱말 순서가 다름
    ("Rona A. Fairhead", "Ms. Fairhead serves as Chair of the Board of Chevron Corporation.",
     ["Chevron Corporation"]),
    ("Jane Doe", "Ms. Doe serves as Chair of the Board of Directors of Apple Inc.", ["Apple Inc"]),
    ("Ann Livermore", ("Ms. Livermore currently serves on the boards of directors of Qualcomm "
     "Incorporated, a wireless technology company, and Hewlett Packard Enterprise Company, as well as "
     "several boards of directors of private companies."),
     ["Qualcomm Incorporated", "Hewlett Packard Enterprise Company"]),
    ("Linnie M. Haynesworth", ("Ms. Haynesworth serves on the boards of Automatic Data Processing, Inc. "
     "(a global technology company), Micron Technology, Inc. (a memory business), and Eastman Chemical "
     "Company (a specialty materials company)."),
     ["Automatic Data Processing, Inc.", "Micron Technology, Inc.", "Eastman Chemical Company"]),
    ("Jane Doe", ("Ms. Doe currently serves on the board of directors of Gilead Sciences, Inc., and served "
     "on the board of The Goldman Sachs Group, Inc. from 2010 to 2018."), ["Gilead Sciences, Inc."]),
    ("Jane Doe", ("Ms. Doe serves on the board of directors of Gilead Sciences, Inc. Ms. Doe currently "
     "serves on the board of Gilead Sciences."), ["Gilead Sciences, Inc."]),  # 같은 회사 한 번
    ("Frank Slootman", ("Mr. Slootman previously served on the board of directors of Pure Storage, Inc. "
     "He currently serves on the board of several private companies."), None),  # 0으로 단정하지 않음
    ("Jane Doe", "Ms. Doe serves on the board of Example Nonprofit Foundation.", None),
    ("Jane Doe", "Ms. Doe serves on the board of directors of the Goldman Sachs Foundation.", None),
    ("Jane Doe", "Ms. Doe serves on the board of trustees of Apple Inc.", None),
    ("Jane Doe", ("Ms. Doe joined us in 2010. Mary Roe, our Chief Financial Officer, joined in 2015. "
     "She currently serves on the board of directors of Gilead Sciences, Inc."), None),
    ("John Smith", ("Mr. Smith joined us in 2010. She currently serves on the board of directors of "
     "Apple Inc."), None),  # 경칭과 대명사가 맞지 않음
    ("John Smith", "Mr. Smith's spouse serves on the board of directors of Apple Inc.", None),
]  # fmt: skip


@pytest.mark.parametrize(("name", "bio", "want"), BOARD_CASES)
def test_bio_sentence_outside_boards(name: str, bio: str, want: list[str] | None) -> None:
    rec = _docs(name, bio)
    assert rec.outside_board_names == (want or [])
    assert rec.outside_boards == (len(want) if want else None)


def test_bio_sentence_guards() -> None:
    from kic_proxy_agent.ingest.director_extract import _is_public

    own = "Ms. Doe serves on the board of directors of the Gilead Sciences Foundation."
    assert _docs("Jane Doe", own, own="Gilead Sciences, Inc.").outside_boards is None
    chevron = "Mr. Moorman serves as a director of Chevron Corporation."
    assert (
        _docs("Charles W. Moorman", chevron, keys=frozenset()).outside_boards is None
    )  # 목록 없음
    split = _docs(
        "Jane Doe",
        "Ms. Doe serves on the board of directors of Gilead Sciences, Inc.",
        "Ms. Doe also serves on the board of Coinbase Global, Inc. and Apple Inc.",
    )  # 값과 근거가 같은 청크: 가장 많이 담긴 청크 하나
    assert split.outside_boards == 2 and split.sources["outside_boards"].doc_id.endswith("1")
    keys = frozenset(org_key(n) for n in ("Zoom Communications, Inc.", "APPLE INC"))
    assert _is_public(org_key("Zoom Video Communications, Inc."), keys)  # 이름 변경
    assert not _is_public(org_key("Apple Hospitality REIT"), keys)  # 한 낱말 SEC 이름은 정확히
    assert not _is_public(org_key("Communications Workers of America"), keys)
    table = (
        "<p><b>Election of Directors</b></p><table><tr><th>Nominee</th><th>Other Public Boards</th>"
        "</tr><tr><td>Jane Doe</td><td>0</td></tr></table>"
        "<p><b>Bio</b></p><p>Ms. Doe serves on the board of directors of Apple Inc.</p>"
    )
    assert extract_directors(parse_def14a(table), PUBLIC, "X").get("Jane Doe").outside_boards == 0
