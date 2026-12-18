"""화면에서 실제 주총 분석 시작 (#185): EDGAR(또는 캐시) 수집 → 그래프를 백그라운드 스레드에서 돌린다.

스레드는 Streamlit API를 부르지 않고 JobBoard에 진행만 적는다. 화면은 JobBoard를 읽어 그린다.
끝나면 실행 기록(RunStore)에 남아 작업함(#182)에 뜨고, 실패도 사유와 함께 작업함에 남는다.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kic_proxy_agent.db.runs import RunStore, start_run
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.proxy_queue import (
    DONE,
    FAILED,
    RUNNING,
    ProxyQueue,
    QueueItem,
    QueueLock,
    check_source,
)
from kic_proxy_agent.ingest.real_meeting import FetchedProvider, fetch_real_meeting
from kic_proxy_agent.ingest.security_map import normalize_ticker
from kic_proxy_agent.llm.metering import LLMMeter

# steps에는 끝난 단계가 쌓인다(start_run의 on_step). 화면에는 그다음에 하고 있는 일을 보인다.
STEP_LABEL = {
    "수집": "공시 원문을 읽고 안건을 나누고 있습니다",
    "ingest_and_gate": "안건마다 조사하고 의견 초안을 쓰고 검증하고 있습니다",
    "run_agendas": "안건끼리 어긋나는 판단이 없는지 보고 있습니다",
    "ask_human_question": "담당자의 답변을 기다립니다",
    "synthesis": "결과를 정리하고 있습니다",
    "human_approval": "담당자의 승인을 기다립니다",
    "generate_deliverable": "결재 파일을 만들었습니다",
}


@dataclass
class Job:
    query: str
    offline: bool
    llm: str
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    status: str = "수집 중"  # (대기) / 수집 중 / 분석 중 / 완료 / 실패
    steps: list[str] = field(default_factory=list)
    error: str | None = None
    thread_id: str | None = None
    year: int | None = None  # 접수 연도 (없으면 최신 DEF 14A)
    accession: str | None = None  # 대기열 공시 접수번호 (#207): 그 공시만 분석한다
    filing_hash: str | None = None  # 읽은 원문 sha256
    meeting_id: str | None = None  # 읽은 공시 (CIK-연도-접수번호)
    cik: str | None = None
    duplicate_of: str | None = None  # 같은 원문을 이미 분석한 대기열 접수번호 (분석 생략)
    label: str | None = None  # 화면에 보일 이름 (없으면 query)
    note: str = ""  # 새 공시 찾기(#207)의 진행·결과 한 줄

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
    kic_dir: Path | None = None,
    rules_version: str | None = None,
    precheck: Callable[[Job], QueueItem | None] | None = None,
) -> None:
    """한 건을 끝까지 (동기). 수집 실패도 실행 기록에 사유와 함께 남긴다.

    precheck: 원문을 읽은 뒤 분석 전에 부른다. 예외면 실패로 남기고, 이미 분석한 항목을 돌려주면
    그 실행 기록을 가리키고 분석을 생략한다 (대기열 원문 지문 대조).
    """
    meta: dict[str, Any] = {
        "source": "edgar-cache" if job.offline else "edgar",
        "llm": job.llm,
        "rules_version": rules_version,
    }
    job.status = "수집 중"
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
            kic_dir=kic_dir,
            precheck=precheck,
        )
    except Exception as exc:  # noqa: BLE001  백그라운드 스레드가 '수집 중'으로 멈춘 채 죽지 않게
        job.error, job.status = f"{type(exc).__name__}: {exc}", "실패"


def _failure_ref(query: str) -> str:
    """성공 기록과 같은 키: 티커는 정규화(BRK.B → BRK-B), 숫자는 CIK 그대로."""
    q = query.strip()
    return str(int(q)) if q.isdigit() else (normalize_ticker(q) or "?")


def _run(
    job: Job,
    meta: dict,
    *,
    memory,
    checkpointer,
    runs: RunStore,
    llm,
    cache_dir,
    kic_dir,
    precheck=None,
) -> None:
    try:
        fetched = fetch_real_meeting(
            job.query,
            cache_dir=cache_dir,
            offline=job.offline,
            year=job.year,
            accession=job.accession,
            kic_dir=kic_dir,
        )
        if job.accession and job.accession not in fetched.bundle.meeting_id:
            raise RuntimeError(
                f"대기열 공시 {job.accession} 대신 {fetched.bundle.meeting_id}를 읽었습니다"
            )
        job.filing_hash = fetched.bundle.filing_hash
        job.meeting_id, job.cik = fetched.bundle.meeting_id, fetched.bundle.cik
        same = precheck(job) if precheck else None
    except Exception as exc:  # noqa: BLE001  파서 예외까지 실패로 기록
        error = f"{type(exc).__name__}: {exc}"
        failed = runs.reserve_run(_failure_ref(job.query), **meta)
        runs.save_run(failed.model_copy(update={"error": error}))
        # 기록을 먼저 저장한 뒤 상태를 바꾼다: 화면이 '끝남'을 보고 다시 그릴 때 실패 줄이 있어야 한다
        job.thread_id, job.error, job.status = failed.thread_id, error, "실패"
        return
    if same is not None:
        job.duplicate_of, job.thread_id, job.status = same.accession_number, same.thread_id, "완료"
        job.steps.append("중복 원문")
        return
    bundle = fetched.bundle
    job.status = "분석 중"
    meter = LLMMeter(llm)  # 이 실행의 LLM 호출·토큰·비용 (#188)
    graph = build_meeting_graph(
        sec_provider=FetchedProvider(fetched.provider, bundle),
        rule_engine=RuleEngine(),
        llm=meter,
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
            meter=meter,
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

    def add(self, jobs: list[Job]) -> None:
        """차례를 기다리는 작업을 목록에 올린다 (돌리는 것은 부르는 쪽)."""
        with self._lock:
            for job in jobs:
                job.status = "대기"
                self._jobs[job.job_id] = job

    def submit_sequence(self, jobs: list[Job], work: Callable[[list[Job]], None]) -> list[Job]:
        """여러 작업을 목록에 올리고 스레드 하나에서 차례로 돌린다 (대기열 일괄 분석, #207)."""
        if not jobs:
            return []
        self.add(jobs)
        threading.Thread(target=work, args=(jobs,), daemon=True, name="job-queue").start()
        return jobs

    def jobs(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.started_at, reverse=True)

    def running(self) -> list[Job]:
        return [j for j in self.jobs() if not j.done]


# --- 대기열 → 분석 (#207) ---------------------------------------------------------


def run_direct_job(job: Job, queue: ProxyQueue, **deps) -> None:
    """티커·CIK로 바로 분석하고, 같은 공시가 대기열에 있으면 '분석 완료'로 적는다 (다시 분석하지 않게)."""
    run_job(job, **deps)
    if job.status != "완료" or not (job.meeting_id and job.cik and job.thread_id):
        return
    try:
        queue.record_direct_run(
            cik=job.cik,
            meeting_id=job.meeting_id,
            filing_hash=job.filing_hash,
            thread_id=job.thread_id,
        )
    except Exception:  # noqa: BLE001, S110  대기열 파일을 못 써도 분석 결과는 작업함에 있다
        pass


def queue_job(item: QueueItem, *, offline: bool, llm: str) -> Job:
    """대기열 항목 하나를 분석 작업으로. CIK로 찾고 그 공시의 접수 연도·접수번호를 고정한다."""
    return Job(
        query=item.cik.strip(),  # 숫자가 아니면 분석 단계에서 그 건만 실패로 남는다
        offline=offline,
        llm=llm,
        accession=item.accession_number,
    )


def run_queue_item(job: Job, queue: ProxyQueue, **deps) -> None:
    """대기열 상태를 '분석 중'으로 바꾸고 분석한 뒤 결과(실행 기록·실패 사유)를 대기열에 적는다."""
    queue.update(job.accession, status=RUNNING)

    def precheck(j: Job) -> QueueItem | None:
        return check_source(queue.items(), j.accession, j.filing_hash or "")

    run_job(job, precheck=precheck, **deps)
    first = next((i for i in queue.items() if i.accession_number == job.accession), None)
    keep_hash = first.filing_hash if first and first.filing_hash else job.filing_hash
    if job.status == "완료":
        queue.update(
            job.accession,
            status=DONE,
            thread_id=job.thread_id,
            error=None,
            filing_hash=keep_hash,
            duplicate_of=job.duplicate_of,
        )
    else:
        queue.update(job.accession, status=FAILED, thread_id=job.thread_id, error=job.error)


ANALYZE_WORKERS_ENV = "KIC_ANALYZE_WORKERS"
DEFAULT_ANALYZE_WORKERS = 3


def analyze_workers() -> int:
    """대기열을 동시에 몇 건씩 분석할지 (KIC_ANALYZE_WORKERS, 기본 3, 1이면 차례로)."""
    raw = (os.environ.get(ANALYZE_WORKERS_ENV) or "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_ANALYZE_WORKERS
    except ValueError:
        return DEFAULT_ANALYZE_WORKERS


def _run_queue_one(job: Job, queue: ProxyQueue, lock: QueueLock | None, deps: dict) -> None:
    """한 건에서 대기열 파일 쓰기 등 예외가 나도 그 건만 실패로 남긴다."""
    if lock is not None:
        lock.refresh()
    try:
        run_queue_item(job, queue, **deps)
    except Exception as exc:  # noqa: BLE001
        job.error, job.status = f"{type(exc).__name__}: {exc}", "실패"
        try:  # 분석이 끝났다면 실행 기록·지문을 잃지 않게 (다시 돌려 이중 분석하지 않도록)
            first = next((i for i in queue.items() if i.accession_number == job.accession), None)
            extra = {"filing_hash": job.filing_hash} if first and not first.filing_hash else {}
            queue.update(
                job.accession,
                status=FAILED,
                error=job.error,
                thread_id=job.thread_id,
                **extra,
            )
        except Exception:  # noqa: BLE001, S110  대기열 파일 자체를 못 쓰면 작업 목록에만 남는다
            pass


def run_queue(
    jobs: list[Job],
    queue: ProxyQueue,
    *,
    lock: QueueLock | None = None,
    workers: int | None = None,
    **deps,
) -> None:
    """여러 건을 `workers`건씩 동시에 분석한다 (기본 `analyze_workers()`).

    대기열·실행 기록·체크포인트 저장소는 스레드 잠금을 쓰므로 같은 프로세스에서 함께 써도 된다.
    `lock`을 주면 건마다 갱신하고 모두 끝나면 푼다 (화면 버튼·워커가 잡은 잠금).
    같은 회사(CIK) 공시는 한 줄에서 차례로 돈다: 앞 건이 끝나야 같은 원문 중복 검사가 그 결과를 본다.
    """
    n = max(1, workers or analyze_workers())
    groups: dict[str, list[Job]] = {}
    for job in jobs:
        groups.setdefault(job.query, []).append(job)

    def run_group(group: list[Job]) -> None:
        for job in group:
            _run_queue_one(job, queue, lock, deps)

    try:
        if n == 1 or len(groups) <= 1:
            run_group(jobs)
            return
        with ThreadPoolExecutor(
            max_workers=min(n, len(groups)), thread_name_prefix="analyze"
        ) as pool:
            for _ in pool.map(run_group, groups.values()):
                pass
    finally:
        if lock is not None:
            lock.release()
