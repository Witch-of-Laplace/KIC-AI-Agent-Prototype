"""이슈 #14: 이사 겸직·출석 추출 (합성 fixture, 네트워크 없음)."""

from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def ex():
    return extract_directors(parse_def14a((FIXTURES / "def14a_directors.htm").read_bytes()))


def test_roster_from_nominee_table(ex) -> None:
    assert [d.name for d in ex.directors] == [
        "Jane Q. Doe",
        "John Smith, Jr.",
        "Mary Major",
        "Ken Lee",
    ]


def test_table_values_with_source(ex) -> None:
    doe = ex.get("Jane Doe")
    assert doe.is_independent is True
    assert (doe.outside_boards, doe.outside_board_names) == (2, ["Alpha Corp", "Beta, Inc."])
    assert doe.committees == ["Compensation", "Audit"] and doe.committee_chairs == ["Compensation"]
    assert doe.sources["outside_boards"].doc_id == "SEC-PROP-1-TABLE-1"
    smith = ex.get("Mr. Smith")
    assert (smith.outside_boards, smith.outside_board_names) == (5, [])
    major = ex.get("Mary Major")
    assert major.is_independent is False and major.outside_boards == 0 and major.committees == []


def test_bio_fills_missing_and_matrix_adds_chair(ex) -> None:
    lee = ex.get("Ken Lee")
    assert lee.outside_board_names == ["Gamma Holdings plc", "Delta Co., Ltd."]
    assert lee.sources["outside_boards"].doc_id == "SEC-KEN-LEE"
    assert lee.committees == ["Nominating and Governance", "Risk"]
    assert lee.committee_chairs == ["Risk"]


def test_attendance_blanket_exception_and_footnote(ex) -> None:
    doe = ex.get("Jane Doe")
    assert doe.attendance_pct is None and doe.attendance_below_75 is False
    assert doe.sources["attendance_below_75"].doc_id == "SEC-BOARD-MEETINGS"
    smith = ex.get("John Smith")
    assert smith.attendance_pct == 62.5 and smith.attendance_below_75 is True
    assert smith.sources["attendance_pct"].doc_id == "FN-SEC-BOARD-MEETINGS-STAR"


def test_unmatched_names_warn(ex) -> None:
    assert any("Robert Roe" in w for w in ex.warnings)
    assert any("Park" in w for w in ex.warnings)
    assert ex.get("Park") is None


def test_below_75_phrase_without_number() -> None:
    html = (
        "<p><b>Election of Directors</b></p><table><tr><th>Nominee</th><th>Independent</th></tr>"
        "<tr><td>Ann Bee</td><td>X</td></tr><tr><td>Carl Dee</td><td></td></tr></table>"
        "<p><b>Board Meetings</b></p><p>Ms. Bee attended fewer than 75% of meetings.</p>"
    )
    ex = extract_directors(parse_def14a(html))
    bee, dee = ex.get("Ann Bee"), ex.get("Carl Dee")
    assert bee.attendance_below_75 is True and bee.attendance_pct is None
    assert dee.attendance_below_75 is None
    assert bee.is_independent is True and dee.is_independent is False


def test_extracted_facts_feed_tier_rules(ex) -> None:
    facts = ex.get("John Smith").to_extracted_facts()
    assert facts["director_name"] == "John Smith, Jr."
    assert facts["attendance_pct"] == 62.5 and facts["outside_boards"] == 5
    assert facts["is_comp_committee_member"] is False
    assert facts["fact_sources"]["attendance_pct"]["doc_id"] == "FN-SEC-BOARD-MEETINGS-STAR"
    doe = ex.get("Jane Doe").to_extracted_facts()
    assert doe["is_comp_committee_chair"] is True and "attendance_pct" not in doe


def test_tier_engine_uses_below_75_flag_without_number() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    agenda = next(a for a in meeting.agendas if a.agenda_id == "AG-01")
    facts = {**agenda.extracted_facts, "attendance_below_75": True}
    facts.pop("attendance_pct")
    agenda = agenda.model_copy(update={"extracted_facts": facts})
    pre = RuleEngine().evaluate_pre_tier(meeting, agenda, run_quality_gate(meeting))
    assert "L1-DIR-03" in pre.triggered_rule_ids


def test_executive_table_is_not_director_roster() -> None:
    """SCT 'Name and Principal Position' 표만 있으면 로스터가 없고, 출석 문장 이름은 경고만."""
    ex = extract_directors(parse_def14a((FIXTURES / "def14a_bold.htm").read_bytes()))
    assert ex.directors == []
    assert any("Doe" in w for w in ex.warnings)
