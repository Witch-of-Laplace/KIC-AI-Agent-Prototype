"""화면에서 실제 주총 분석 시작 (#185): EDGAR(또는 캐시) 수집 → 그래프를 백그라운드 스레드에서 돌린다.

스레드는 Streamlit API를 부르지 않고 JobBoard에 진행만 적는다. 화면은 JobBoard를 읽어 그린다.
끝나면 실행 기록(RunStore)에 남아 작업함(#182)에 뜨고, 실패도 사유와 함께 작업함에 남는다.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kic_proxy_agent.db.runs import RunStore, start_run
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.real_meeting import FetchedProvider, fetch_real_meeting
from kic_proxy_agent.ingest.security_map import normalize_ticker

STEP_LABEL = {
    "수집": "1~4 공시 수집·안건·품질 게이트",
    "ingest_and_gate": "1~4 공시 수집·안건·품질 게이트",
    "run_agendas": "5~10 안건별 Tier·조사·초안·검증",
    "ask_human_question": "담당자 질문 대기",
    "synthesis": "11 주총 종합",
    "human_approval": "12 승인 대기",
    "generate_deliverable": "13 결재 산출물",
}


@dataclass
class Job:
    query: str
    offline: bool
    llm: str
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: str = "수집 중"  # 수집 중 / 분석 중 / 완료 / 실패
    steps: list[str] = field(default_factory=list)
    error: str | None = None
    thread_id: str | None = None

    @property
    def done(self) -> bool:
        return self.status in ("완료", "실패")

    @property
    def last_step(self) -> str:
        return STEP_LABEL.get(self.steps[-1], self.steps[-1]) if self.steps else "시작"


def run_job(
    job: Job,
    *,
    memory,
    checkpointer,
    runs: RunStore,
    llm,
    cache_dir: Path,
    rules_version: str | None = None,
) -> None:
    """한 건을 끝까지 (동기). 수집 실패도 실행 기록에 사유와 함께 남긴다."""
    meta: dict[str, Any] = {
        "source": "edgar-cache" if job.offline else "edgar",
        "llm": job.llm,
        "rules_version": rules_version,
    }
    job.steps.append("수집")
    try:
        _run(
            job,
            meta,
            memory=memory,
            checkpointer=checkpointer,
            runs=runs,
            llm=llm,
            cache_dir=cache_dir,
        )
    except Exception as exc:  # noqa: BLE001  백그라운드 스레드가 '수집 중'으로 멈춘 채 죽지 않게
        job.error, job.status = f"{type(exc).__name__}: {exc}", "실패"


def _failure_ref(query: str) -> str:
    """성공 기록과 같은 키: 티커는 정규화(BRK.B → BRK-B), 숫자는 CIK 그대로."""
    q = query.strip()
    return str(int(q)) if q.isdigit() else (normalize_ticker(q) or "?")


def _run(job: Job, meta: dict, *, memory, checkpointer, runs: RunStore, llm, cache_dir) -> None:
    try:
        fetched = fetch_real_meeting(job.query, cache_dir=cache_dir, offline=job.offline)
    except Exception as exc:  # noqa: BLE001  파서 예외까지 실패로 기록
        error = f"{type(exc).__name__}: {exc}"
        failed = runs.reserve_run(_failure_ref(job.query), **meta)
        runs.save_run(failed.model_copy(update={"error": error}))
        # 기록을 먼저 저장한 뒤 상태를 바꾼다: 화면이 '끝남'을 보고 다시 그릴 때 실패 줄이 있어야 한다
        job.thread_id, job.error, job.status = failed.thread_id, error, "실패"
        return
    bundle = fetched.bundle
    job.status = "분석 중"
    graph = build_meeting_graph(
        sec_provider=FetchedProvider(fetched.provider, bundle),
        rule_engine=RuleEngine(),
        llm=llm,
        memory=memory,
        checkpointer=checkpointer,
    )
    try:
        record, _ = start_run(
            graph,
            runs,
            meeting_ref=bundle.ticker or bundle.cik,
            user_goal=f"{bundle.company_name} 주총 안건 검토",
            on_step=job.steps.append,
            **meta,
        )
    except Exception as exc:  # noqa: BLE001  실행 기록에는 start_run이 사유를 남겼다
        job.error, job.status = f"{type(exc).__name__}: {exc}", "실패"
        return
    job.thread_id, job.status = record.thread_id, "완료"


class JobBoard:
    """프로세스 하나에 하나 (st.cache_resource). 여러 세션이 같은 목록을 본다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, Job] = {}

    def submit(self, job: Job, work: Callable[[Job], None]) -> Job:
        with self._lock:
            self._jobs[job.job_id] = job
        threading.Thread(target=work, args=(job,), daemon=True, name=f"job-{job.job_id}").start()
        return job

    def jobs(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)

    def running(self) -> list[Job]:
        return [j for j in self.jobs() if not j.done]
