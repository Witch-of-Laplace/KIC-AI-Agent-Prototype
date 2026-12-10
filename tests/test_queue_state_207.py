"""#207 대기열 상태: 대기 → 분석 중 → 분석 완료 / 실패, 오래 멈춘 건만 되돌리기, 한 번에 한 곳만 (잠금)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.proxy_queue import (
    DONE,
    FAILED,
    PENDING,
    RUNNING,
    ProxyQueue,
    QueueItem,
    QueueLock,
)
from tests.test_real_meeting_ui_185 import seeded_cache  # noqa: F401  (fixture)


def _item(acc: str, cik: str = "1234567", weight: float = 10.0, date: str = "2026-03-01"):
    return QueueItem(
        accession_number=acc,
        cik=cik,
        issuer_name="TEST CORP",
        ticker="TES",
        form_type="DEF 14A",
        filing_date=date,
        source_url="https://www.sec.gov/x",
        weight_bps=weight,
        report_period="2025-12-31",
        queued_at="2026-03-02T00:00:00+00:00",
    )


def test_pending_orders_by_weight_then_date_and_skips_other_states(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("a", weight=5), _item("b", weight=20), _item("c", weight=20, date="2026-01-01")])
    q.update("b", status=DONE)
    assert [i.accession_number for i in q.pending()] == ["c", "a"]
    assert [i.accession_number for i in q.pending(1)] == ["c"]


def test_update_records_status_and_rejects_unknown(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("a")])
    item = q.update("a", status=FAILED, error="사유")
    assert item.status == FAILED and item.error == "사유" and item.updated_at
    with pytest.raises(KeyError):
        q.update("없음", status=DONE)
    with pytest.raises(ValueError):
        q.update("a", weight_bps=99.0)  # 비중 같은 원문 값은 바꾸지 않는다


def test_reset_stale_returns_running_and_optionally_failed(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("a"), _item("b"), _item("c")])
    old = datetime(2026, 1, 1, tzinfo=UTC)
    q.update("a", status=RUNNING, now=old)  # 오래전에 죽은 실행
    q.update("c", status=RUNNING)  # 지금 다른 곳에서 분석 중 → 건드리지 않는다
    q.update("b", status=FAILED, error="x")
    assert q.reset_stale() == 1 and q.items()[0].status == PENDING
    assert q.items()[2].status == RUNNING
    assert q.reset_stale(retry_failed=True) == 1
    assert [i.status for i in q.items()] == [PENDING, PENDING, RUNNING]
    assert q.pending(0) == []  # 0은 '전부'가 아니다


def test_old_queue_file_without_new_fields_still_loads(tmp_path: Path) -> None:
    """#186 형식(상태 칸만 있음) 파일을 그대로 읽는다."""
    raw = {
        k: v
        for k, v in _item("a").__dict__.items()
        if k not in ("thread_id", "error", "updated_at")
    }
    path = tmp_path / "q.json"
    path.write_text(json.dumps([raw]), encoding="utf-8")
    assert ProxyQueue(path).pending()[0].thread_id is None


def test_lock_is_exclusive_and_stale_lock_is_taken(tmp_path: Path) -> None:
    a, b = QueueLock(tmp_path / "q.lock"), QueueLock(tmp_path / "q.lock")
    assert a.acquire() and not b.acquire() and b.held()
    a.release()
    assert b.acquire()
    import os

    os.utime(b.path, (0, 0))  # 프로세스가 죽어 오래 남은 잠금
    assert not a.held() and a.acquire()


def test_fetch_by_accession_uses_only_that_filing(seeded_cache: Path) -> None:  # noqa: F811
    """대기열 접수번호의 공시만 쓴다. 없으면 다른 공시로 대신하지 않고 실패한다."""
    from kic_proxy_agent.ingest.real_meeting import fetch_real_meeting

    latest = fetch_real_meeting("tes", cache_dir=seeded_cache, offline=True).bundle
    acc = latest.meeting_id.split("-", 2)[2]
    same = fetch_real_meeting("tes", cache_dir=seeded_cache, offline=True, accession=acc)
    assert same.bundle.meeting_id == latest.meeting_id
    with pytest.raises(LookupError, match="0000000000-26-999999"):
        fetch_real_meeting(
            "tes", cache_dir=seeded_cache, offline=True, accession="0000000000-26-999999"
        )
