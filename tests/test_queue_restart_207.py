"""#207 서버를 다시 켜 대기열 파일이 지워져도, 실행 기록에 남은 분석은 다시 하지 않는다."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kic_proxy_agent.db.runs import LocalJsonRunStore, RunRecord
from kic_proxy_agent.ingest.proxy_queue import (
    DONE,
    FAILED,
    PENDING,
    ProxyQueue,
    QueueLock,
    ScanResult,
)
from tests.test_queue_autorun_207 import _item

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import auto_analyze
from real_jobs import Job, JobBoard

ACC = "0001234567-26-000010"
NOW = datetime(2026, 12, 18, 3, 0, tzinfo=UTC)


def _run(acc: str, seq: int = 1, *, at: datetime = NOW, **kw) -> RunRecord:
    meta = {"agenda_total": 3, "meeting_id": f"MTG-1234567-{acc}", **kw}
    return RunRecord(
        thread_id=f"meeting:TES:{seq}", meeting_ref="TES", run_seq=seq, started_at=at, **meta
    )


def test_completed_run_marks_pending_item_done(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(ACC), _item("0001234567-26-000099")])
    changed = q.mark_analyzed([_run(ACC, 1, at=NOW - timedelta(days=1)), _run(ACC, 2)])
    assert [i.accession_number for i in changed] == [ACC]
    item, other = q.items()
    assert (item.status, item.thread_id) == (DONE, "meeting:TES:2")  # 최근 실행
    assert item.updated_at == NOW.isoformat(timespec="seconds")
    assert other.status == PENDING and q.pending() == [other]


def test_failed_or_unfinished_runs_do_not_count(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(ACC)])
    runs = [_run(ACC, 1, error="RuntimeError: x"), _run(ACC, 2, agenda_total=0), _run("x", 3)]
    assert q.mark_analyzed(runs) == [] and q.items()[0].status == PENDING


def test_only_pending_items_change(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(ACC)])
    q.update(ACC, status=FAILED, error="e")
    assert q.mark_analyzed([_run(ACC)]) == [] and q.items()[0].status == FAILED


def test_restored_runs_keep_todays_limit(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(ACC), _item("0001234567-26-000011")])
    q.mark_analyzed([_run(ACC, 1), _run("0001234567-26-000011", 2, at=NOW - timedelta(days=2))])
    assert auto_analyze.analyses_left(q.items(), 5, now=NOW) == 4  # 오늘 한 1건만 센다


def test_scan_after_restart_skips_analyzed_filing(tmp_path: Path) -> None:
    runs = LocalJsonRunStore(tmp_path / "runtime")
    runs.save_run(_run(ACC))
    q, lock = ProxyQueue(tmp_path / "q.json"), QueueLock(tmp_path / "q.lock")
    added = q.add([_item(ACC)])  # 다시 켠 뒤 '새 공시 가져오기'가 같은 공시를 다시 넣었다
    job, board = Job(query=auto_analyze.SCAN_LABEL, offline=False, llm="mock"), JobBoard()
    assert lock.acquire()
    auto_analyze.fetch_and_analyze(
        job,
        find=lambda: ScanResult(added=added, checked=1),
        queue=q,
        lock=lock,
        board=board,
        limit=5,
        cache_dir=tmp_path,
        runs=runs,
    )
    assert job.status == "완료", job.error
    assert "이미 분석 1건 · 자동 분석 시작 0건" in job.note
    assert q.items()[0].status == DONE and board.jobs() == [] and not lock.held()
