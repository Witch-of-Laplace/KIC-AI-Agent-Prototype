"""#150: 이사가 이 회사 현직 CEO인지 보수 요약표(SCT)의 최근 연도 CEO 행으로 읽는다 (L3-DIR-02 겸직 2곳)."""

from __future__ import annotations

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.comp_extract import CompExtraction, SctRow
from kic_proxy_agent.ingest.director_extract import (
    DirectorExtraction,
    DirectorRecord,
    mark_active_ceo,
)


def _comp(*rows: tuple[str, int]) -> CompExtraction:
    return CompExtraction(
        table_doc_id="SEC-SCT-TABLE-1",
        rows=[SctRow(name=n, year=y) for n, y in rows],
        confidence="high",
    )


def _roster(*names: str) -> DirectorExtraction:
    return DirectorExtraction(directors=[DirectorRecord(name=n) for n in names])


def test_current_ceo_row_marks_the_director() -> None:
    dirs = _roster("Satya Nadella", "Amy Hood", "John W. Thompson")
    comp = _comp(
        ("Satya Nadella Chairman and Chief Executive Officer", 2025),
        ("Satya Nadella Chairman and Chief Executive Officer", 2024),
        ("Amy E. Hood Executive Vice President and Chief Financial Officer", 2025),
    )
    mark_active_ceo(dirs, comp)
    ceo = dirs.get("Satya Nadella")
    assert ceo is not None and ceo.is_active_ceo is True
    assert ceo.to_extracted_facts()["is_active_ceo"] is True
    assert ceo.sources["is_active_ceo"].doc_id == "SEC-SCT-TABLE-1"
    assert dirs.get("Amy Hood").is_active_ceo is None
    assert "is_active_ceo" not in dirs.get("Amy Hood").to_extracted_facts()


def test_former_or_old_year_ceo_is_not_active() -> None:
    dirs = _roster("Carl M. Eschenbach", "Aneel Bhusri", "Old Boss")
    comp = _comp(
        ("Carl M. Eschenbach Former Chief Executive Officer and Director", 2026),
        ("Aneel Bhusri Co-Founder, Chief Executive Officer, and Chair of the Board", 2026),
        ("Old Boss Chief Executive Officer", 2024),
    )
    mark_active_ceo(dirs, comp)
    assert dirs.get("Carl M. Eschenbach").is_active_ceo is None
    assert dirs.get("Aneel Bhusri").is_active_ceo is True
    assert dirs.get("Old Boss").is_active_ceo is None


def test_active_ceo_with_three_outside_boards_hits_the_ceo_limit() -> None:
    rec = DirectorRecord(name="Satya Nadella", outside_boards=3, is_active_ceo=True)
    facts = rec.to_extracted_facts()
    engine = RuleEngine()
    assert facts["outside_boards"] > engine.thresholds.max_boards_active_ceo
    assert facts["outside_boards"] <= engine.thresholds.max_boards_non_ceo


def test_no_table_id_means_no_mark() -> None:
    """리뷰: 원문 위치(표 ID)가 없으면 판정을 달지 않는다 (인용 없는 사실 금지)."""
    dirs = _roster("Satya Nadella")
    comp = _comp(("Satya Nadella Chief Executive Officer", 2025)).model_copy(
        update={"table_doc_id": None}
    )
    mark_active_ceo(dirs, comp)
    assert dirs.get("Satya Nadella").is_active_ceo is None


def test_subsidiary_or_deputy_ceo_is_not_company_ceo() -> None:
    """리뷰: 자회사·사업부 CEO, Deputy CEO는 이 회사 현직 CEO가 아니다."""
    dirs = _roster("Ann Bank", "Dan Deputy", "Sam Segment")
    comp = _comp(
        ("Ann Bank Chief Executive Officer of Example Bank, N.A.", 2025),
        ("Dan Deputy Deputy CEO", 2025),
        ("Sam Segment CEO, Consumer Division", 2025),
    )
    mark_active_ceo(dirs, comp)
    assert all(d.is_active_ceo is None for d in dirs.directors)
