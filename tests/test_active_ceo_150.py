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
