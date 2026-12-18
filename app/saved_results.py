"""미리 분석해 저장한 실제 주총 (#260). Mock LLM 결과는 source로 걸러 목록에 올리지 않는다."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from demo_cache import BUNDLED_CACHE_DIR, DemoCacheError, cache_dir, list_caches, load_cache

from kic_proxy_agent.db.runs import RunRecord

REAL_SOURCE = "real-offline-real-llm"


@dataclass(frozen=True)
class SavedMeeting:
    path: Path
    record: RunRecord  # 목록 줄을 그리는 요약 (아직 실행은 아니다)


def is_stale_adoption(run: RunRecord, saved: list[SavedMeeting]) -> bool:
    """예전 번들을 열어만 두고(결정 0건) 그 뒤 번들이 새로 바뀐 실행인가.

    이런 실행은 목록·열기에서 건너뛰어 새 번들을 보인다 (담당자가 결정한 실행은 그대로 둔다).
    """
    if run.source != "saved" or run.decided:
        return False
    return any(
        s.record.meeting_id == run.meeting_id and s.record.started_at > run.started_at
        for s in saved
    )


def saved_meetings() -> list[SavedMeeting]:
    """지정 폴더와 배포 번들의 실제 LLM 결과. 같은 주총은 나중에 저장한 것 하나."""
    found: dict[str, tuple[str, SavedMeeting]] = {}
    for directory in dict.fromkeys((cache_dir(), BUNDLED_CACHE_DIR)):
        for path in list_caches(directory):
            try:
                state, meta = load_cache(path)
            except (DemoCacheError, OSError, ValueError):
                continue  # 깨진 파일 하나가 목록 전체를 막지 않게
            if meta["source"] != REAL_SOURCE or not state.get("synthesis"):
                continue
            meeting, at = state["meeting"], str(meta["saved_at"] or "")
            record = RunRecord(
                thread_id=f"saved:{path.name}",
                meeting_ref=meeting.ticker or meeting.cik,
                run_seq=0,
                source="saved",
                llm="real",
            ).with_state({**state, "human_decisions": {}, "deliverable": None})
            if at:
                record = record.model_copy(update={"started_at": datetime.fromisoformat(at)})
            if meeting.meeting_id not in found or at > found[meeting.meeting_id][0]:
                found[meeting.meeting_id] = (at, SavedMeeting(path, record))
    return [saved for _, saved in found.values()]
