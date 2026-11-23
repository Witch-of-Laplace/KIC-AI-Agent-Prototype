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
from pathlib import Path
from typing import Protocol

from kic_proxy_agent.schemas import MeetingBundle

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
