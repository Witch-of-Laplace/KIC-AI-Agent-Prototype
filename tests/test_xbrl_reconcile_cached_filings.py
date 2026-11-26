"""실제 DEF 14A 캐시 폴더로 XBRL 보수 대조를 확인하는 opt-in 테스트 (기본 실행에서는 건너뜀).

    KIC_DEF14A_DIR=<캐시 폴더> uv run pytest -q tests/test_xbrl_reconcile_cached_filings.py
회사별 수치 표는 scripts/measure_xbrl_reconcile.py로 본다. 네트워크는 쓰지 않는다.
"""

import os
from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import XBRL_TOLERANCE_USD, reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

CACHE_DIR = os.environ.get("KIC_DEF14A_DIR", "")
# 수정(#15 실원문) 후 matched로 확인한 회사 — 파일이 있으면 matched여야 한다
EXPECTED_MATCHED = {"LLY", "MU", "AMZN", "SNOW"}  # AMZN·SNOW: PEO별 대조 (#85)

pytestmark = pytest.mark.skipif(not CACHE_DIR, reason="KIC_DEF14A_DIR 미지정 (opt-in)")


def _filings() -> list[Path]:
    if not CACHE_DIR:
        return []
    return sorted(p for p in Path(CACHE_DIR).rglob("*") if p.suffix.lower() in {".htm", ".html"})


@pytest.mark.parametrize("path", _filings(), ids=lambda p: p.name)
def test_reconcile_status_is_consistent(path: Path) -> None:
    parsed = parse_def14a(path.read_bytes())
    rec = reconcile_xbrl(parsed, extract_sct(parsed))
    sct, xbrl = rec.ceo_total_comp_sct_usd, rec.ceo_total_comp_xbrl_usd
    if rec.status == "matched" and len(rec.peo_reconciliations) > 1:
        # 같은 해 PEO가 여럿(#85): 대표 값 하나는 없고, PEO마다 값이 있고 맞아야 한다
        assert sct is None and xbrl is None
        for p in rec.peo_reconciliations:
            assert p.status == "matched" and p.sct_usd is not None and p.xbrl_usd is not None
            assert abs(p.sct_usd - p.xbrl_usd) <= XBRL_TOLERANCE_USD
    elif rec.status == "matched":
        assert sct is not None and xbrl is not None
        assert abs(sct - xbrl) <= XBRL_TOLERANCE_USD
    else:
        assert rec.missing_reason or rec.status == "mismatch"
    ticker = path.stem.split("_")[-1].upper()
    if ticker in EXPECTED_MATCHED:
        assert rec.status == "matched", (path.name, sct, xbrl)
