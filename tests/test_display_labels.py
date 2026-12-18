"""화면 표시 도우미 (#35): 감사 로그 한국어 이름, 근거 위치 이름·쪽 번호, 한국 시간."""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from display_labels import (
    AUDIT_EVENT,
    AUDIT_STAGE,
    audit_event,
    audit_stage,
    kst,
    kst_date,
    location_label,
    section_label,
)
from korean import korean

ROOT = Path(__file__).resolve().parents[1]


def _emitted(pattern: str) -> set[str]:
    found: set[str] = set()
    for path in [*(ROOT / "src").rglob("*.py"), *(ROOT / "app").glob("*.py")]:
        found |= set(re.findall(pattern, path.read_text(encoding="utf-8")))
    return found


def test_every_audit_event_and_stage_written_in_code_has_korean_label() -> None:
    events = _emitted(r'\bevent="([a-z_]+)"') | {"approve", "override", "request_reinvestigation"}
    stages = _emitted(r'\bblock="(Block [^"]+)"')
    assert events and stages
    assert events <= set(AUDIT_EVENT), events - set(AUDIT_EVENT)
    assert stages <= set(AUDIT_STAGE), stages - set(AUDIT_STAGE)
    assert audit_stage("Block 11 (Synthesis)") == "블록 11 종합"
    assert audit_event("tier_finalized") == "최종 Tier 확정"
    assert audit_event("adopt") == "저장된 분석 불러옴"
    assert audit_event("something_new") == "something_new"  # 모르는 이름은 그대로


def test_synthetic_sections_are_korean_and_page_zero_is_hidden() -> None:
    pvp = {
        "doc_id": "XBRL-TSR-FY2024",
        "section": "Pay Versus Performance (Inline XBRL ecd tags in this DEF 14A)",
        "page": 0,
    }
    assert location_label(pvp) == "XBRL-TSR-FY2024 · 보수·성과 비교표(XBRL)"
    assert (
        section_label("8-K Item 5.07 prior Say-on-Pay result (2024-01-23)")
        == "8-K 5.07 작년 Say-on-Pay 결과 (2024-01-23)"
    )
    assert (
        section_label("DEFA14A d1.htm (https://www.sec.gov/Archives/x/d1.htm)")
        == "추가 공시 DEFA14A d1.htm"
    )
    real = {"doc_id": "DEF14A-1-s3", "section": "Compensation Discussion and Analysis", "page": 42}
    assert location_label(real) == "DEF14A-1-s3 · Compensation Discussion and Analysis p.42"
    assert location_label({**real, "page": None}).endswith("Analysis")


def test_times_are_shown_in_korea_time() -> None:
    assert kst("2026-12-18T00:57:00+00:00") == "2026-12-18 09:57"
    assert kst("2026-12-18T15:30:00") == "2026-12-19 00:30"  # 시간대 없는 값은 UTC
    assert kst(datetime(2026, 12, 18, 23, 0, tzinfo=UTC)) == "2026-12-19 08:00"
    assert kst("") == "" and kst("not a time") == ""
    assert str(kst_date(datetime(2026, 12, 18, 16, 0, tzinfo=UTC))) == "2026-12-19"


def test_none_tag_is_removed_from_korean_text() -> None:
    assert korean("이사회는 권고 없음(None) 입장입니다.") == "이사회는 권고 없음 입장입니다."
    assert korean("value (None) stays") == "value (None) stays"
