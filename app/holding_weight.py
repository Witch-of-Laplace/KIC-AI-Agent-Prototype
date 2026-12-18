"""저장본의 13F 비중이 0(미연결)일 때 화면에서만 KIC 13F 사본으로 채운다 (#35).

예전 저장 분석 중 일부는 13F를 연결하지 않고 돌려 `kic_holding_weight_bps=0.0`이다. 저장본·Tier는 고치지 않고,
보여 줄 때만 `kic_exposure`(주총일에 공시가 보장된 가장 최근 분기, 없으면 가장 최근 분기)로 비중을 찾는다.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from kic_proxy_agent.engine.pretier_inputs import kic_exposure
from kic_proxy_agent.ingest.kic_context import load_kic_context
from kic_proxy_agent.schemas import HoldingRecord


@lru_cache(maxsize=2)
def _holdings(kic_dir: Path) -> tuple[HoldingRecord, ...]:
    return tuple(load_kic_context(kic_dir).holdings or ())


def display_weight(
    bps: float | None,
    *,
    cik: str | None = None,
    ticker: str | None = None,
    meeting_date: str | None = None,
    kic_dir: Path | None = None,
) -> tuple[float, str | None]:
    """(비중 bps, 채운 13F 기준일). 저장값이 있으면 그대로 (기준일 None), 못 찾으면 (0.0, None)."""
    if bps and bps > 0:
        return float(bps), None
    if kic_dir is None:
        from auto_analyze import kic_data_dir

        kic_dir = kic_data_dir()
    holdings = list(_holdings(Path(kic_dir)))
    if not cik and ticker:  # 실행 기록에는 CIK가 없어 13F의 티커로 찾는다
        ciks = {h.cik for h in holdings if h.ticker and h.ticker.upper() == ticker.upper()}
        cik = ciks.pop() if len(ciks) == 1 else None
    if not cik:
        return 0.0, None
    try:
        exp = kic_exposure(holdings, cik=cik, as_of=meeting_date) if meeting_date else None
    except ValueError:  # 주총일이 YYYY-MM-DD가 아님
        exp = None
    exp = exp or kic_exposure(holdings, cik=cik)
    return (exp.weight_bps, exp.report_period) if exp else (0.0, None)
