"""#185 실제 주총 수집 모듈: CLI와 앱이 같이 쓴다 (티커·CIK → 캐시/EDGAR → bundle)."""

from __future__ import annotations

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.real_meeting import (
    MeetingRunError,
    fetch_real_meeting,
    make_client,
    resolve_cik,
)
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.test_edgar_filings import CIK
from tests.test_real_meeting_e2e import _fake


@pytest.fixture
def seeded_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("SEC_USER_AGENT", "Dokseo Team dokseo@school.ac.kr")
    cache = tmp_path / "edgar"
    client = make_client(cache, offline=False, transport=_fake())
    EdgarSecProvider(client).fetch_meeting(resolve_cik(client, cik=None, ticker="tes"))
    return cache


def test_fetch_rejects_empty_query(tmp_path: Path) -> None:
    with pytest.raises(MeetingRunError, match="티커나 CIK"):
        fetch_real_meeting("  ", cache_dir=tmp_path, offline=True)


@pytest.mark.parametrize("query", ["tes", "TES", CIK])
def test_fetch_from_cache_by_ticker_or_cik(seeded_cache: Path, query: str) -> None:
    fetched = fetch_real_meeting(query, cache_dir=seeded_cache, offline=True)
    assert fetched.bundle.agendas and fetched.bundle.meeting_date
    assert fetched.bundle.cik.lstrip("0") == str(int(CIK))
