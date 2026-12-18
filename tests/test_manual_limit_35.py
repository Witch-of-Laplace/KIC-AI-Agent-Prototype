"""티커 직접 분석·대기열 버튼의 하루 실제 AI 분석 한도 (비용 안전장치)."""

import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

from auto_analyze import MANUAL_LIMIT_ENV, manual_left, manual_limit

NOW = datetime(2026, 12, 18, 14, 0, tzinfo=UTC)  # 한국 시간 12-18 23:00


def _run(when: datetime, llm: str = "real"):
    return SimpleNamespace(llm=llm, started_at=when)


def test_counts_only_real_runs_started_today_in_kst():
    runs = [
        _run(datetime(2026, 12, 18, 1, 0, tzinfo=UTC)),  # 오늘 10:00 KST
        _run(datetime(2026, 12, 18, 2, 0, tzinfo=UTC), llm="mock"),  # 연습용은 세지 않음
        _run(datetime(2026, 12, 17, 14, 30, tzinfo=UTC)),  # 12-17 23:30 KST: 어제
        _run(datetime(2026, 12, 17, 15, 30, tzinfo=UTC)),  # 12-18 00:30 KST: 오늘
    ]
    assert manual_left(runs, 5, now=NOW) == 3


def test_never_below_zero():
    runs = [_run(NOW) for _ in range(7)]
    assert manual_left(runs, 5, now=NOW) == 0


def test_limit_from_env(monkeypatch):
    monkeypatch.delenv(MANUAL_LIMIT_ENV, raising=False)
    assert manual_limit() == 5
    monkeypatch.setenv(MANUAL_LIMIT_ENV, "2")
    assert manual_limit() == 2
    monkeypatch.setenv(MANUAL_LIMIT_ENV, "많이")  # 틀린 값은 비용이 드는 쪽으로 틀리지 않게 0
    assert manual_limit() == 0
