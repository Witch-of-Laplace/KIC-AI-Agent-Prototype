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
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import EdgarClient, EdgarError
from kic_proxy_agent.ingest.edgar_filings import list_filings
from kic_proxy_agent.schemas import FormType, HoldingRecord

QUEUE_FILE = "proxy_queue.json"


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
    status: str = "대기"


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
        return [QueueItem(**r) for r in raw]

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

    def _write(self, items: list[QueueItem]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([asdict(i) for i in items], ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.path)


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
