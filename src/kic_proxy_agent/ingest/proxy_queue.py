"""대상 주총 자동 수집 (#186): KIC 13F 보유 종목의 새 DEF 14A를 찾아 분석 대기열에 넣는다.

SEC는 "보유 종목에 새 위임장이 올라왔다"는 알림을 주지 않으므로, 보유 회사마다 공시 목록(submissions)을
조회해 처음 보는 DEF 14A만 대기열 파일에 더한다. 대기열 키는 EDGAR 접수번호(accession number)다:
공시마다 하나뿐이고, 원문을 내려받지 않고도 알 수 있다 (원문 sha256은 분석할 때 MeetingBundle에 남는다).

실제 운영에서 대행사·Broadridge 주총 피드를 받게 되면 `scan_new_proxies`의 조회 부분만 바꾸면 된다.
투표를 제출하지 않는다. 대기열은 사람이 분석을 시작할 목록일 뿐이다.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import EdgarClient, EdgarError
from kic_proxy_agent.ingest.edgar_filings import list_filings
from kic_proxy_agent.schemas import FormType, HoldingRecord

QUEUE_FILE = "proxy_queue.json"
# 대기 → 분석 중 → 분석 완료 / 실패 (#207). 분석 중에 프로세스가 죽으면 '분석 중'으로 남으므로
# reset_stale()로 오래된 것만 다시 '대기'로 돌린다 (다른 프로세스가 지금 분석 중인 건은 건드리지 않게).
STALE_AFTER = timedelta(hours=6)
LOCK_FILE = "proxy_queue.lock"
PENDING, RUNNING, DONE, FAILED = "대기", "분석 중", "분석 완료", "실패"


@dataclass
class HoldingTarget:
    """조회 대상 회사 1곳 (최신 13F 분기, 같은 CIK의 여러 종목은 비중 합산)."""

    cik: str
    issuer_name: str
    ticker: str | None
    weight_bps: float
    report_period: str


@dataclass
class QueueItem:
    accession_number: str
    cik: str
    issuer_name: str
    ticker: str | None
    form_type: str
    filing_date: str
    source_url: str
    weight_bps: float
    report_period: str  # 비중을 읽은 13F 기준일
    queued_at: str
    status: str = PENDING
    thread_id: str | None = None  # 분석 실행 기록 (작업함에서 여는 키)
    error: str | None = None  # 실패 사유
    updated_at: str | None = None


_ITEM_FIELDS = {f.name for f in fields(QueueItem)}


@dataclass
class ScanResult:
    added: list[QueueItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # "cik: 사유" — 회사 단위 실패
    checked: int = 0


def holding_targets(
    holdings: Iterable[HoldingRecord], *, top: int | None = None
) -> tuple[list[HoldingTarget], int]:
    """최신 13F 분기 보유 종목을 회사(CIK) 단위로 묶어 비중 큰 순으로. CIK 미연결 행 수를 함께 돌려준다."""
    rows = list(holdings)
    if not rows:
        return [], 0
    latest = max(r.report_period for r in rows)
    by_cik: dict[str, HoldingTarget] = {}
    unmapped = 0
    for r in rows:
        if r.report_period != latest:
            continue
        if not r.cik:
            unmapped += 1
            continue
        t = by_cik.get(r.cik)
        if t is None:
            by_cik[r.cik] = HoldingTarget(r.cik, r.issuer_name, r.ticker, r.weight_bps, latest)
        else:
            t.weight_bps += r.weight_bps
            t.ticker = t.ticker or r.ticker
    targets = sorted(by_cik.values(), key=lambda t: (-t.weight_bps, t.cik))
    return (targets[:top] if top else targets), unmapped


class ProxyQueue:
    """대기열 JSON 파일 (runtime 폴더). 같은 접수번호는 한 번만 들어간다."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def items(self) -> list[QueueItem]:
        if not self.path.exists():
            return []
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        return [QueueItem(**{k: v for k, v in r.items() if k in _ITEM_FIELDS}) for r in raw]

    def seen(self) -> set[str]:
        return {i.accession_number for i in self.items()}

    def add(self, new: Iterable[QueueItem]) -> list[QueueItem]:
        with self._lock:
            items = self.items()
            seen = {i.accession_number for i in items}
            added = [i for i in new if i.accession_number not in seen]
            if added:
                self._write(items + added)
            return added

    def pending(self, limit: int | None = None) -> list[QueueItem]:
        """분석할 차례: '대기'만, 13F 비중 큰 순 → 접수일 순."""
        items = sorted(
            (i for i in self.items() if i.status == PENDING),
            key=lambda i: (-i.weight_bps, i.filing_date, i.accession_number),
        )
        return items[:limit] if limit is not None else items

    def update(self, accession_number: str, *, now: datetime | None = None, **changes) -> QueueItem:
        """한 항목의 상태·실행 기록·사유를 바꾼다. 없는 접수번호면 KeyError."""
        bad = set(changes) - {"status", "thread_id", "error"}
        if bad:
            raise ValueError(f"바꿀 수 없는 칸: {sorted(bad)}")
        with self._lock:
            items = self.items()
            for i, item in enumerate(items):
                if item.accession_number == accession_number:
                    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
                    items[i] = QueueItem(**{**asdict(item), **changes, "updated_at": stamp})
                    self._write(items)
                    return items[i]
        raise KeyError(accession_number)

    def reset_stale(
        self,
        *,
        retry_failed: bool = False,
        older_than: timedelta = STALE_AFTER,
        now: datetime | None = None,
    ) -> int:
        """`older_than`보다 오래 '분석 중'인 항목(과 원하면 '실패')을 '대기'로 되돌린다. 바꾼 수를 돌려준다."""
        cutoff = ((now or datetime.now(UTC)) - older_than).isoformat(timespec="seconds")
        with self._lock:
            items = self.items()
            changed = 0
            for i, item in enumerate(items):
                stale = item.status == RUNNING and (item.updated_at or "") <= cutoff
                if stale or (retry_failed and item.status == FAILED):
                    items[i] = QueueItem(**{**asdict(item), "status": PENDING, "error": None})
                    changed += 1
            if changed:
                self._write(items)
            return changed

    def _write(self, items: list[QueueItem]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([asdict(i) for i in items], ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.path)


class QueueLock:
    """대기열 분석은 한 번에 한 곳만 (cron 워커끼리, 워커와 화면 버튼 사이). 파일을 O_EXCL로 만든다.

    프로세스가 죽어 남은 잠금은 `stale_after`가 지나면 가져간다.
    """

    def __init__(self, path: Path, *, stale_after: timedelta = STALE_AFTER) -> None:
        self.path = path
        self.stale_after = stale_after

    def held(self) -> bool:
        if not self.path.exists():
            return False
        age = datetime.now(UTC).timestamp() - self.path.stat().st_mtime
        return age < self.stale_after.total_seconds()

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists() and not self.held():
            self.path.unlink(missing_ok=True)  # 오래된 잠금
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            return False
        with os.fdopen(fd, "w") as f:
            f.write(f"{os.getpid()} {datetime.now(UTC).isoformat(timespec='seconds')}")
        return True

    def release(self) -> None:
        self.path.unlink(missing_ok=True)


def scan_new_proxies(
    client: EdgarClient,
    targets: Iterable[HoldingTarget],
    queue: ProxyQueue,
    *,
    since: str,
    now: datetime | None = None,
) -> ScanResult:
    """대상 회사마다 `since` 이후 DEF 14A를 찾아 처음 보는 것만 대기열에 더한다.

    한 회사의 조회 실패는 errors에 남기고 다음 회사로 넘어간다.
    """
    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    seen = queue.seen()
    result = ScanResult()
    found: list[QueueItem] = []
    for t in targets:
        result.checked += 1
        try:
            company = list_filings(client, t.cik, forms=(FormType.DEF_14A,), since=since)
        except (EdgarError, OSError, ValueError, KeyError) as e:
            result.errors.append(f"{t.cik}: {e}")
            continue
        for f in sorted(company.filings, key=lambda f: f.filing_date):
            if f.accession_number in seen:
                continue
            seen.add(f.accession_number)
            found.append(
                QueueItem(
                    accession_number=f.accession_number,
                    cik=t.cik,
                    issuer_name=t.issuer_name,
                    ticker=t.ticker,
                    form_type=f.form_type.value,
                    filing_date=f.filing_date,
                    source_url=f.source_url,
                    weight_bps=round(t.weight_bps, 4),
                    report_period=t.report_period,
                    queued_at=stamp,
                )
            )
    result.added = queue.add(found)
    return result
