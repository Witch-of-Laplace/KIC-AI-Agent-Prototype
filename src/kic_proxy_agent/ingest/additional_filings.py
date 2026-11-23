"""추가 공시(DEFA14A·8-K) → 재계획 대상 안건 연결 (Block 1 재계획 신호 · 이슈 #26).

결정적 규칙만 쓴다 (LLM 없음). 신호:
1. "Proposal N" / "Proposal No. N" / "Item N" 언급 ↔ agenda.proposal_number
   ("Proposal 1"은 1A·1B처럼 번호가 같은 하위 안건 전체에 걸린다. 8-K의 "Item 5.07"은 제외)
2. 안건 유형 키워드 (say-on-pay·executive compensation → SAY_ON_PAY 등)
3. 안건 제목의 영문 고유명사 (이사 후보 이름·감사인 이름) 언급
위임장 관련 공시인데 아무것도 안 맞으면 전체 안건을 보수적으로 재계획하고,
위임장과 무관한 8-K면 빈 목록을 돌려준다.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

from kic_proxy_agent.schemas import (
    AdditionalFilingEvent,
    AgendaItem,
    AgendaType,
    DocumentChunk,
    FilingMetadata,
    FormType,
    MeetingBundle,
)

CONSERVATIVE_REASON = "안건 특정 실패 — 보수적으로 전체 재계획"
UNRELATED_REASON = "위임장·주총 관련 내용 없음 — 재계획 대상 아님"

# 위임장·주총·보수·이사·투표 관련 여부 (8-K 필터)
_PROXY_RE = re.compile(
    r"proxy|annual meeting|special meeting|(?:stock|share)holders'? meeting|\bvot(?:e|es|ing)\b"
    r"|compensation|executive officer|\bdirectors?\b|nominee|item\s*5\.07|say[- ]on[- ]pay|ratif",
    re.IGNORECASE,
)
# "Proposal 2", "Proposal No. 1A", "Item 3" — 뒤에 ".02"가 붙은 8-K Item 번호는 제외
_NUMBER_RE = re.compile(
    r"\b(?:proposals?|items?)\s*(?:no\.?|number|#)?\s*(\d+)([A-Za-z])?(?![.\d]*\.\d)\b",
    re.IGNORECASE,
)
_TYPE_KEYWORDS: dict[AgendaType, tuple[str, ...]] = {
    AgendaType.SAY_ON_PAY: (
        "say-on-pay",
        "say on pay",
        "executive compensation",
        "named executive officer",
    ),
    AgendaType.DIRECTOR_ELECTION: ("election of directors", "director nominees"),
    AgendaType.AUDITOR_RATIFICATION: (
        "independent registered public accounting firm",
        "ratification of the appointment",
        "ratify the appointment",
    ),
    AgendaType.SHAREHOLDER_PROPOSAL: ("shareholder proposal", "stockholder proposal"),
    AgendaType.CHARTER_AMENDMENT: ("certificate of incorporation", "amendment to the charter"),
}
# 제목 속 영문 고유명사 (예: "Jane Doe", "Deloitte & Touche LLP")
_NAME_RE = re.compile(r"[A-Z][A-Za-z.'\-]*(?:\s+&?\s*[A-Z][A-Za-z.'\-]*)*")
_NAME_SUFFIXES = (" LLP", " LLC", " Inc.", " Inc")
_MIN_NAME_LEN = 4


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(raw: bytes) -> str:
    """공시 HTML 원문 → 공백을 정리한 평문 (script·style 제거)."""
    parser = _TextExtractor()
    parser.feed(raw.decode("utf-8", errors="replace"))
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _title_names(title: str) -> list[str]:
    names = []
    for m in _NAME_RE.findall(title):
        name = m.strip()
        for suffix in _NAME_SUFFIXES:
            name = name.removesuffix(suffix)
        if len(name) >= _MIN_NAME_LEN:
            names.append(name)
    return names


def match_affected_agendas(text: str, agendas: list[AgendaItem]) -> tuple[list[str], str]:
    """추가 공시 본문 → (재계획 대상 agenda_id 목록, 사람이 읽는 사유)."""
    if not _PROXY_RE.search(text):
        return [], UNRELATED_REASON
    lower = text.lower()
    hits: dict[str, list[str]] = {}

    def hit(agenda: AgendaItem, signal: str) -> None:
        hits.setdefault(agenda.agenda_id, []).append(signal)

    for num, letter in {(n, (s or "").upper()) for n, s in _NUMBER_RE.findall(text)}:
        for a in agendas:
            pn = a.proposal_number.strip().upper()
            if pn == num + letter or (not letter and pn.removeprefix(num).isalpha()):
                hit(a, f"Proposal {num}{letter} 언급")
    for a in agendas:
        for kw in _TYPE_KEYWORDS.get(a.agenda_type, ()):
            if kw in lower:
                hit(a, f"'{kw}' 키워드")
        for name in _title_names(a.title):
            if name.lower() in lower:
                hit(a, f"'{name}' 언급")

    if not hits:
        return [a.agenda_id for a in agendas], CONSERVATIVE_REASON
    ids = [a.agenda_id for a in agendas if a.agenda_id in hits]  # 안건 순서 유지
    reason = "; ".join(f"{aid}: {', '.join(dict.fromkeys(hits[aid]))}" for aid in ids)
    return ids, reason


def build_additional_filing_event(
    filing: FilingMetadata, raw: bytes, meeting: MeetingBundle
) -> AdditionalFilingEvent | None:
    """추가 공시 1건 → 그래프가 받는 AdditionalFilingEvent (재계획 대상이 없으면 None)."""
    text = html_to_text(raw)
    ids, reason = match_affected_agendas(text, meeting.agendas)
    if not ids and filing.form_type is FormType.DEFA14A:
        # DEFA14A는 정의상 추가 위임장 자료이므로 버리지 않는다
        ids, reason = [a.agenda_id for a in meeting.agendas], CONSERVATIVE_REASON
    if not ids:
        return None
    doc = DocumentChunk(
        doc_id=f"{filing.form_type.value.replace(' ', '')}-{filing.accession_number}",
        section=f"{filing.form_type.value} {filing.primary_document} ({filing.source_url})",
        page=1,
        kind="section",
        text=text,
    )
    return AdditionalFilingEvent(
        filing_type=filing.form_type.value,
        filing_date=filing.filing_date,
        affected_agenda_ids=ids,
        new_documents=[doc],
        summary=f"{filing.form_type.value} {filing.accession_number} — {reason}",
    )
