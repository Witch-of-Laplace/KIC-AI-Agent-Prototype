"""이슈 #14: 이사 겸직·출석·현직 CEO 추출 (합성 fixture, 네트워크 없음)."""

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors, match_name

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def result():
    parsed = parse_def14a((FIXTURES / "def14a_directors.htm").read_bytes())
    return extract_directors(parsed)


def test_names_from_table_and_bio_heading(result):
    names = [d.name for d in result.directors]
    assert names == [
        "Alice B. Carter",
        "David E. Foster, Jr.",
        "Grace H. Irwin",
        "Kevin L. Moore",
        "Laura Moore",
        "Nathan O. Price",
    ]


def test_table_columns_with_source(result):
    carter = result.find("Alice B. Carter")
    assert carter.attendance_pct == 100.0
    assert carter.outside_boards == 3
    assert carter.is_active_ceo is True
    assert carter.is_independent is False
    assert "SEC-PROP-1-TABLE-1" in carter.source_doc_ids
    foster = result.find("Foster")
    assert foster.outside_boards == 5
    assert foster.is_active_ceo is False  # Retired CEO는 현직 아님
    assert result.find("Kevin L. Moore").outside_boards == 0  # 원문 "None"


def test_bio_section_ceo_and_boards(result):
    price = result.find("Price")
    assert price.is_active_ceo is True
    assert price.outside_boards == 3
    assert "SEC-NATHAN-O-PRICE" in price.source_doc_ids


def test_blanket_75_sentence_sets_lower_bound_only(result):
    foster = result.find("Foster")
    assert foster.attendance_pct is None  # 원문에 정확한 값이 없으면 만들지 않는다
    assert foster.attendance_min_pct == 75.0
    assert "SEC-BOARD-MEETINGS" in foster.source_doc_ids
    assert result.find("Price").attendance_min_pct == 75.0
    assert result.find("Alice B. Carter").attendance_min_pct is None  # 표의 정확한 값 우선


def test_except_for_director_marked_below_75(result):
    moore = result.find("Kevin L. Moore")
    assert moore.attendance_below_75 is True
    assert moore.attendance_pct is None
    assert moore.attendance_min_pct is None


def test_explicit_percent_sentence_and_footnote_exception(result):
    irwin = result.find("Irwin")
    assert irwin.attendance_pct == 70.0
    assert irwin.attendance_note_doc_ids == ["FN-SEC-BOARD-MEETINGS-2"]


def test_table_cell_footnote_exception(result):
    laura = result.find("Laura Moore")
    assert laura.attendance_pct == 60.0
    assert laura.attendance_note_doc_ids == ["FN-SEC-PROP-1-TABLE-1-1"]


def test_unmatched_name_warns_and_drops_value(result):
    assert result.find("Quinn") is None
    assert any("Quinn" in w for w in result.warnings)
    assert all(d.attendance_pct != 50.0 for d in result.directors)


def test_match_name_full_last_and_failures():
    names = ["Kevin L. Moore", "Laura Moore", "David E. Foster, Jr."]
    assert match_name("Mr. Kevin Moore", names) == (0, None)
    assert match_name("Dr. Foster", names) == (2, None)
    idx, warn = match_name("Mr. Moore", names)
    assert idx is None and "Moore" in warn  # 같은 성 2명 → 매칭하지 않는다
    idx, warn = match_name("Ms. Nobody", names)
    assert idx is None and warn


def test_extracted_facts_keys_match_tier_engine(result):
    facts = result.find("Foster").to_extracted_facts()
    assert facts["director_name"] == "David E. Foster, Jr."
    assert facts["outside_boards"] == 5
    assert facts["is_active_ceo"] is False
    assert "attendance_pct" not in facts  # None은 키를 넣지 않아 Tier 판정이 값을 지어내지 않음
    assert result.find("Irwin").to_extracted_facts()["attendance_pct"] == 70.0


def test_no_director_section_returns_empty_with_warning():
    parsed = parse_def14a("<html><body><p><b>Audit Fees</b></p><p>x</p></body></html>")
    out = extract_directors(parsed)
    assert out.directors == [] and out.warnings
