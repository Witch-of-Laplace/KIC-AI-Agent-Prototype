"""대기열 자동 분석 (#207): 13F 보유 종목의 새 DEF 14A(#186)를 찾아 분석까지 돌려 작업함에 올린다.

하루 한 번(cron·작업 스케줄러) 돌리는 명령이다. 화면과 같은 저장소(runtime 폴더 또는 DATABASE_URL)에
실행 기록을 남기므로, 담당자는 다음 날 작업함에서 바로 검토를 시작한다.

    uv run python app/queue_worker.py --scan --since 2026-01-01 --top 100 --limit 10
    uv run python app/queue_worker.py --limit 5 --offline        # 수집 없이 대기 건만, 캐시만

- LLM은 화면과 같은 KIC_APP_LLM을 따른다(app/llm_mode.py). real은 구독·API를 쓰므로 --limit을 작게 둔다.
  정하지 않았거나 키가 없으면 분석하지 않고 1로 끝난다 (Mock 결과를 실제 결과로 남기지 않게).
- 투표를 제출하지 않는다. 결과는 승인 대기 상태로 작업함에 뜬다.
- 한 번에 한 곳만 돈다 (runtime 폴더의 proxy_queue.lock). 다른 워커나 화면 버튼이 돌고 있으면 바로 끝난다.

종료 코드 (cron이 실패를 알아채게):
    0  모두 완료, 분석할 대기 건 없음, 또는 다른 곳이 이미 분석 중
    1  수집(--scan) 실패, LLM 미설정, 또는 한 건 이상 분석 실패
    2  인자 오류
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "app"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from auto_analyze import LIMIT_ENV, analyses_left, daily_limit, kic_data_dir
from llm_mode import LLMUnavailable, make_llm, runtime_dir
from real_jobs import queue_job, run_queue

from kic_proxy_agent.db import make_checkpointer, make_memory_store, make_run_store
from kic_proxy_agent.engine.notify import notifiers_from_env, notify_all, queue_digest
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR
from kic_proxy_agent.ingest.proxy_queue import LOCK_FILE, QUEUE_FILE, ProxyQueue, QueueLock


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="대기열의 새 위임장을 분석해 작업함에 올린다 (#207)"
    )
    parser.add_argument(
        "--scan", action="store_true", help="먼저 13F 보유·N-PX 투표 회사의 새 DEF 14A를 찾는다"
    )
    parser.add_argument("--since", default=None, help="--scan: 이 날짜(YYYY-MM-DD) 이후 공시만")
    parser.add_argument("--top", type=int, default=None, help="--scan: 비중 큰 회사 N곳만")
    parser.add_argument(
        "--extra-targets",
        type=Path,
        default=None,
        help="--scan: 외부 주총 일정 목록 CSV (cik[,issuer_name,ticker])",
    )
    parser.add_argument("--no-npx", action="store_true", help="--scan: N-PX 투표 회사 제외")
    parser.add_argument("--limit", type=int, default=5, help="이번에 분석할 최대 건수 (기본 5)")
    parser.add_argument("--offline", action="store_true", help="EDGAR 캐시만 사용 (네트워크 없음)")
    parser.add_argument("--retry-failed", action="store_true", help="'실패' 건도 다시 대기로")
    parser.add_argument(
        "--accept-new-source",
        metavar="ACCESSION",
        action="append",
        default=[],
        help="원문이 바뀌어 멈춘 공시: 담당자가 확인했으면 새 원문으로 다시 분석 (여러 번 가능)",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit은 1 이상이어야 합니다")
    if args.scan and not args.since:
        parser.error("--scan에는 --since가 필요합니다")

    base = runtime_dir()
    queue = ProxyQueue(base / QUEUE_FILE)
    lock = QueueLock(base / LOCK_FILE)
    if not lock.acquire():
        print(f"다른 곳에서 대기열을 분석 중입니다 → {lock.path}")
        return 0
    try:
        return _run(args, base, queue, lock)
    finally:
        lock.release()


def _run(args, base: Path, queue: ProxyQueue, lock: QueueLock | None = None) -> int:
    scan_failed = False
    if args.scan:
        from kic_proxy_agent.ingest.__main__ import main as ingest_main

        scan = ["queue", "--since", args.since, "--queue", str(queue.path)]
        scan += ["--top", str(args.top)] if args.top else []
        scan += ["--offline"] if args.offline else []
        scan += ["--extra-targets", str(args.extra_targets)] if args.extra_targets else []
        scan += ["--no-npx"] if args.no_npx else []
        scan_ok = ingest_main(scan) == 0
        if lock is not None:
            lock.refresh()  # 조회가 길어도 다른 곳이 잠금을 가져가지 않게
        if not scan_ok:
            scan_failed = True
            print("[실패] 대기열 수집이 실패했습니다. 대기 건만 분석합니다.", file=sys.stderr)

    # 지난 실행이 중간에 죽어 오래 '분석 중'으로 남은 건은 다시 대기로
    queue.reset_stale(retry_failed=args.retry_failed)
    runs = make_run_store(base_dir=base)
    queue.mark_analyzed(runs.list_runs())  # 대기열 파일이 지워져도 분석한 공시는 다시 돌리지 않게
    for acc in args.accept_new_source:
        queue.accept_new_source(acc)
    limit = args.limit
    if (os.environ.get(LIMIT_ENV) or "").strip():  # 하루 한도를 정했으면 화면과 합쳐 지킨다
        limit = min(limit, analyses_left(queue.items(), daily_limit()))
    items = queue.pending(limit)
    if not items:
        print(f"분석할 대기 건이 없습니다 → {queue.path}")
        return 1 if scan_failed else 0

    try:
        llm, llm_name = make_llm()
    except LLMUnavailable as exc:
        print(f"[실패] {exc}", file=sys.stderr)
        return 1
    jobs = [queue_job(i, offline=args.offline, llm=llm_name) for i in items]
    run_queue(
        jobs,
        queue,
        memory=make_memory_store(base_dir=base / "memory"),
        checkpointer=make_checkpointer(path=base / "checkpoints.pkl"),
        runs=runs,
        llm=llm,
        cache_dir=Path(os.environ.get("KIC_EDGAR_CACHE_DIR") or DEFAULT_CACHE_DIR),
        kic_dir=kic_data_dir(),
        rules_version=RuleEngine().rules_version,
        lock=lock,
    )
    for item, job in zip(items, jobs, strict=True):
        label = item.ticker or item.cik
        print(
            f"[{job.status}] {item.filing_date} {label} {item.issuer_name}"
            + (f" — {job.error}" if job.error else "")
        )
    failed = sum(1 for j in jobs if j.status != "완료")
    print(
        f"분석 {len(jobs)}건 · 완료 {len(jobs) - failed} · 실패 {failed} (LLM {llm_name}) → 미열람 주총 목록"
    )
    _notify(jobs, runs, failed)
    return 1 if failed or scan_failed else 0


def _notify(jobs, runs, failed: int) -> None:
    """승인 대기 알림 (#190). 설정(KIC_NOTIFY_*)이 없으면 아무것도 하지 않는다.
    중복 원문으로 분석을 생략한 건은 새로 올라온 것이 아니라 알리지 않는다.
    알림은 부가 기능이라 어떤 오류도 종료 코드를 바꾸지 않는다 (분석 결과는 이미 저장됨)."""
    errors: list[str] = []
    try:
        notifiers = notifiers_from_env(errors=errors)
        if notifiers:
            records = [
                r
                for j in jobs
                if j.status == "완료" and not j.duplicate_of and j.thread_id
                if (r := runs.get_run(j.thread_id)) is not None
            ]
            if digest := queue_digest(records, failed):
                errors += notify_all(notifiers, *digest)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"알림 처리 오류: {type(exc).__name__}")
    for err in errors:
        print(f"[알림 실패] {err}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
