"""새 주총 공시를 가져오면 바로 분석한다 (#207): 공시 찾기 → 대기열 → 분석을 버튼 한 번으로 잇는다.

- 하루 자동 분석 건수에 한도를 둔다 (KIC_AUTO_ANALYZE_LIMIT, 기본 5). 넘는 건은 '대기'로 남는다.
- 투표를 제출하지 않는다. 결과는 승인 대기 상태로 처리할 주총에 뜬다.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from real_jobs import Job, JobBoard, queue_job, run_queue

from kic_proxy_agent.ingest.edgar_client import cache_path_for
from kic_proxy_agent.ingest.proxy_queue import (
    ProxyQueue,
    QueueItem,
    QueueLock,
    ScanResult,
    holding_targets,
    merge_targets,
    npx_targets,
    scan_new_proxies,
)

LIMIT_ENV = "KIC_AUTO_ANALYZE_LIMIT"
DEFAULT_LIMIT = 5
LOOKBACK_DAYS = 40  # 이보다 오래된 위임장은 주총이 이미 끝났을 수 있어 분석하지 않는다
SCAN_WORKERS = 6  # 동시에 조회할 회사 수 (초당 요청 한도는 EdgarClient가 지킨다)
KST = timezone(timedelta(hours=9))
SCAN_LABEL = "KIC 보유 종목"


def daily_limit() -> int:
    """하루 자동 분석 한도. 숫자가 아니거나 음수면 0(자동 분석 안 함): 비용이 드는 쪽으로 틀리지 않게."""
    raw = (os.environ.get(LIMIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_LIMIT
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def analyses_left(items: Iterable[QueueItem], limit: int, *, now: datetime | None = None) -> int:
    """오늘(한국 시간) 더 분석할 수 있는 건수. 실패했거나 다시 '대기'로 돌아간 건도 LLM을 썼을 수 있어 센다.
    중복 원문(분석 생략)만 뺀다."""
    today = (now or datetime.now(UTC)).astimezone(KST).date()
    used = sum(
        1
        for i in items
        if not i.duplicate_of
        and i.updated_at
        and datetime.fromisoformat(i.updated_at).astimezone(KST).date() == today
    )
    return max(0, limit - used)


MANUAL_LIMIT_ENV = "KIC_MANUAL_ANALYZE_LIMIT"
DEFAULT_MANUAL_LIMIT = 5


def manual_limit() -> int:
    """하루 실제 AI 분석 전체 한도 (티커 직접 분석·대기열 버튼이 지킨다). 틀린 값이면 0(막음)."""
    raw = (os.environ.get(MANUAL_LIMIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_MANUAL_LIMIT
    try:
        return max(0, int(raw))
    except ValueError:
        return 0


def manual_left(runs: Iterable, limit: int, *, now: datetime | None = None) -> int:
    """오늘(한국 시간) 더 시작할 수 있는 실제 AI 분석 수. 실패한 실행도 AI를 썼을 수 있어 센다.

    실행 기록(DB)으로 세므로 서버를 다시 켜도 줄지 않는다. 자동 분석 실행도 함께 센다.
    """
    today = (now or datetime.now(UTC)).astimezone(KST).date()
    used = sum(
        1
        for r in runs
        if r.llm == "real"
        and r.source != "saved"  # 저장된 분석을 연 것은 AI를 쓰지 않는다
        and r.started_at.astimezone(KST).date() == today
    )
    return max(0, limit - used)


BUNDLED_KIC_DIR = Path(__file__).resolve().parents[1] / "data" / "kic"


def kic_data_dir() -> Path:
    """KIC 13F·N-PX·투표 결과 폴더.

    `ingest kic`로 받은 캐시가 있으면 그것을, 없으면(배포판) 저장소에 넣어 둔 공개 공시 사본을 쓴다.
    """
    from kic_proxy_agent.ingest import __main__ as ingest

    if any(Path(ingest.DEFAULT_OUT).glob("13f_*.json")):
        return ingest.DEFAULT_OUT
    return BUNDLED_KIC_DIR


def find_new_filings(
    job: Job,
    queue: ProxyQueue,
    *,
    cache_dir: Path,
    kic_dir: Path | None = None,
    lock: QueueLock | None = None,
) -> ScanResult:
    """KIC 13F 보유·N-PX 투표 회사의 새 DEF 14A를 찾아 대기열에 넣는다."""
    from kic_proxy_agent.ingest.__main__ import _load_dotenv
    from kic_proxy_agent.ingest.kic_context import load_kic_context
    from kic_proxy_agent.ingest.real_meeting import make_client

    kic = load_kic_context(kic_dir or kic_data_dir())
    held, _ = holding_targets(kic.holdings or [], lookback_quarters=4)
    targets = merge_targets(held, npx_targets(kic.npx_records or []))
    if not targets:
        raise RuntimeError("KIC 보유 종목 자료가 없어 새 공시를 찾을 수 없습니다 (`ingest kic`)")
    if not job.offline:
        _load_dotenv()  # SEC_USER_AGENT만 읽는다
    since = (datetime.now(UTC).astimezone(KST).date() - timedelta(days=LOOKBACK_DAYS)).isoformat()

    def checked(n: int) -> None:
        job.note = f"{len(targets)}곳 중 {n}곳 확인"
        if lock is not None and n % 50 == 0:
            lock.refresh()

    client = make_client(cache_dir, offline=job.offline)
    return scan_new_proxies(
        client, targets, queue, since=since, workers=SCAN_WORKERS, on_checked=checked
    )


def fetch_and_analyze(
    job: Job,
    *,
    find: Callable[[], ScanResult],
    queue: ProxyQueue,
    lock: QueueLock,
    board: JobBoard,
    limit: int,
    cache_dir: Path,
    **deps,
) -> None:
    """공시를 찾고, 한도 안에서 비중 큰 순으로 이어서 분석한다 (백그라운드 스레드에서 동기로).

    `lock`은 부르는 쪽이 잡아 넘긴다. 어떻게 끝나든 여기서 푼다.
    """
    try:
        job.status = "공시 찾는 중"
        found = find()
        if found.checked and len(found.errors) == found.checked:
            raise RuntimeError(f"모든 회사의 공시 조회에 실패했습니다: {found.errors[0]}")
        queue.reset_stale()
        # 서버를 다시 켜 대기열 파일이 지워졌어도 이미 분석한 공시는 다시 분석하지 않는다
        known = queue.mark_analyzed(deps["runs"].list_runs()) if "runs" in deps else []
        pending = queue.pending()
        ready = pending
        if job.offline:  # 원문을 받아 두지 않은 건을 돌리면 '실패'로 굳으므로 '대기'로 남긴다
            ready = [i for i in pending if cache_path_for(cache_dir, i.source_url).exists()]
        items = ready[: analyses_left(queue.items(), limit)]
        jobs = [queue_job(i, offline=job.offline, llm=job.llm) for i in items]
        for sub, item in zip(jobs, items, strict=True):
            sub.label = item.issuer_name
        job.note = (
            f"{found.checked - len(found.errors)}곳 확인 · 새 공시 {len(found.added)}건"
            + (f" · 이미 분석 {len(known)}건" if known else "")
            + f" · 자동 분석 시작 {len(jobs)}건"
            + (
                f" · 하루 한도({limit}건)로 대기 {over}건"
                if (over := len(ready) - len(jobs))
                else ""
            )
            + (f" · 원문이 없어 대기 {miss}건" if (miss := len(pending) - len(ready)) else "")
            + (f" · 조회 실패 {len(found.errors)}곳" if found.errors else "")
        )
        board.add(jobs)  # '완료'로 바꾸기 전에 올린다: 화면에서 분석이 끊겨 보이지 않게
        job.status = "완료"
    except Exception as exc:  # noqa: BLE001  스레드가 '찾는 중'으로 멈춘 채 죽지 않게
        job.error, job.status = f"{type(exc).__name__}: {exc}", "실패"
        lock.release()
        return
    run_queue(jobs, queue, lock=lock, cache_dir=cache_dir, **deps)
