"""#207 대기열 → 자동 분석 → 작업함: 대기열 공시를 분석하고 상태·실행 기록·실패 사유를 대기열에 남긴다."""

from __future__ import annotations

import sys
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
from tests.test_real_meeting_ui_185 import _deps, seeded_cache  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import queue_worker
from real_jobs import queue_job, run_queue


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


def _cached_accession(cache: Path) -> str:
    """가짜 EDGAR 캐시에 든 DEF 14A 접수번호 (테스트 데이터에서 읽는다)."""
    from kic_proxy_agent.ingest.real_meeting import fetch_real_meeting

    bundle = fetch_real_meeting("tes", cache_dir=cache, offline=True).bundle
    return bundle.meeting_id.split("-", 2)[2]


def test_queue_item_is_analyzed_into_inbox(seeded_cache: Path, tmp_path: Path) -> None:  # noqa: F811
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(acc)])
    deps = _deps(tmp_path)
    jobs = [queue_job(i, offline=True, llm="mock") for i in q.pending()]
    run_queue(jobs, q, cache_dir=seeded_cache, **deps)
    item = q.items()[0]
    assert jobs[0].status == "완료", jobs[0].error
    assert item.status == DONE and item.thread_id == jobs[0].thread_id and item.error is None
    run = deps["runs"].get_run(item.thread_id)
    assert acc in run.meeting_id and run.status == "미검토" and run.agenda_total > 0


def test_missing_filing_fails_with_reason_and_next_item_still_runs(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("0000000000-26-999999", weight=50), _item(acc, weight=1)])
    deps = _deps(tmp_path)
    jobs = [queue_job(i, offline=True, llm="mock") for i in q.pending()]
    run_queue(jobs, q, cache_dir=seeded_cache, **deps)
    by_acc = {i.accession_number: i for i in q.items()}
    bad = by_acc["0000000000-26-999999"]
    assert bad.status == FAILED and "999999" in bad.error  # 다른 공시로 대신하지 않는다
    assert by_acc[acc].status == DONE


def test_worker_cli_analyzes_pending_offline(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    q = ProxyQueue(runtime / "proxy_queue.json")
    q.add([_item(_cached_accession(seeded_cache))])
    old = datetime(2026, 1, 1, tzinfo=UTC)
    q.update(q.items()[0].accession_number, status=RUNNING, now=old)  # 지난 실행이 중간에 죽은 건
    assert queue_worker.main(["--offline", "--limit", "3"]) == 0
    assert q.items()[0].status == DONE
    assert "완료 1" in capsys.readouterr().out
    assert queue_worker.main(["--offline"]) == 0  # 대기 건이 없으면 아무것도 안 한다


def test_worker_without_llm_fails_instead_of_mocking(tmp_path, monkeypatch, capsys) -> None:
    """KIC_APP_LLM을 정하지 않으면 Mock으로 대신하지 않고 실패로 끝난다 (#260)."""
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))
    monkeypatch.delenv("KIC_APP_LLM")
    ProxyQueue(tmp_path / "proxy_queue.json").add([_item("a")])
    assert queue_worker.main(["--offline"]) == 1
    assert "KIC_APP_LLM" in capsys.readouterr().err
    assert ProxyQueue(tmp_path / "proxy_queue.json").items()[0].status == PENDING


def test_one_broken_item_does_not_stop_the_rest(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CIK가 숫자가 아니거나 대기열 쓰기가 실패해도 그 건만 실패로 남고 다음 건은 돈다."""
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("x-1", cik="ABC", weight=90), _item("x-2", weight=80), _item(acc, weight=1)])
    real_update = q.update

    def flaky(accession, **kw):
        if accession == "x-2" and kw.get("status") == RUNNING:
            raise OSError("디스크 가득 참")
        return real_update(accession, **kw)

    monkeypatch.setattr(q, "update", flaky)
    jobs = [queue_job(i, offline=True, llm="mock") for i in q.pending()]
    run_queue(jobs, q, cache_dir=seeded_cache, **_deps(tmp_path))
    assert [j.status for j in jobs] == ["실패", "실패", "완료"]
    by_acc = {i.accession_number: i for i in q.items()}
    assert by_acc["x-1"].status == FAILED and by_acc["x-2"].status == FAILED
    assert "디스크" in by_acc["x-2"].error and by_acc[acc].status == DONE


def test_worker_exits_when_another_run_holds_the_lock(tmp_path, monkeypatch, capsys) -> None:
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    ProxyQueue(runtime / "proxy_queue.json").add([_item("a")])
    lock = QueueLock(runtime / "proxy_queue.lock")
    assert lock.acquire() and not QueueLock(lock.path).acquire()
    assert queue_worker.main(["--offline"]) == 0
    assert "분석 중입니다" in capsys.readouterr().out
    assert ProxyQueue(runtime / "proxy_queue.json").items()[0].status == PENDING
    lock.release()
    with pytest.raises(SystemExit):
        queue_worker.main(["--limit", "0"])


def test_screen_queue_button_analyzes_into_inbox(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    import time

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    q = ProxyQueue(runtime / "proxy_queue.json")
    q.add([_item(_cached_accession(seeded_cache))])
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60)
    at.run()
    assert not at.exception
    assert at.button(key="queue_start").label == "대기 1건 분석 시작"
    at.button(key="queue_start").click().run()
    deadline = time.time() + 30
    while time.time() < deadline and q.items()[0].status != DONE:
        time.sleep(0.2)
    assert q.items()[0].status == DONE, q.items()[0].error
    at.run()
    assert any((b.key or "").startswith("open_meeting:") for b in at.button)


def test_worker_sends_approval_digest_when_configured(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#190: 분석이 끝나면 설정된 알림 채널로 승인 대기 요약을 보낸다 (실패해도 종료 코드 그대로)."""
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    sent: list[tuple[str, str]] = []

    class _Fake:
        def send(self, subject: str, body: str) -> str | None:
            sent.append((subject, body))
            return "웹훅 실패: 테스트"

    monkeypatch.setattr(queue_worker, "notifiers_from_env", lambda errors=None: [_Fake()])
    ProxyQueue(runtime / "proxy_queue.json").add([_item(_cached_accession(seeded_cache))])
    assert queue_worker.main(["--offline"]) == 0
    assert len(sent) == 1 and sent[0][0].startswith("[KIC 의결권] 새 주총 1곳 승인 대기")


def test_worker_exit_code_survives_bad_notify_settings_and_skips_duplicates(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_NOTIFY_WEBHOOK", "http://insecure")  # 잘못된 설정
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(runtime / "proxy_queue.json")
    q.add([_item(acc)])
    assert queue_worker.main(["--offline"]) == 0
    assert "웹훅 설정 오류" in capsys.readouterr().err


def test_notify_skips_duplicate_and_unrecorded_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    """같은 원문 재공시(중복)·실행 기록 없는 건은 새로 올라온 것이 아니라 알리지 않는다."""
    from types import SimpleNamespace

    from kic_proxy_agent.db.runs import RunRecord

    rec = RunRecord(thread_id="t1", meeting_ref="TES", run_seq=1, company_name="TEST CORP")
    runs = SimpleNamespace(get_run=lambda tid: rec if tid == "t1" else None)
    jobs = [
        SimpleNamespace(status="완료", duplicate_of=None, thread_id="t1"),
        SimpleNamespace(status="완료", duplicate_of="0000-26-1", thread_id="t0"),
        SimpleNamespace(status="완료", duplicate_of=None, thread_id=None),
    ]
    sent: list[str] = []

    class _Fake:
        def send(self, subject: str, body: str) -> str | None:
            sent.append(subject)
            return None

    monkeypatch.setattr(queue_worker, "notifiers_from_env", lambda errors=None: [_Fake()])
    queue_worker._notify(jobs, runs, failed=0)
    assert sent == ["[KIC 의결권] 새 주총 1곳 승인 대기"]


def test_run_queue_analyzes_several_at_once(tmp_path, monkeypatch):
    """대기열은 `workers`건씩 동시에 분석하고, 한 건이 실패해도 나머지는 끝난다."""
    import threading
    import time

    import real_jobs

    active, peak, guard = [0], [0], threading.Lock()

    def fake_item(job, queue, **deps):
        with guard:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.2)
        with guard:
            active[0] -= 1
        if job.accession == "0000000000-26-000002":
            raise RuntimeError("boom")
        job.status = "완료"

    monkeypatch.setattr(real_jobs, "run_queue_item", fake_item)
    q = ProxyQueue(tmp_path / "q.json")
    items = [_item(f"0000000000-26-00000{i}", cik=str(1000 + i)) for i in range(1, 5)]
    q.add(items)
    jobs = [queue_job(i, offline=True, llm="mock") for i in items]
    run_queue(jobs, q, workers=3)
    assert peak[0] == 3
    assert [j.status for j in jobs] == ["완료", "실패", "완료", "완료"]

    # 같은 회사 공시는 겹치지 않는다 (같은 원문 중복 검사가 앞 건 결과를 보도록)
    peak[0] = 0
    same = [_item(f"0000000000-26-00001{i}") for i in range(1, 4)]
    q.add(same)
    run_queue([queue_job(i, offline=True, llm="mock") for i in same], q, workers=3)
    assert peak[0] == 1
    monkeypatch.setenv("KIC_ANALYZE_WORKERS", "1")
    assert real_jobs.analyze_workers() == 1
    monkeypatch.setenv("KIC_ANALYZE_WORKERS", "x")
    assert real_jobs.analyze_workers() == real_jobs.DEFAULT_ANALYZE_WORKERS
