"""담당자 흐름 보조 (#35 사용성 점검): 목록 정렬, 결재 요약 미리보기, 화면 문구.

화면(streamlit_app.py)과 떼어 둔 순수 함수라 테스트하기 쉽고, 저장값·Tier 판단은 건드리지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date

from kic_proxy_agent.engine.approval import render_meeting_summary_md
from kic_proxy_agent.schemas import HumanAction, HumanDecision

SORT_OPTIONS = {
    "date": "주총일 가까운 순",
    "tier1": "직접 검토 많은 순",
    "weight": "13F 비중 순",
}

PREVIEW_HEAD = (
    "> **미리보기 — 아직 결재용 아님.** 저장하지 않은 안건은 '미저장(AI 초안)'으로 표시한 "
    "AI 초안 값입니다. 모든 안건을 저장해야 결재 요약과 투표 지시 파일이 만들어집니다."
)
UNSAVED_MARK = "미저장(AI 초안)"

# 감사 로그에서 결정을 바꾸지 않는 '열람' 이벤트 (기본으로 숨긴다)
VIEW_EVENTS = frozenset({"adopt"})

NO_REASON_TITLE = "사유 없음 — 선례로 쓰지 않는 참고 기록"


def _day(text: str | None) -> date | None:
    try:
        return date.fromisoformat((text or "")[:10])
    except ValueError:
        return None


def sort_inbox(records: Iterable, mode: str, today: date) -> list:
    """처리할 주총 정렬. 들어온 순서(Tier 1 건수 → 13F 비중)를 같은 값 안의 순서로 지킨다.

    date: 다가오는 주총(가까운 날부터) → 지난 주총(최근부터) → 주총일 모름.
    """
    items = list(records)
    if mode == "weight":
        return sorted(items, key=lambda r: -(r.holding_weight_bps or 0.0))
    if mode != "date":
        return items

    def key(r):
        day = _day(r.meeting_date)
        if day is None:
            return (2, 0)
        return (0, day.toordinal()) if day >= today else (1, -day.toordinal())

    return sorted(items, key=key)


def preview_summary_md(state: Mapping, *, rules_version: str | None = None) -> str:
    """승인이 끝나기 전 결재 요약 미리보기. 저장한 결정 + 저장 안 한 안건은 AI 초안 (표시함)."""
    results = state["agenda_results"]
    saved = state.get("human_decisions") or {}
    unsaved = {aid for aid in results if aid not in saved}
    decisions = {
        aid: saved.get(aid)
        or HumanDecision(agenda_id=aid, reviewer="-", action=HumanAction.APPROVE)
        for aid in results
    }
    body = render_meeting_summary_md(
        state["meeting"],
        results,
        decisions,
        synthesis=state.get("synthesis"),
        rules_version=rules_version,
        unsaved=unsaved,
    )
    return f"{PREVIEW_HEAD}\n\n{body}"


def reason_placeholder(summary: str, limit: int = 80) -> str:
    """사유 칸 안내 글: AI 핵심 판단의 첫 문장 (값으로 채우지 않는다)."""
    text = re.sub(r"\s+", " ", summary or "").strip()
    first = re.split(r"(?<=[.!?。])\s+", text, maxsplit=1)[0].strip()
    if not first:
        return ""
    if len(first) > limit:
        first = first[:limit].rstrip() + "…"
    return f"AI 판단 참고: {first}"


def checked_options_line(options: Mapping[str, bool], ai_suggested: Iterable[str] = ()) -> str:
    """'추가 옵션' 안에서 켜진 항목을 저장 단추 위에 한 줄로 (숨은 체크를 모르고 저장하지 않게)."""
    ai = set(ai_suggested)
    names = [f"{n} (AI 제안)" if n in ai else n for n, on in options.items() if on]
    return f"☑ {', '.join(names)} — 추가 옵션에서 바꿀 수 있습니다" if names else ""


def hide_view_events(entries: Iterable, include_views: bool) -> list:
    return [e for e in entries if include_views or e.event not in VIEW_EVENTS]
