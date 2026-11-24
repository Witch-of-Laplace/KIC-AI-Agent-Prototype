"""이슈 #12 완료 기준 '15곳 섹션 분할' 확인용 opt-in 테스트 (기본 실행에서는 건너뜀).

#8 대상 목록의 DEF 14A 원문을 미리 캐시해 둔 폴더를 KIC_DEF14A_DIR로 지정하면 돈다.
네트워크는 쓰지 않는다 — 폴더 안 *.htm / *.html 파일만 읽는다.
    KIC_DEF14A_DIR=<캐시 폴더> uv run pytest -q tests/test_def14a_cached_filings.py
"""

import os
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.def14a_parser import parse_def14a

CACHE_DIR = os.environ.get("KIC_DEF14A_DIR", "")
REQUIRED_KEYS = ("SCT", "CDA", "PROP-1")

pytestmark = pytest.mark.skipif(not CACHE_DIR, reason="KIC_DEF14A_DIR 미지정 (opt-in)")


def _filings() -> list[Path]:
    if not CACHE_DIR:
        return []
    root = Path(CACHE_DIR)
    return sorted(p for p in root.rglob("*") if p.suffix.lower() in {".htm", ".html"})


def test_cache_has_filings() -> None:
    assert _filings(), f"{CACHE_DIR}에 DEF 14A 원문(*.htm)이 없다"


@pytest.mark.parametrize("path", _filings(), ids=lambda p: p.name)
def test_required_sections_split(path: Path) -> None:
    parsed = parse_def14a(path.read_bytes())
    keys = {s.key for s in parsed.sections}
    missing = [k for k in REQUIRED_KEYS if k not in keys]
    assert not missing, f"{path.name}: 섹션 없음 {missing} (찾은 KEY: {sorted(keys)})"
