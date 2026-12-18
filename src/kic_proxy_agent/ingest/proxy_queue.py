"""대상 주총 자동 수집 (#186): KIC 13F 보유 종목의 새 DEF 14A를 찾아 분석 대기열에 넣는다.

SEC는 "보유 종목에 새 위임장이 올라왔다"는 알림을 주지 않으므로, 보유 회사마다 공시 목록(submissions)을
조회해 처음 보는 DEF 14A만 대기열 파일에 더한다. 대기열 키는 EDGAR 접수번호(accession number)다:
공시마다 하나뿐이고, 원문을 내려받지 않고도 알 수 있다 (원문 sha256은 분석할 때 MeetingBundle에 남는다).

실제 운영에서 대행사·Broadridge 주총 피드를 받게 되면 `scan_new_proxies`의 조회 부분만 바꾸면 된다.
투표를 제출하지 않는다. 대기열은 사람이 분석을 시작할 목록일 뿐이다.
"""

from __future__ import annotations

import csv
import json
import os
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

from kic_proxy_agent.ingest.edgar_client import EdgarClient, EdgarError
from kic_proxy_agent.ingest.edgar_filings import list_filings
from kic_proxy_agent.schemas import FormType, HoldingRecord, NpxVoteRecord, normalize_cik

QUEUE_FILE = "proxy_queue.json"
# 대기 → 분석 중 → 분석 완료 / 실패 (#207). 분석 중에 프로세스가 죽으면 '분석 중'으로 남으므로
# reset_stale()로 오래된 것만 다시 '대기'로 돌린다 (다른 프로세스가 지금 분석 중인 건은 건드리지 않게).
STALE_AFTER = timedelta(hours=6)
LOCK_FILE = "proxy_queue.lock"
LOCK_STALE_AFTER = timedelta(hours=1)  # 건마다 refresh()하므로 이보다 오래되면 죽은 프로세스다
PENDING, RUNNING, DONE, FAILED = "대기", "분석 중", "분석 완료", "실패"


@dataclass
class HoldingTarget:
    """조회 대상 회사 1곳 (최신 13F 분기, 같은 CIK의 여러 종목은 비중 합산)."""

    cik: str
    issuer_name: str
    ticker: str | None
    weight_bps: float
    report_period: str
    source: str = "13F"  # 조회 대상이 된 근거: 13F / 13F 이전 분기 / N-PX {연도} 투표 / 외부 목록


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
    target_source: str = "13F"  # HoldingTarget.source (예전 대기열 파일은 13F)
    filing_hash: str | None = None  # 처음 분석한 원문 sha256 (다시 분석할 때 대조)
    duplicate_of: str | None = None  # 같은 원문을 이미 분석한 접수번호 (다시 분석하지 않음)


_ITEM_FIELDS = {f.name for f in fields(QueueItem)}


@dataclass
class ScanResult:
    added: list[QueueItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # "cik: 사유" — 회사 단위 실패
    checked: int = 0


def _quarter_index(period: str) -> int:
    """'YYYY-MM-DD' 13F 기준일 → 분기 번호 (연도*4 + 분기)."""
    year, month = int(period[:4]), int(period[5:7])
    return year * 4 + (month - 1) // 3


def holding_targets(
    holdings: Iterable[HoldingRecord], *, top: int | None = None, lookback_quarters: int = 1
) -> tuple[list[HoldingTarget], int]:
    """최근 `lookback_quarters`개 13F 분기 보유 종목을 회사(CIK) 단위로 묶어 비중 큰 순으로.

    회사마다 가장 최근에 보유한 분기의 비중(같은 분기 여러 종목은 합산)과 그 기준일을 쓴다.
    13F는 분기 말 하루의 목록이라 분기 중에 사고판 종목은 빠지므로, 이전 분기 보유분도 대상에 넣는다.
    CIK 미연결 행 수(최신 분기)를 함께 돌려준다.
    """
    rows = list(holdings)
    if not rows:
        return [], 0
    latest = max(r.report_period for r in rows)
    # 파일이 빠진 분기가 있어도 기간으로 자른다 (최신 분기 포함 lookback_quarters개 분기)
    periods = sorted(
        {
            r.report_period
            for r in rows
            if _quarter_index(latest) - _quarter_index(r.report_period) < max(1, lookback_quarters)
        },
        reverse=True,
    )
    by_cik: dict[str, HoldingTarget] = {}
    unmapped = 0
    for period in periods:  # 최근 분기부터: 먼저 잡힌 분기의 비중을 쓴다
        source = "13F" if period == latest else "13F 이전 분기"
        for r in rows:
            if r.report_period != period:
                continue
            if not r.cik:
                unmapped += period == latest
                continue
            t = by_cik.get(r.cik)
            if t is None:
                by_cik[r.cik] = HoldingTarget(
                    r.cik, r.issuer_name, r.ticker, r.weight_bps, period, source
                )
            elif t.report_period == period:
                t.weight_bps += r.weight_bps
                t.ticker = t.ticker or r.ticker
    targets = sorted(by_cik.values(), key=lambda t: (-t.weight_bps, t.cik))
    return (targets[:top] if top else targets), unmapped


def npx_targets(records: Iterable[NpxVoteRecord]) -> list[HoldingTarget]:
    """KIC N-PX 투표 기록의 회사 (13F에 없어도 KIC가 의결권을 행사한 곳).

    CIK가 있는 회사만 (EDGAR 조회 키). 해외 CUSIP이어도 미국 상장 해외 법인(ACN·AON 등)은 DEF 14A를 내고,
    20-F 회사는 DEF 14A 조회 결과가 비어 대기열에 들어가지 않는다.
    같은 회사는 가장 최근 N-PX 연도로 한 번만 넣는다. 13F 비중이 없으므로 비중은 0이다.
    """
    by_cik: dict[str, HoldingTarget] = {}
    for r in sorted(records, key=lambda r: -r.filing_year):
        if not r.cik or r.cik in by_cik:
            continue
        by_cik[r.cik] = HoldingTarget(
            r.cik, r.issuer_name, None, 0.0, "", f"N-PX {r.filing_year} 투표"
        )
    return sorted(by_cik.values(), key=lambda t: t.cik)


def load_target_list(path: Path) -> list[HoldingTarget]:
    """외부 주총 일정 목록 CSV(수탁은행·의결권 플랫폼 피드 등)를 조회 대상으로 읽는다.

    열: cik(필수), issuer_name, ticker. CIK가 빈 행은 조회할 수 없어 건너뛴다.
    """
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if "cik" not in (reader.fieldnames or []):
            raise ValueError(f"외부 목록에 cik 열이 없습니다: {path}")
        out: list[HoldingTarget] = []
        for row in reader:
            raw = (row.get("cik") or "").strip()
            if not raw:
                continue
            name = (row.get("issuer_name") or "").strip()
            out.append(
                HoldingTarget(
                    normalize_cik(raw),
                    name or raw,
                    (row.get("ticker") or "").strip() or None,
                    0.0,
                    "",
                    "외부 목록",
                )
            )
    return out


def merge_targets(*groups: Iterable[HoldingTarget]) -> list[HoldingTarget]:
    """여러 근거의 조회 대상을 CIK 하나에 한 번만 (앞 근거 우선), 13F 비중 큰 순으로 합친다.

    비중 상위 N곳 제한은 13F 쪽(holding_targets top)에만 건다: N-PX·외부 목록은 비중이 0이라
    합친 뒤 자르면 항상 잘려 나간다.
    """
    by_cik: dict[str, HoldingTarget] = {}
    for group in groups:
        for t in group:
            by_cik.setdefault(t.cik, t)
    return sorted(by_cik.values(), key=lambda t: (-t.weight_bps, t.cik))


class SourceChangedError(RuntimeError):
    """같은 접수번호의 원문 지문이 처음 분석했을 때와 다르다."""


def check_source(
    items: Iterable[QueueItem], accession_number: str, filing_hash: str
) -> QueueItem | None:
    """분석 전에 원문 지문을 대조한다.

    - 이 접수번호를 전에 분석했는데 지문이 다르면 SourceChangedError (승인한 원문과 달라짐).
    - 같은 회사의 다른 접수번호가 같은 원문으로 이미 분석을 마쳤으면 그 항목을 돌려준다 (중복 접수).
    - 아니면 None (분석 진행).
    """
    items = list(items)
    me = next((i for i in items if i.accession_number == accession_number), None)
    if me is not None and me.filing_hash and me.filing_hash != filing_hash:
        raise SourceChangedError(
            f"원문이 바뀌었습니다: 처음 분석 {me.filing_hash[:12]}… ≠ 지금 {filing_hash[:12]}… "
            f"({accession_number}) — 원문을 확인했으면 "
            f"`queue_worker.py --accept-new-source {accession_number}`로 다시 분석"
        )
    cik = me.cik.lstrip("0") if me else ""
    if not cik or not filing_hash:
        return None
    for other in items:
        if (
            other.accession_number != accession_number
            and other.status == DONE
            and other.thread_id
            and other.filing_hash == filing_hash
            and other.duplicate_of is None
            and other.cik.lstrip("0") == cik
        ):
            return other
    return None


class ProxyQueue:
    """대기열 JSON 파일 (runtime 폴더). 같은 접수번호는 한 번만 들어간다."""

    _locks: ClassVar[dict[Path, threading.RLock]] = {}
    _locks_guard = threading.Lock()

    def __init__(self, path: Path) -> None:
        self.path = path
        # 읽기도 잠근다: Windows는 읽는 중인 파일을 os.replace하지 못한다.
        # 같은 파일을 여는 객체끼리 잠금을 나눈다 (화면의 여러 버튼이 따로 만들어도 쓰기가 섞이지 않게).
        with ProxyQueue._locks_guard:
            self._lock = ProxyQueue._locks.setdefault(path.resolve(), threading.RLock())

    def items(self) -> list[QueueItem]:
        with self._lock:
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
        bad = set(changes) - {"status", "thread_id", "error", "filing_hash", "duplicate_of"}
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

    def record_direct_run(
        self,
        *,
        cik: str,
        meeting_id: str,
        filing_hash: str | None,
        thread_id: str,
        now: datetime | None = None,
    ) -> list[QueueItem]:
        """대기열 밖(티커로 바로 분석)에서 끝난 분석을 같은 공시의 대기열 항목에 '분석 완료'로 적는다.

        같은 공시로 보는 경우만: 접수번호가 같거나(meeting_id 끝), 같은 회사(CIK)에 원문 지문이 같다.
        티커 분석은 더 새 공시를 읽었을 수 있으므로 회사만 같다고 맞추지 않는다.
        '대기'·'실패'만 바꾼다 ('분석 중'은 그 실행이, '분석 완료'는 이미 기록이 있다). 바꾼 항목을 돌려준다.
        """
        cik = cik.lstrip("0")
        stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
        with self._lock:
            items = self.items()
            changed: list[QueueItem] = []
            for n, item in enumerate(items):
                if item.status not in (PENDING, FAILED):
                    continue
                same_filing = meeting_id.endswith(item.accession_number)
                same_source = bool(
                    filing_hash and item.filing_hash == filing_hash and item.cik.lstrip("0") == cik
                )
                if not (same_filing or same_source):
                    continue
                if item.filing_hash and item.filing_hash != filing_hash:
                    continue  # 원문이 바뀌었거나 확인 못 함: 사람 확인(check_source)을 건너뛰지 않는다
                items[n] = QueueItem(
                    **{
                        **asdict(item),
                        "status": DONE,
                        "thread_id": thread_id,
                        "error": None,
                        "filing_hash": item.filing_hash or filing_hash,
                        "updated_at": stamp,
                    }
                )
                changed.append(items[n])
            if changed:
                self._write(items)
            return changed

    def mark_analyzed(self, runs: Iterable) -> list[QueueItem]:
        """실행 기록(RunStore.list_runs)에 분석을 마친 공시가 있으면 '대기' 항목을 '분석 완료'로 적는다.

        서버를 다시 켜면 대기열 파일이 지워져 같은 공시가 '대기'로 다시 들어오므로, DB에 남은 실행 기록으로
        다시 분석하지 않게 한다. 접수번호가 meeting_id 끝과 같고, 실패하지 않고 안건까지 만든 실행만 센다.
        시각은 그 실행을 시작한 때로 적는다: 오늘 이미 쓴 자동 분석 한도가 다시 켜도 그대로 남는다.
        """
        done: dict[
            str, tuple[str, str]
        ] = {}  # 접수번호 끝 → (thread_id, 시작 시각), 최근 실행 우선
        for r in sorted(runs, key=lambda r: r.started_at):
            if r.error or not r.agenda_total or not r.meeting_id:
                continue
            done[r.meeting_id] = (r.thread_id, r.started_at.isoformat(timespec="seconds"))
        if not done:
            return []
        with self._lock:
            items = self.items()
            changed: list[QueueItem] = []
            for n, item in enumerate(items):
                if item.status != PENDING:
                    continue
                hit = next(
                    (v for mid, v in done.items() if mid.endswith(item.accession_number)), None
                )
                if hit is None:
                    continue
                items[n] = QueueItem(
                    **{**asdict(item), "status": DONE, "thread_id": hit[0], "updated_at": hit[1]}
                )
                changed.append(items[n])
            if changed:
                self._write(items)
            return changed

    def accept_new_source(self, accession_number: str) -> QueueItem:
        """담당자가 바뀐 원문을 확인했다: 처음 지문을 지우고 다시 '대기'로 (다음 분석의 지문을 새로 기록)."""
        return self.update(accession_number, status=PENDING, error=None, filing_hash=None)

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

    def __init__(self, path: Path, *, stale_after: timedelta = LOCK_STALE_AFTER) -> None:
        self.path = path
        self.stale_after = stale_after
        self._token = uuid.uuid4().hex  # 내가 잡은 잠금만 풀고 갱신한다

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
            f.write(
                f"{os.getpid()} {datetime.now(UTC).isoformat(timespec='seconds')} {self._token}"
            )
        return True

    def _mine(self) -> bool:
        try:
            return self.path.read_text(encoding="utf-8").endswith(self._token)
        except OSError:
            return False

    def refresh(self) -> None:
        """아직 돌고 있음을 알린다 (오래 걸려도 다른 곳이 가져가지 않게)."""
        if self._mine():
            os.utime(self.path)

    def release(self) -> None:
        if self._mine():
            self.path.unlink(missing_ok=True)


def _counted(rows: Iterable, on_checked: Callable[[int], None] | None) -> Iterator:
    for n, row in enumerate(rows, 1):
        if on_checked is not None:
            on_checked(n)
        yield row


def scan_new_proxies(
    client: EdgarClient,
    targets: Iterable[HoldingTarget],
    queue: ProxyQueue,
    *,
    since: str,
    now: datetime | None = None,
    workers: int = 1,
    on_checked: Callable[[int], None] | None = None,
) -> ScanResult:
    """대상 회사마다 `since` 이후 DEF 14A를 찾아 처음 보는 것만 대기열에 더한다.

    한 회사의 조회 실패는 errors에 남기고 다음 회사로 넘어간다. `workers`곳씩 동시에 조회한다
    (초당 요청 한도는 client가 지킨다). `on_checked`에는 지금까지 조회한 회사 수를 준다.
    """
    stamp = (now or datetime.now(UTC)).isoformat(timespec="seconds")
    seen = queue.seen()
    result = ScanResult()
    found: list[QueueItem] = []

    def look_up(t: HoldingTarget):
        try:
            return t, list_filings(client, t.cik, forms=(FormType.DEF_14A,), since=since), None
        except (EdgarError, OSError, ValueError, KeyError) as e:
            return t, None, e

    with ThreadPoolExecutor(max_workers=workers) as pool:
        looked_up = list(_counted(pool.map(look_up, targets), on_checked))
    for t, company, error in looked_up:
        result.checked += 1
        if company is None:
            result.errors.append(f"{t.cik}: {error}")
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
                    target_source=t.source,
                )
            )
    result.added = queue.add(found)
    return result
