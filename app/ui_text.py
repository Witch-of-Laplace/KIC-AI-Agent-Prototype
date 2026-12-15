"""승인 화면(블록 12)의 정렬·표시 문구 도우미 (#206). Streamlit 없이 테스트한다.

값은 결과에 있는 것만 옮긴다. 원문·데이터에 없는 숫자나 기준선은 만들지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from kic_proxy_agent.schemas import AgendaAnalysisResult

_PN = re.compile(r"^\s*(\d+)\s*([A-Za-z]*)")


def proposal_key(proposal_number: str) -> tuple[int, int, str, str]:
    """안건 번호 정렬 키: 1A → 1B → 2 → … → 9 → 10 (문자열 정렬이면 10이 2 앞에 온다).

    숫자로 시작하지 않는 번호는 숫자 번호 뒤에 원래 글자 순서로 둔다.
    """
    m = _PN.match(str(proposal_number))
    if not m:
        return (1, 0, "", str(proposal_number))
    return (0, int(m.group(1)), m.group(2).upper(), str(proposal_number))


def order_results(results: Iterable[AgendaAnalysisResult]) -> list[AgendaAnalysisResult]:
    """안건 번호 순서. 번호가 같으면 안건 ID 순."""
    return sorted(
        results, key=lambda r: (proposal_key(r.agenda.proposal_number), r.agenda.agenda_id)
    )


def anchor_id(agenda_id: str) -> str:
    """빠른 이동용 HTML id (영문·숫자·하이픈만)."""
    return "agenda-" + re.sub(r"[^a-z0-9-]+", "-", agenda_id.lower()).strip("-")


VIEW_FILTERS = ("all", "1", "2", "3", "unsaved")
VIEW_LABEL = {
    "all": "전체",
    "1": "Tier 1만",
    "2": "Tier 2만",
    "3": "Tier 3만",
    "unsaved": "미저장만",
}


def visible(res: AgendaAnalysisResult, view: str, saved: bool) -> bool:
    """상단 필터: 전체 / Tier n만 / 미저장만."""
    if view == "unsaved":
        return not saved
    if view in ("1", "2", "3"):
        return int(res.final_tier) == int(view)
    return True
