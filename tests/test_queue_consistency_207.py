"""#207 대기열 표가 실제와 맞게: 티커로 바로 분석한 공시도 대기열에서 '분석 완료', 버튼 건수·문구 일치."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.proxy_queue import DONE, FAILED, PENDING, RUNNING, ProxyQueue
from tests.test_queue_autorun_207 import _cached_accession, _item
from tests.test_real_meeting_ui_185 import _deps, seeded_cache  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from real_jobs import Job, run_direct_job

ACC = "0000000000-26-000123"
MEETING = f"1234567-2026-{ACC}"


def _queue(tmp_path: Path, *items) -> ProxyQueue:
    q = ProxyQueue(tmp_path / "q.json")
    q.add(items)
    return q


def test_direct_run_marks_same_accession_done(tmp_path: Path) -> None:
    q = _queue(tmp_path, _item(ACC), _item("0000000000-26-000999"))
    changed = q.record_direct_run(
        cik="1234567", meeting_id=MEETING, filing_hash="h1", thread_id="t1"
    )
    assert [i.accession_number for i in changed] == [ACC]
    by = {i.accession_number: i for i in q.items()}
    assert by[ACC].status == DONE and by[ACC].thread_id == "t1" and by[ACC].filing_hash == "h1"
    assert by["0000000000-26-000999"].status == PENDING  # 같은 회사라도 다른 공시는 그대로


def test_direct_run_matches_same_source_only_in_same_company(tmp_path: Path) -> None:
    mine, other = _item("0000000000-26-000001"), _item("0000000000-26-000002", cik="7654321")
    mine.status = other.status = FAILED
    mine.filing_hash = other.filing_hash = "h1"
    q = _queue(tmp_path, mine, other)
    q.record_direct_run(
        cik="0001234567", meeting_id="1234567-2026-x", filing_hash="h1", thread_id="t1"
    )
    by = {i.cik: i for i in q.items()}
    assert by["1234567"].status == DONE and by["1234567"].error is None
    assert by["7654321"].status == FAILED


def test_direct_run_leaves_running_and_done_items(tmp_path: Path) -> None:
    running, done = _item(ACC), _item(ACC.replace("123", "124"))
    running.status, done.status, done.thread_id = RUNNING, DONE, "old"
    q = _queue(tmp_path, running, done)
    for m in (MEETING, MEETING.replace("123", "124")):
        assert not q.record_direct_run(cik="1234567", meeting_id=m, filing_hash=None, thread_id="t")
    assert [(i.status, i.thread_id) for i in q.items()] == [(RUNNING, None), (DONE, "old")]


def test_queues_on_same_file_share_one_lock(tmp_path: Path) -> None:
    assert ProxyQueue(tmp_path / "q.json")._lock is ProxyQueue(tmp_path / "q.json")._lock


@pytest.mark.parametrize("in_queue", [True, False])
def test_ticker_analysis_updates_queue_row(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    in_queue: bool,
) -> None:
    acc = _cached_accession(seeded_cache) if in_queue else "0000000000-26-000777"
    q = _queue(tmp_path, _item(acc))
    job = Job(query="tes", offline=True, llm="mock")
    run_direct_job(job, q, cache_dir=seeded_cache, **_deps(tmp_path))
    assert job.status == "완료", job.error
    item = q.items()[0]
    if in_queue:
        assert item.status == DONE and item.thread_id == job.thread_id
        assert item.filing_hash == job.filing_hash
    else:
        assert item.status == PENDING and item.thread_id is None


def _app(monkeypatch, tmp_path: Path, n: int, **env):
    testing = pytest.importorskip("streamlit.testing.v1")
    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    ProxyQueue(runtime / "proxy_queue.json").add(
        [_item(f"0000000000-26-{k:06d}", weight=k) for k in range(n)]
    )
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=60)
    at.run()
    assert not at.exception
    return at


def test_queue_button_says_how_many_of_all_waiting(monkeypatch, tmp_path: Path) -> None:
    at = _app(monkeypatch, tmp_path, 14)
    assert at.button(key="queue_start").label == "대기 14건 중 5건 분석 시작"
    box = at.checkbox(key="queue_offline")
    assert box.label == "받아 둔 공시만 사용 (인터넷 연결 없이)" and box.value  # Mock 개발 모드


def test_real_mode_queue_goes_online_by_default(monkeypatch, tmp_path: Path) -> None:
    at = _app(monkeypatch, tmp_path, 1, KIC_APP_LLM="real", SEC_USER_AGENT="Dokseo Team a@b.ac.kr")
    assert at.checkbox(key="queue_offline").value is False


def test_direct_run_does_not_hide_changed_source(tmp_path: Path) -> None:
    """원문이 바뀌어 실패한 항목(지문 H1)은 다른 원문(H2)을 읽은 티커 분석으로 덮지 않는다."""
    q = _queue(tmp_path, _item(ACC))
    q.update(ACC, status=FAILED, filing_hash="h1", error="원문이 바뀌었습니다")
    assert (
        q.record_direct_run(cik="1234567", meeting_id=MEETING, filing_hash="h2", thread_id="t2")
        == []
    )
    item = q.items()[0]
    assert item.status == FAILED and item.filing_hash == "h1" and item.error
