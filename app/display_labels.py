"""화면에 보이는 내부 이름·시각을 한국어로 (#35). 저장값은 그대로 두고 보여 줄 때만 바꾼다.

- 감사 로그의 단계(block)·이벤트(event): 코드가 남기는 영어 이름 → 짧은 한국어. 모르는 이름은 그대로.
- 근거 위치: 코드가 만든 합성 구역 이름만 한국어로, SEC 원문 제목은 그대로. 쪽 번호가 0·없음이면 숨긴다.
- 시각: 저장은 UTC ISO, 화면은 한국 시간(KST).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import quote

KST = timezone(timedelta(hours=9), "KST")

AUDIT_STAGE = {
    "Block 1 (Additional Filing Signal)": "블록 1 추가 공시",
    "Block 1-4 (Ingest & Quality Gate)": "블록 1-4 수집·품질 점검",
    "Block 5 (Pre-Tier)": "블록 5 사전 분류",
    "Block 6 (Planner)": "블록 6 조사 계획",
    "Block 6-7 (Human Question)": "블록 6-7 담당자 질문",
    "Block 7 (Investigator)": "블록 7 조사",
    "Block 8 (Drafter)": "블록 8 초안",
    "Block 9 (Auditor)": "블록 9 감사",
    "Block 9 (Recalculate)": "블록 9 재계산",
    "Block 10 (Finalize Tier)": "블록 10 Tier 확정",
    "Block 11 (Synthesis)": "블록 11 종합",
    "Block 12 (Human Approval)": "블록 12 담당자 결정",
    "Block 13 (Deliverable)": "블록 13 산출물",
}

AUDIT_EVENT = {
    "ingested": "공시 수집",
    "pre_classified": "사전 분류",
    "planned": "조사 계획",
    "investigated": "근거 조사",
    "question_answered": "담당자 답변",
    "drafted": "초안 작성",
    "recalculated": "수치 재계산",
    "audited": "감사 완료",
    "tier_finalized": "최종 Tier 확정",
    "synthesis_checked": "주총 단위 점검",
    "additional_filing_replan": "추가 공시로 재조사",
    "approve": "승인",
    "override": "변경 승인",
    "request_reinvestigation": "재조사 요청",
    "deliverable_generated": "산출물 생성",
    "adopt": "저장된 분석 불러옴",
}


def audit_stage(block: str) -> str:
    return AUDIT_STAGE.get(block, block)


def audit_event(event: str) -> str:
    return AUDIT_EVENT.get(event, event)


# 코드가 만든 구역 이름 (ingest/fact_evidence.py, additional_filings.py, director_extract.py)
_SECTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"^Pay Versus Performance \(Inline XBRL ecd tags in this DEF 14A\)$"),
        "보수·성과 비교표(XBRL)",
    ),
    (
        re.compile(r"^8-K Item 5\.07 prior Say-on-Pay result \((.+)\)$"),
        r"8-K 5.07 작년 Say-on-Pay 결과 (\1)",
    ),
    (re.compile(r"^8-K Item 5\.07 prior Say-on-Pay result$"), "8-K 5.07 작년 Say-on-Pay 결과"),
    (re.compile(r"^(DEFA14A|DEF 14A|8-K) (\S+) \(https?://[^)]*\)$"), r"추가 공시 \1 \2"),
    (re.compile(r"^ix:hidden$"), "XBRL 숨김 값"),
    (re.compile(r"^(.*?)\s*\[image:[^\]]*\]$"), r"\1 (이미지)"),
)


def section_label(section: str | None) -> str:
    text = (section or "").strip()
    for pattern, label in _SECTIONS:
        if pattern.match(text):
            return pattern.sub(label, text).strip()
    return text


def location_label(loc: dict) -> str:
    """'문서 ID · 구역 p.12'. 쪽 번호가 0·없음이면 빼고, 합성 구역 이름은 한국어로."""
    parts = [str(loc.get("doc_id") or ""), section_label(loc.get("section"))]
    label = " · ".join(p for p in parts if p)
    page = loc.get("page")
    return f"{label} p.{page}" if page not in (None, 0, "0", "") else label


LINK_CHARS = 30
FRAGMENT_WORDS = 6


def text_fragment(snippet: str | None) -> str:
    """발췌 앞 6낱말로 만든 '#:~:text=' 조각 (브라우저가 그 문장으로 이동해 표시한다). 낱말이 없으면 ''."""
    words = [w for w in re.split(r"[\s\u200b\u00a0|]+", snippet or "") if re.search(r"\w", w)]
    if not words:
        return ""
    # '-'·'&'·','는 조각 문법 기호라 따로 인코딩한다
    return ":~:text=" + quote(" ".join(words[:FRAGMENT_WORDS]), safe="").replace("-", "%2D")


def citation_link(loc: dict) -> tuple[str, str | None]:
    """인용 링크 (글자, 주소). 글자는 원문 ID 대신 짧은 구역 이름, 주소에는 발췌 문장으로 가는 조각을 붙인다.

    원문 ID는 링크 풍선 도움말로 남긴다 (화면 쪽에서). 구역이 없으면 원문 ID를 그대로 쓴다.
    """
    name = section_label(loc.get("section")) or str(loc.get("doc_id") or "")
    if len(name) > LINK_CHARS:
        name = name[:LINK_CHARS].rstrip() + "…"
    page = loc.get("page")
    if page not in (None, 0, "0", ""):
        name = f"{name} p.{page}"
    url = loc.get("url") or None
    frag = text_fragment(loc.get("snippet"))
    if url and frag:
        url += frag if "#" in url else "#" + frag
    return name, url


def kst(value: str | datetime | None) -> str:
    """UTC 시각(ISO 문자열·datetime) → 한국 시간 '2026-12-18 18:57'. 시간대가 없으면 UTC로 본다."""
    if value is None or value == "":
        return ""
    try:
        at = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    except ValueError:
        return ""
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return at.astimezone(KST).strftime("%Y-%m-%d %H:%M")


def kst_date(value: datetime):
    """오늘인지 비교할 한국 날짜."""
    at = value if value.tzinfo else value.replace(tzinfo=UTC)
    return at.astimezone(KST).date()
