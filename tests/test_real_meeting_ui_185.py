"""#185 화면에서 실제 주총 분석: 캐시(오프라인)로 수집 → 백그라운드 분석 → 작업함, 실패는 사유와 함께."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from kic_proxy_agent.db import make_checkpointer
from kic_proxy_agent.db.runs import LocalJsonRunStore
from kic_proxy_agent.ingest.real_meeting import (
    make_client,
    resolve_cik,
)
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.test_real_meeting_e2e import _fake

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from real_jobs import Job, JobBoard, run_job

APP = str(ROOT / "app" / "streamlit_app.py")


@pytest.fixture
def seeded_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """가짜 EDGAR로 한 번 받아 캐시에 남긴다 → 이후는 네트워크 없이 캐시만."""
    monkeypatch.setenv("SEC_USER_AGENT", "Dokseo Team dokseo@school.ac.kr")
    cache = tmp_path / "edgar"
    client = make_client(cache, offline=False, transport=_fake())
    EdgarSecProvider(client).fetch_meeting(resolve_cik(client, cik=None, ticker="tes"))
    return cache


def _deps(tmp_path: Path):
    return {
        "memory": LocalJsonMemoryStore(base_dir=tmp_path / "m"),
        "checkpointer": make_checkpointer(path=tmp_path / "ck.pkl"),
        "runs": LocalJsonRunStore(base_dir=tmp_path),
        "llm": MockAgentLLMClient(),
    }


def test_offline_job_runs_to_approval_and_is_recorded(seeded_cache: Path, tmp_path) -> None:
    deps = _deps(tmp_path)
    job = Job(query="tes", offline=True, llm="mock")
    run_job(job, cache_dir=seeded_cache, **deps)
    assert job.status == "완료", job.error
    assert job.steps[:2] == ["수집", "ingest_and_gate"] and "human_approval" in job.steps
    run = deps["runs"].get_run(job.thread_id)
    assert run.source == "edgar-cache" and run.llm == "mock"
    assert run.company_name and run.agenda_total > 0 and run.status == "미검토"


def test_failed_fetch_is_recorded_with_reason(tmp_path: Path) -> None:
    deps = _deps(tmp_path)
    job = Job(query="tes", offline=True, llm="mock")
    run_job(job, cache_dir=tmp_path / "empty", **deps)  # 빈 캐시 + 오프라인 → 수집 실패
    assert job.status == "실패" and job.error
    run = deps["runs"].get_run(job.thread_id)
    assert run.error == job.error and run.meeting_ref == "TES"


def test_unexpected_parser_error_still_fails_with_record(monkeypatch, tmp_path: Path) -> None:
    import real_jobs

    def boom(*_a, **_k):
        raise AttributeError("파서 예외")

    monkeypatch.setattr(real_jobs, "fetch_real_meeting", boom)
    deps = _deps(tmp_path)
    job = Job(query="brk.b", offline=True, llm="mock")
    run_job(job, cache_dir=tmp_path, **deps)
    assert job.status == "실패" and "파서 예외" in job.error
    assert deps["runs"].get_run(job.thread_id).meeting_ref == "BRK-B"


def test_job_board_runs_in_background(seeded_cache: Path, tmp_path: Path) -> None:
    deps = _deps(tmp_path)
    board = JobBoard()
    job = board.submit(
        Job(query="tes", offline=True, llm="mock"),
        lambda j: run_job(j, cache_dir=seeded_cache, **deps),
    )
    deadline = time.time() + 30
    while not job.done and time.time() < deadline:
        time.sleep(0.1)
    assert job.status == "완료" and not board.running()


def test_screen_starts_real_meeting_and_shows_it_in_inbox(
    seeded_cache: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_EDGAR_CACHE_DIR", str(seeded_cache))
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)  # 연락처가 없으면 받아 둔 공시만 쓴다
    at = testing.AppTest.from_file(APP, default_timeout=60)
    at.run()
    at.text_input(key="real_query").input("TES").run()
    at.button(key="real_start").click().run()
    assert not at.exception
    deadline = time.time() + 30
    while time.time() < deadline:
        at.run()
        if any((b.key or "") == "open_meeting:TES:1" for b in at.button):
            break
        time.sleep(0.2)
    at.button(key="open_meeting:TES:1").click().run()
    assert not at.exception
    assert at.session_state["state"]["meeting"].ticker == "TES"
