"""#207 새 공시를 가져오면 버튼을 더 누르지 않아도 바로 분석한다. 하루 한도를 넘으면 대기로 남긴다."""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.edgar_client import write_cache_entry
from kic_proxy_agent.ingest.proxy_queue import (
    DONE,
    FAILED,
    PENDING,
    ProxyQueue,
    QueueLock,
    ScanResult,
)
from tests.test_queue_autorun_207 import _cached_accession, _item
from tests.test_real_meeting_ui_185 import _deps, seeded_cache  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
import auto_analyze
from real_jobs import Job, JobBoard

APP = str(ROOT / "app" / "streamlit_app.py")


def _scan_job() -> Job:
    return Job(query=auto_analyze.SCAN_LABEL, offline=True, llm="mock")


def _kic_dir(path: Path) -> Path:
    path.mkdir()
    holding = {
        "cusip": "000000000",
        "issuer_name": "TEST CORP",
        "ticker": "TES",
        "cik": "1234567",
        "weight_bps": 12.0,
        "report_period": "2025-12-31",
        "value_usd_thousands": 1,
    }
    (path / "13f_2025-12-31.json").write_text(json.dumps({"holdings": [holding]}), "utf-8")
    return path


def test_found_filing_is_analyzed_without_another_click(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(auto_analyze, "LOOKBACK_DAYS", 36500)
    q, lock = ProxyQueue(tmp_path / "q.json"), QueueLock(tmp_path / "q.lock")
    job, board, deps = _scan_job(), JobBoard(), _deps(tmp_path)
    kic = _kic_dir(tmp_path / "kic")
    assert lock.acquire()
    auto_analyze.fetch_and_analyze(
        job,
        find=lambda: auto_analyze.find_new_filings(job, q, cache_dir=seeded_cache, kic_dir=kic),
        queue=q,
        lock=lock,
        board=board,
        limit=5,
        cache_dir=seeded_cache,
        kic_dir=kic,
        **deps,
    )
    assert job.status == "완료", job.error
    assert "새 공시 2건 · 자동 분석 시작 1건" in job.note  # 작년 위임장은 원문을 받지 않아 대기
    acc = _cached_accession(seeded_cache)
    item = next(i for i in q.items() if i.accession_number == acc)
    assert item.status == DONE and deps["runs"].get_run(item.thread_id).agenda_total > 0
    # 보유 비중이 분석에도 들어간다 (화면에서 시작한 분석만 '미확인'이던 문제)
    assert deps["runs"].get_run(item.thread_id).holding_weight_bps == 12.0
    assert [j.label for j in board.jobs()] == ["TEST CORP"]
    assert not lock.held()


def test_daily_limit_keeps_the_rest_waiting(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    acc = _cached_accession(seeded_cache)
    q, lock = ProxyQueue(tmp_path / "q.json"), QueueLock(tmp_path / "q.lock")
    write_cache_entry(seeded_cache, _item(acc).source_url, b"x")  # 원문을 받아 둔 것으로
    added = q.add([_item(acc, weight=90), _item("0000000000-26-000001", weight=1)])
    common = {"queue": q, "lock": lock, "limit": 1, "cache_dir": seeded_cache, **_deps(tmp_path)}
    for note in (
        "자동 분석 시작 1건",
        "자동 분석 시작 0건",
    ):  # 같은 날 다시 눌러도 한도를 넘지 않는다
        job = _scan_job()
        assert lock.acquire()
        auto_analyze.fetch_and_analyze(
            job, find=lambda: ScanResult(added=added, checked=2), board=JobBoard(), **common
        )
        assert note in job.note and "하루 한도(1건)로 대기 1건" in job.note
    assert [i.status for i in q.items()] == [DONE, PENDING]


def test_failed_scan_releases_lock_and_analyzes_nothing(tmp_path: Path) -> None:
    q, lock = ProxyQueue(tmp_path / "q.json"), QueueLock(tmp_path / "q.lock")
    q.add([_item("a")])
    job = _scan_job()
    assert lock.acquire()
    auto_analyze.fetch_and_analyze(
        job,
        find=lambda: ScanResult(errors=["1: 접속 실패"], checked=1),
        queue=q,
        lock=lock,
        board=JobBoard(),
        limit=5,
        cache_dir=tmp_path,
    )
    assert job.status == "실패" and "접속 실패" in job.error
    assert q.items()[0].status == PENDING and not lock.held()


def test_offline_leaves_undownloaded_filing_waiting(tmp_path: Path) -> None:
    q, lock = ProxyQueue(tmp_path / "q.json"), QueueLock(tmp_path / "q.lock")
    q.add([_item("a")])
    job = _scan_job()
    assert lock.acquire()
    auto_analyze.fetch_and_analyze(
        job,
        find=lambda: ScanResult(checked=1),
        queue=q,
        lock=lock,
        board=JobBoard(),
        limit=5,
        cache_dir=tmp_path,
    )
    assert "원문이 없어 대기 1건" in job.note and q.items()[0].status == PENDING


def test_requeued_item_still_counts_today_and_lock_is_owned(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("a")])
    q.update("a", status=FAILED)
    q.reset_stale(retry_failed=True)
    assert q.items()[0].status == PENDING and auto_analyze.analyses_left(q.items(), 1) == 0
    mine, other = QueueLock(tmp_path / "q.lock"), QueueLock(tmp_path / "q.lock")
    assert mine.acquire()
    other.release()  # 남의 잠금은 풀지 않는다
    assert mine.held()
    mine.release()
    assert not mine.held()


@pytest.mark.parametrize(("raw", "want"), [("", 5), ("1", 1), ("-3", 0), ("많이", 0)])
def test_limit_setting_never_errs_toward_spending(monkeypatch, raw: str, want: int) -> None:
    monkeypatch.setenv(auto_analyze.LIMIT_ENV, raw)
    assert auto_analyze.daily_limit() == want


def test_limit_counts_korean_days(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("a")])
    q.update("a", status=DONE, now=datetime(2026, 12, 16, 16, tzinfo=UTC))  # 한국 17일 01시
    noon = datetime(2026, 12, 17, 3, tzinfo=UTC)
    assert auto_analyze.analyses_left(q.items(), 5, now=noon) == 4
    assert auto_analyze.analyses_left(q.items(), 5, now=datetime(2026, 12, 18, 3, tzinfo=UTC)) == 5


def _open(monkeypatch, **env):
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    at = testing.AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception
    return at


def test_public_demo_shows_button_with_notice_but_locked(monkeypatch) -> None:
    at = _open(monkeypatch, KIC_APP_LLM="")
    assert any("공개 시연판에서는 새 분석을 꺼 두었습니다" in i.value for i in at.info)
    assert at.button(key="scan_start").disabled and at.button(key="real_start").disabled


def test_ready_screen_unlocks_new_analysis(monkeypatch) -> None:
    at = _open(monkeypatch)
    assert not at.button(key="scan_start").disabled and not at.text_input(key="real_query").disabled


@pytest.mark.parametrize("env", [{"KIC_REQUIRE_LOGIN": "1"}, {"KIC_REVIEWERS": "김열람:viewer"}])
def test_guest_or_viewer_cannot_start_analysis(monkeypatch, tmp_path, env) -> None:
    ProxyQueue(tmp_path / "proxy_queue.json").add([_item("a")])
    at = _open(monkeypatch, KIC_RUNTIME_DIR=str(tmp_path), **env)
    assert at.button(key="queue_start").disabled
    assert at.button(key="scan_start").disabled and at.button(key="real_start").disabled
    assert at.text_input(key="real_query").disabled
    assert any("담당자" in w.value and "새 분석" in w.value for w in at.warning)


def test_screen_fetches_and_analyzes_in_one_click(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import kic_proxy_agent.ingest.__main__ as ingest

    monkeypatch.setattr(auto_analyze, "LOOKBACK_DAYS", 36500)
    monkeypatch.setattr(ingest, "DEFAULT_OUT", _kic_dir(tmp_path / "kic"))
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    at = _open(monkeypatch, KIC_EDGAR_CACHE_DIR=str(seeded_cache))
    at.button(key="scan_start").click().run()
    deadline = time.time() + 30
    while time.time() < deadline:
        at.run()
        if any((b.key or "").startswith("open_meeting:") for b in at.button):
            break
        time.sleep(0.2)
    assert any((b.key or "").startswith("open_meeting:") for b in at.button)
    at.run()
    assert not at.exception
    assert any("새 공시 찾기 완료" in i.value for i in at.info)


def test_scan_skips_old_filing_pages(monkeypatch) -> None:
    """since보다 오래된 공시 목록 페이지는 받지 않는다 (회사마다 요청이 두 배로 늘지 않게)."""
    from kic_proxy_agent.ingest.edgar_filings import list_filings
    from kic_proxy_agent.schemas import FormType

    recent = {
        "form": ["8-K"],
        "filingDate": ["2026-12-01"],
        "accessionNumber": ["0000000001-26-000001"],
        "primaryDocument": ["a.htm"],
        "reportDate": [""],
    }
    pages = [{"name": "old.json", "filingTo": "2024-01-01"}]
    urls: list[str] = []

    class _Client:
        def get(self, url: str, **_kw) -> bytes:
            urls.append(url)
            body = {"cik": "1", "name": "T", "filings": {"recent": recent, "files": pages}}
            return json.dumps(body).encode()

    found = list_filings(_Client(), "1", forms=(FormType.DEF_14A,), since="2026-11-01")
    assert found.filings == [] and len(urls) == 1


def test_worker_keeps_its_lock_fresh_while_analyzing(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """워커도 건마다 잠금을 갱신한다 (1시간이 지나 화면이 같이 분석을 시작하지 않게)."""
    import queue_worker

    runtime = tmp_path / "runtime"
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(runtime))
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ProxyQueue(runtime / "proxy_queue.json").add([_item(_cached_accession(seeded_cache))])
    refreshed: list[bool] = []
    monkeypatch.setattr(QueueLock, "refresh", lambda self: refreshed.append(self.held()))
    assert queue_worker.main(["--offline"]) == 0
    assert refreshed == [True] and not (runtime / "proxy_queue.lock").exists()


def test_kic_data_dir_falls_back_to_bundled_copy(tmp_path, monkeypatch):
    """배포판처럼 `ingest kic` 캐시가 없으면 저장소에 넣어 둔 KIC 공시 사본을 쓴다."""
    from kic_proxy_agent.ingest import __main__ as ingest

    monkeypatch.setattr(ingest, "DEFAULT_OUT", tmp_path / "empty")
    assert auto_analyze.kic_data_dir() == auto_analyze.BUNDLED_KIC_DIR
    assert any(auto_analyze.BUNDLED_KIC_DIR.glob("13f_*.json"))
    assert any(auto_analyze.BUNDLED_KIC_DIR.glob("npx_*.json"))

    cached = tmp_path / "cache"
    cached.mkdir()
    (cached / "13f_2026-09-30.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(ingest, "DEFAULT_OUT", cached)
    assert auto_analyze.kic_data_dir() == cached
