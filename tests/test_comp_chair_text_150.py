"""#150: 위원회 표가 아이콘이라 비어 있을 때 본문 문장·보고서 서명 글에서 보수위원장 읽기 (원문 축약)."""

import pytest

from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors

NAMES = ["Ira Ehrenpreis", "Joe Gebbia", "Kathleen Wilson-Thompson"]
TSLA = (
    "Currently, the Compensation Committee consists of three members of the Board: "
    "Ira Ehrenpreis (Chair), Robyn Denholm and Kathleen Wilson-Thompson, none of whom is an "
    "executive officer."
)


def _chairs(*paragraphs: str, committee_cells: tuple[str, ...] = ("", "", "")) -> list[str]:
    rows = "".join(
        f"<tr><td>{n}</td><td>{c}</td></tr>" for n, c in zip(NAMES, committee_cells, strict=True)
    )
    html = (
        "<p><b>Election of Directors</b></p>"
        f"<table><tr><th>Nominee</th><th>Compensation Committee</th></tr>{rows}</table>"
        "<p><b>Executive Pay Governance</b></p>" + "".join(f"<p>{p}</p>" for p in paragraphs)
    )
    directors = extract_directors(parse_def14a(html)).directors
    assert [d.name for d in directors] == NAMES
    facts = {d.name: d.to_extracted_facts() for d in directors}
    for f in facts.values():  # 위원장이면 원문 위치가 반드시 있다
        if f.get("is_comp_committee_chair"):
            assert f["is_comp_committee_member"] is True
            src = f["fact_sources"]
            assert (src.get("comp_committee_report") or src.get("committees"))["doc_id"]
    return [n for n, f in facts.items() if f.get("is_comp_committee_chair")]


@pytest.mark.parametrize(
    "sentence",
    [
        TSLA,
        "Our Compensation Committee is composed of Mr. Ehrenpreis (Chairman) and Mr. Gebbia.",
        "The members of our compensation committee are Joe Smith, and Mr. Ehrenpreis (chairperson).",
    ],
)
def test_chair_is_read_from_current_membership_sentence(sentence: str) -> None:
    assert _chairs(sentence) == ["Ira Ehrenpreis"]


@pytest.mark.parametrize("line", ["Ira Ehrenpreis (Chair)", "Ira Ehrenpreis, Chair"])
def test_chair_is_read_from_report_signature_lines(line: str) -> None:
    head = "Respectfully submitted by the members of the Compensation Committee of the Board"
    assert _chairs(head, line, "Kathleen Wilson-Thompson") == ["Ira Ehrenpreis"]
    assert _chairs(head, "Kathleen Wilson-Thompson", line) == ["Ira Ehrenpreis"]


@pytest.mark.parametrize(
    "paragraphs",
    [
        # 지난 구성
        ("In 2024 the Compensation Committee was composed of Ira Ehrenpreis (Chair).",),
        ("Members of the Compensation Committee during 2025 are Ira Ehrenpreis (Chair).",),
        # 다른 위원회의 위원장
        (
            "The Compensation Committee consists of Joe Gebbia, and the Audit Committee consists "
            + "of Ira Ehrenpreis (Chair).",
        ),
        ("Submitted by the Audit Committee", "Ira Ehrenpreis (Chair)", "Joe Gebbia"),
        # 이사회 의장 서한의 서명
        ("We thank the Compensation Committee for its work this year.", "Joe Gebbia, Chairman"),
        # 지난 구성의 서명 줄
        ("Members of the Compensation Committee during 2024:", "Joe Gebbia (Chair)"),
        ("Former members of the Compensation Committee", "Joe Gebbia (Chair)"),
        # 사이에 다른 위원회 줄이 있다
        ("Compensation Committee", "Audit Committee: Joe Gebbia", "Ira Ehrenpreis (Chair)"),
        # 성이 같은 다른 사람
        (
            "The Compensation Committee consists of Joe Gebbia (Chair).",
            "Submitted by the Compensation Committee",
            "Mark Gebbia (Chair)",
        ),
        # 서로 다른 위원장 둘이면 고르지 않는다
        (TSLA, "The Compensation Committee is composed of Joe Gebbia (Chair)."),
    ],
)
def test_no_chair_when_text_is_past_other_committee_or_conflicting(paragraphs) -> None:
    assert _chairs(*paragraphs) == []


def test_chair_from_committee_table_is_not_overridden_by_text() -> None:
    assert _chairs(TSLA, committee_cells=("Member", "Chair", "Member")) == ["Joe Gebbia"]
