"""실제 주총 1건 수집: 티커·CIK → EDGAR(또는 캐시) DEF 14A → MeetingBundle (#185).

`scripts/run_real_meeting.py`(CLI)와 앱 화면이 같이 쓴다. 그래프 실행은 호출하는 쪽이 한다.
원문에 없는 값은 만들지 않는다: 안건이나 주총일을 못 읽으면 사유와 함께 실패로 돌려준다.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import (
    OFFLINE_USER_AGENT,
    EdgarClient,
    cache_only_transport,
    recording_transport,
    urllib_transport,
)
from kic_proxy_agent.ingest.kic_context import load_kic_context
from kic_proxy_agent.ingest.security_map import load_ticker_ciks, normalize_ticker
from kic_proxy_agent.schemas import MeetingBundle
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider


class MeetingRunError(RuntimeError):
    """그래프를 끝까지 돌릴 수 없는 실데이터 상태 (원인 메시지 포함)."""


class FetchedProvider:
    """이미 받은 bundle을 그래프에 넘기는 SecIngestionProvider (같은 실행에서 재수집 없음)."""

    def __init__(self, provider: EdgarSecProvider, bundle: MeetingBundle) -> None:
        self.provider = provider
        self.bundle = bundle

    def fetch_meeting(self, meeting_ref: str) -> MeetingBundle:
        return self.bundle

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        return self.provider.check_additional_filings(meeting_id, self.bundle)


@dataclass
class FetchedMeeting:
    provider: EdgarSecProvider
    bundle: MeetingBundle
    warnings: list[str] = field(default_factory=list)


def make_client(
    cache_dir: Path, *, offline: bool, transport: Callable | None = None
) -> EdgarClient:
    """offline이면 캐시만 읽고, 아니면 받은 응답(submissions 포함)을 캐시에 남긴다."""
    if offline:
        return EdgarClient(
            user_agent=OFFLINE_USER_AGENT,
            cache_dir=cache_dir,
            transport=cache_only_transport(cache_dir),
        )
    return EdgarClient(
        cache_dir=cache_dir,
        transport=recording_transport(cache_dir, transport or urllib_transport),
    )


def resolve_cik(client: EdgarClient, *, cik: str | None, ticker: str | None) -> str:
    if cik:
        return str(int(cik))
    t = normalize_ticker(ticker or "")
    ciks = load_ticker_ciks(client)
    if t not in ciks:
        raise MeetingRunError(f"ticker {t}의 CIK를 company_tickers.json에서 찾지 못함")
    return ciks[t]


def fetch_real_meeting(
    query: str,
    *,
    cache_dir: Path,
    offline: bool,
    year: int | None = None,
    accession: str | None = None,
    kic_dir: Path | None = None,
) -> FetchedMeeting:
    """`query`는 티커(AAPL) 또는 숫자 CIK. 안건·주총일이 없으면 MeetingRunError.

    `kic_dir`를 주면 KIC 보유 비중·작년 투표·작년 지지율을 사전 Tier와 조사에 쓴다 (#16).
    """
    q = query.strip()
    if not q:
        raise MeetingRunError("티커나 CIK를 입력해 주세요")
    client = make_client(cache_dir, offline=offline)
    cik = resolve_cik(client, cik=q if q.isdigit() else None, ticker=None if q.isdigit() else q)
    provider = EdgarSecProvider(client, **load_kic_context(kic_dir).provider_kwargs())
    bundle = provider.fetch_meeting(cik, year=year, accession=accession)
    warnings = list(provider.agenda_warnings.get(bundle.meeting_id, []))
    report = provider.pretier_reports.get(bundle.meeting_id)
    if report is not None:
        warnings += report.warnings
    if not bundle.agendas:
        raise MeetingRunError(f"{bundle.meeting_id}: DEF 14A에서 안건을 만들지 못함 {warnings}")
    if not bundle.meeting_date:
        # Block 13이 meeting_date[:4]로 선례 연도를 만든다 (#53). 접수일로 대신하지 않는다.
        raise MeetingRunError(
            f"{bundle.meeting_id}: 원문에서 주총일을 찾지 못해 Block 13 선례 연도를 정할 수 없음 (#53)"
        )
    return FetchedMeeting(provider=provider, bundle=bundle, warnings=warnings)
