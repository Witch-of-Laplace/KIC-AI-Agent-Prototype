"""이슈 #144: 보수위원회 보고서 서명 표에서 보수위원·위원장 읽기 (TMO 원문 축약)."""

from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors

NAMES = ["Dion J. Weisler", "Karen S. Lynch", "R. Alexandra Keith", "Lars Olsen"]


def _facts(body: str) -> dict[str, dict]:
    rows = "".join(f"<tr><td>{n}</td><td></td></tr>" for n in NAMES)
    head = "<p><b>Election of Directors</b></p><table><tr><th>Nominee</th><th>Independent</th></tr>"
    ex = extract_directors(parse_def14a(f"{head}{rows}</table>{body}"))
    return {d.name: d.to_extracted_facts() for d in ex.directors}


SIGNATURE = (
    "<p><b>Compensation Committee Report</b></p>"
    "<p>We have reviewed and discussed the Compensation Discussion and Analysis with management.</p>"
    "<p>The Compensation Committee</p>"
    "<table><tr><td>Dion J. Weisler (Chair) R. Alexandra Keith Karen S. Lynch</td></tr></table>"
)


def test_signature_marks_members_and_chair_with_source() -> None:
    f = _facts(SIGNATURE)
    w = f["Dion J. Weisler"]
    assert w["is_comp_committee_member"] is True and w["is_comp_committee_chair"] is True
    assert w["fact_sources"]["comp_committee_report"]["doc_id"]
    assert f["Karen S. Lynch"]["is_comp_committee_member"] is True
    assert f["Karen S. Lynch"]["is_comp_committee_chair"] is False
    # 서명에 없는 이사는 모름으로 둔다 (값을 만들지 않음)
    assert "is_comp_committee_member" not in f["Lars Olsen"]


def test_other_committee_description_is_not_a_signature() -> None:
    """BWX·SS&C: 보수위원회 언급 뒤의 감사위원회 소개 칸은 서명이 아니다."""
    body = (
        "<p>Our Compensation Committee oversees pay.</p>"
        "<table><tr><td>Audit Committee Lars Olsen (Chair) Members: Karen S. Lynch</td></tr></table>"
    )
    f = _facts(body)
    assert "is_comp_committee_chair" not in f["Lars Olsen"]
    assert "is_comp_committee_member" not in f["Karen S. Lynch"]


def test_two_column_signature_table_captures_members_in_other_columns() -> None:
    """TMO형: 2열 보수위원회 서명 표에서 (Chair) 없는 오른쪽 열 서명자도 보수위원으로 읽는다."""
    body = (
        "<p><b>Compensation Committee Report</b></p>"
        "<p>We have reviewed and discussed the CD&amp;A with management.</p>"
        "<p>The Compensation Committee</p>"
        "<table><tr>"
        "<td>Dion J. Weisler (Chair) R. Alexandra Keith</td>"
        "<td></td>"
        "<td>Karen S. Lynch Lars Olsen</td>"
        "</tr></table>"
    )
    f = _facts(body)
    assert f["Dion J. Weisler"]["is_comp_committee_chair"] is True
    for member in ("Dion J. Weisler", "R. Alexandra Keith", "Karen S. Lynch", "Lars Olsen"):
        assert f[member]["is_comp_committee_member"] is True
        assert f[member]["fact_sources"]["comp_committee_report"]["doc_id"]
    for non_chair in ("R. Alexandra Keith", "Karen S. Lynch", "Lars Olsen"):
        assert f[non_chair]["is_comp_committee_chair"] is False
