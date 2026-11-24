"""Block 1~3: 공시 감시 · 구조화 파싱 · 핵심 표·각주 추출 인터페이스.

Top-down 설계:
- 현재(Prototype 뼈대): SampleSecProvider로 기획서 데모용 JSON(A사·B사) 로드.
- 다음 단계(Phase 1): EdgarSecProvider로 교체
  - SEC EDGAR Fair Access(User-Agent, <= 10 req/s, 원문 캐시)
  - DEF 14A / DEFA14A / 8-K 5.07 / 13F / N-PX 수집
  - Inline XBRL 파싱 + 소형 LLM 표·각주 추출
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, parse_def14a
from kic_proxy_agent.ingest.edgar_client import EdgarClient
from kic_proxy_agent.ingest.edgar_filings import (
    additional_filings_after,
    download_filing,
    latest,
    list_filings,
)
from kic_proxy_agent.schemas import FilingMetadata, FormType, MeetingBundle

SAMPLES_DIR = Path(__file__).resolve().parents[3] / "data" / "samples"
DEFAULT_SAMPLE_PATH = SAMPLES_DIR / "sample_meeting_acorp.json"
SAMPLE_REGISTRY = {
    "sample": SAMPLES_DIR / "sample_meeting_acorp.json",
    "acorp": SAMPLES_DIR / "sample_meeting_acorp.json",
    "bcorp": SAMPLES_DIR / "sample_meeting_bcorp.json",
}


class SecIngestionProvider(Protocol):
    """Block 1~3 수집·파싱·추출 프로바이더 인터페이스."""

    def fetch_meeting(self, meeting_ref: str) -> MeetingBundle:
        """주총 식별자(CIK/파일경로 등)로부터 파싱 완료된 MeetingBundle 반환."""
        ...

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        """DEFA14A / 8-K 추가 공시 감지 시 재계획 대상 agenda_id 목록 반환."""
        ...


class SampleSecProvider:
    """프로토타입용 샘플 주총 로더 (기획서 A사 · 후속 B사 시나리오)."""

    def __init__(self, sample_path: Path | None = None) -> None:
        self.sample_path = sample_path or DEFAULT_SAMPLE_PATH

    def fetch_meeting(self, meeting_ref: str = "sample") -> MeetingBundle:
        if meeting_ref in SAMPLE_REGISTRY:
            path = (
                self.sample_path
                if meeting_ref == "sample" and self.sample_path != DEFAULT_SAMPLE_PATH
                else SAMPLE_REGISTRY[meeting_ref]
            )
        else:
            path = Path(meeting_ref)
        with path.open("r", encoding="utf-8") as f:
            raw = json.load(f)
        return MeetingBundle.model_validate(raw)

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        # 추후 DEFA14A 감시 스케줄러 연동 시 해당 안건 ID 반환
        return []


class EdgarSecProvider:
    """SEC EDGAR 실데이터 프로바이더 (이슈 #5: Block 1 수집까지).

    최신 DEF 14A를 찾아 원문을 캐시에 받고, 파서(#12)로 섹션·표·각주(documents)와
    원문에 적힌 주총일을 채운다. 안건(agendas)은 추출(#13·#14)이 채운다.
    원문에 없는 값은 만들지 않으므로 못 찾은 meeting_date 등은 비워 둔다.
    """

    def __init__(self, client: EdgarClient | None = None) -> None:
        self.client = client or EdgarClient()
        self._def14a_by_meeting: dict[str, FilingMetadata] = {}
        self._filings_by_meeting: dict[str, list[FilingMetadata]] = {}
        self.raw_documents: dict[str, bytes] = {}  # meeting_id -> DEF 14A 원문 (파서 입력)
        self.parsed_documents: dict[str, ParsedDef14A] = {}  # 표 행·열·XBRL 사실 (#13·#14 입력)

    def fetch_meeting(self, meeting_ref: str) -> MeetingBundle:
        """meeting_ref = CIK. 가장 최근 DEF 14A 기준으로 MeetingBundle을 만든다."""
        company = list_filings(self.client, meeting_ref)
        def14a = latest(company.filings, FormType.DEF_14A)
        if def14a is None:
            raise LookupError(f"CIK {company.cik}의 DEF 14A가 없습니다")
        def14a, body = download_filing(self.client, def14a)
        meeting_id = f"MTG-{company.cik}-{def14a.accession_number}"
        self._def14a_by_meeting[meeting_id] = def14a
        self._filings_by_meeting[meeting_id] = company.filings
        self.raw_documents[meeting_id] = body
        parsed = self.parsed_documents[meeting_id] = parse_def14a(body)
        return MeetingBundle(
            meeting_id=meeting_id,
            cik=company.cik,
            company_name=company.name,
            ticker=company.tickers[0] if company.tickers else "",
            meeting_date=parsed.meeting_date or "",
            filing_type=def14a.form_type.value,
            filing_url=def14a.source_url,
            filing_hash=def14a.sha256_hash or "",
            collected_at=datetime.now(UTC).isoformat(),
            documents=parsed.to_chunks(),
        )

    def find_additional_filings(self, meeting_id: str) -> list[FilingMetadata]:
        """DEF 14A 이후 나온 DEFA14A·8-K 목록 (원문도 캐시에 받아 둠)."""
        def14a = self._def14a_by_meeting.get(meeting_id)
        if def14a is None:
            return []
        # fetch_meeting에서 받은 목록을 재사용 (같은 실행 안에서 목록을 다시 받지 않음)
        filings = self._filings_by_meeting.get(meeting_id, [])
        return [
            download_filing(self.client, f)[0] for f in additional_filings_after(filings, def14a)
        ]

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        # 추가 공시 ↔ 안건 연결은 #26에서 구현. 지금은 재계획 대상 안건을 특정하지 않는다.
        return []
