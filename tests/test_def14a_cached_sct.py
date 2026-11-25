"""이슈 #13 실원문 SCT 측정용 opt-in 테스트 (기본 실행에서는 건너뜀).

KIC_DEF14A_DIR=<DEF 14A 원문 폴더> 일 때만 돈다. 네트워크 없이 폴더 안 *.htm / *.html만 읽는다.
    KIC_DEF14A_DIR=<폴더> uv run pytest -q tests/test_def14a_cached_sct.py
표 전체 수치는 `uv run python scripts/measure_sct.py <폴더>`로 본다.
"""

import os
from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

CACHE_DIR = os.environ.get("KIC_DEF14A_DIR", "")

pytestmark = pytest.mark.skipif(not CACHE_DIR, reason="KIC_DEF14A_DIR 미지정 (opt-in)")


def _filings() -> list[Path]:
    if not CACHE_DIR:
        return []
    root = Path(CACHE_DIR)
    return sorted(p for p in root.rglob("*") if p.suffix.lower() in {".htm", ".html"})


@pytest.mark.parametrize("path", _filings(), ids=lambda p: p.name)
def test_sct_table_found_and_high_values_reconcile(path: Path) -> None:
    parsed = parse_def14a(path.read_bytes())
    ex = extract_sct(parsed)
    assert ex.table_doc_id is not None, f"{path.name}: SCT 표 없음 {ex.issues[:3]}"
    assert ex.rows, f"{path.name}: SCT 행 없음 {ex.issues[:3]}"
    rec = reconcile_xbrl(parsed, ex)
    if ex.confidence == "high" and rec.ceo_total_comp_sct_usd and rec.ceo_total_comp_xbrl_usd:
        # high로 낸 PEO Total은 같은 문서 XBRL ecd:PeoTotalCompAmt와 맞아야 한다
        assert rec.status == "matched", f"{path.name}: {rec}"
