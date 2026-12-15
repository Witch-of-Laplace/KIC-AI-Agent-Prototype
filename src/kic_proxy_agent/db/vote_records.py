"""승인한 결정을 N-PX 한 줄 + 사유·근거로 남기는 행사 기록 (#213).

KIC 내부 DB 구조는 공개돼 있지 않아, 밖에서 확인되는 KIC의 기록 방식(SEC N-PX 칸 + 스튜어드십 코드
공개 항목인 행사 사유·근거)에 맞춘다. 기록은 추가만 한다: 같은 결정을 다시 저장하면 그대로 두고,
결정이 바뀌면 새 줄로 남긴다 (기존 줄 수정·삭제 없음).

원문에 없는 값은 만들지 않는다. CUSIP(13F 보유 종목에 있을 때만)·투표 주식 수(13F에는 가치만 있고
주식 수가 없다)는 모르면 빈 칸이다.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, Field

from kic_proxy_agent.engine.approval import recorded_second_reviewer
from kic_proxy_agent.schemas import (
    AgendaType,
    FinalDeliverable,
    HoldingRecord,
    HumanDecision,
    MeetingBundle,
    VoteChoice,
    normalize_cik,
)

NPX_NS = "http://www.sec.gov/edgar/document/npxproxy/informationtable"
# N-PX categoryType (Form N-PX 안건 범주). 이 표에 없는 유형은 OTHER로 둔다 — 범주를 추측하지 않는다.
NPX_CATEGORY = {
    AgendaType.SAY_ON_PAY: "SECTION 14A SAY-ON-PAY VOTES",
    AgendaType.DIRECTOR_ELECTION: "DIRECTOR ELECTIONS",
    AgendaType.AUDITOR_RATIFICATION: "AUDIT-RELATED",
}
_HOW = {VoteChoice.FOR: "FOR", VoteChoice.AGAINST: "AGAINST", VoteChoice.ABSTAIN: "ABSTAIN"}


class VoteRecord(BaseModel):
    """행사 기록 한 줄: N-PX 칸(파서가 읽는 이름과 같은 뜻) + 우리 칸(사유·근거·담당자·시각)."""

    # N-PX 칸
    issuer_name: str
    cusip: str | None = None
    meeting_date: str  # YYYY-MM-DD
    vote_description: str
    vote_source: str  # "ISSUER" | "SECURITY HOLDER"
    category_type: str
    how_voted: str  # "FOR" | "AGAINST" | "ABSTAIN"
    management_recommendation: str | None = None  # 이사회 권고 없음이면 빈 칸
    shares_voted: int | None = None  # 원문에서 확인한 수량만
    # 우리 칸
    meeting_id: str
    agenda_id: str
    proposal_number: str
    cik: str | None = None
    ticker: str | None = None
    final_tier: int
    rationale: str
    evidence: list[str] = Field(default_factory=list)  # "doc_id | section"
    reviewer: str
    decided_at: str | None = None
    rules_version: str
    second_reviewer: str | None = None  # 2인 결재 2차 승인자 (#190)
    recorded_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())

    def key(self) -> str:
        """같은 결정인지 가르는 열쇠 (기록 시각 제외). 같으면 다시 저장하지 않는다."""
        # 2차 승인자가 없으면 키에서 빼서 #190 이전 기록과 같은 결정은 같은 열쇠를 갖게 한다
        skip = {"recorded_at"} | ({"second_reviewer"} if self.second_reviewer is None else set())
        body = self.model_dump(mode="json", exclude=skip)
        return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


def cusip_for(cik: str, holdings: Iterable[HoldingRecord] | None) -> str | None:
    """13F 보유 종목에서 이 회사(CIK)의 CUSIP. 한 가지로 정해질 때만, 아니면 None."""
    cik = normalize_cik(cik)
    found = {h.cusip for h in holdings or () if h.cik == cik}
    return found.pop() if len(found) == 1 else None


def build_vote_records(
    meeting: MeetingBundle,
    deliverable: FinalDeliverable,
    decisions: Mapping[str, HumanDecision] | None = None,
    *,
    holdings: Iterable[HoldingRecord] | None = None,
) -> list[VoteRecord]:
    """승인 완료된 주총의 투표 지시(안건당 1행)를 행사 기록으로 바꾼다."""
    decisions = decisions or {}
    agendas = {a.agenda_id: a for a in meeting.agendas}
    sections = {d.doc_id: d.section for d in meeting.documents}
    cusip = cusip_for(meeting.cik, holdings)
    out = []
    for row in deliverable.voting_instructions:
        agenda = agendas.get(row.agenda_id or "")
        if agenda is None:  # 안건 정보 없이 N-PX 칸(권고·범주)을 채울 수 없다
            continue
        dec = decisions.get(agenda.agenda_id)
        mgmt = agenda.management_rec
        out.append(
            VoteRecord(
                issuer_name=meeting.company_name,
                cusip=cusip,
                meeting_date=meeting.meeting_date,
                vote_description=agenda.title,
                vote_source=(
                    "SECURITY HOLDER"
                    if agenda.agenda_type == AgendaType.SHAREHOLDER_PROPOSAL
                    else "ISSUER"
                ),
                category_type=NPX_CATEGORY.get(agenda.agenda_type, "OTHER"),
                how_voted=_HOW[row.final_vote],
                management_recommendation=_HOW.get(mgmt) if mgmt else None,
                meeting_id=meeting.meeting_id,
                agenda_id=agenda.agenda_id,
                proposal_number=row.proposal_number,
                cik=meeting.cik,
                ticker=meeting.ticker or None,
                final_tier=row.final_tier,
                rationale=row.rationale,
                evidence=[f"{d} | {sections[d]}" if d in sections else d for d in row.evidence_ids],
                reviewer=row.reviewer,
                decided_at=row.decided_at or (dec.decided_at if dec else None),
                rules_version=row.rules_version,
                second_reviewer=row.second_reviewer
                or (recorded_second_reviewer(dec) if dec else None),
            )
        )
    return out


def latest_records(records: Iterable[VoteRecord]) -> list[VoteRecord]:
    """안건마다 가장 늦게 결정한 줄 (결정이 바뀌면 새 줄이 생기므로).

    저장 순서가 아니라 결정 시각으로 고른다: 예전 실행을 나중에 열어 그 줄이 뒤에 저장돼도
    더 최근 결정이 이긴다. 순서는 처음 나온 안건 순서를 따른다.
    """
    last: dict[tuple[str, str], VoteRecord] = {}
    for r in records:
        k = (r.meeting_id, r.agenda_id)
        if k not in last or (r.decided_at or "", r.recorded_at) >= (
            last[k].decided_at or "",
            last[k].recorded_at,
        ):
            last[k] = r
    return list(last.values())


_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_ISO_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")


def render_npx_xml(records: Iterable[VoteRecord]) -> str:
    """N-PX proxyVoteTable XML 초안 (제출하지 않는다 — 연말 공시 준비용 파일만)."""
    ET.register_namespace("inf", NPX_NS)

    def sub(parent: ET.Element, name: str, text: str | None = None) -> ET.Element:
        el = ET.SubElement(parent, f"{{{NPX_NS}}}{name}")
        if text is not None:
            el.text = _XML_ILLEGAL.sub(" ", text)  # XML 1.0에서 쓸 수 없는 제어문자 (원문 HTML·PDF)
        return el

    root = ET.Element(f"{{{NPX_NS}}}proxyVoteTable")
    for r in latest_records(records):
        row = sub(root, "proxyTable")
        sub(row, "issuerName", r.issuer_name)
        if r.cusip:
            sub(row, "cusip", r.cusip)
        if date := _ISO_DATE.match(r.meeting_date):  # 주총일을 모르면 칸을 비운다
            y, m, d = date.groups()
            sub(row, "meetingDate", f"{m}/{d}/{y}")
        sub(row, "voteDescription", r.vote_description)
        sub(sub(sub(row, "voteCategories"), "voteCategory"), "categoryType", r.category_type)
        sub(row, "voteSource", r.vote_source)
        if r.shares_voted is not None:
            sub(row, "sharesVoted", str(r.shares_voted))
        rec = sub(sub(row, "vote"), "voteRecord")
        sub(rec, "howVoted", r.how_voted)
        if r.shares_voted is not None:
            sub(rec, "sharesVoted", str(r.shares_voted))
        if r.management_recommendation:
            sub(rec, "managementRecommendation", r.management_recommendation)
    ET.indent(root)
    return '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(root, encoding="unicode")


class VoteRecordStore(Protocol):
    def append(self, records: Iterable[VoteRecord]) -> int: ...  # 새로 남긴 줄 수
    def list_records(self, meeting_id: str | None = None) -> list[VoteRecord]: ...


class LocalJsonVoteRecordStore:
    """`vote_records.jsonl`에 한 줄씩 덧붙인다 (추가 전용)."""

    FILE = "vote_records.jsonl"

    def __init__(self, base_dir: Path) -> None:
        self.path = Path(base_dir) / self.FILE
        self._lock = threading.Lock()

    def list_records(self, meeting_id: str | None = None) -> list[VoteRecord]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(VoteRecord.model_validate_json(line))
            except ValueError:
                continue  # 쓰다 끊긴 마지막 줄 등은 건너뛴다 (나머지 기록은 그대로 읽는다)
        return [r for r in out if meeting_id in (None, r.meeting_id)]

    def append(self, records: Iterable[VoteRecord]) -> int:
        with self._lock:
            seen = {r.key() for r in self.list_records()}
            new = [r for r in records if r.key() not in seen and not seen.add(r.key())]
            if new:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                broken = self.path.exists() and not self.path.read_bytes().endswith(b"\n")
                with self.path.open("a", encoding="utf-8") as f:
                    if broken:  # 쓰다 끊긴 줄에 이어 붙지 않게 새 줄에서 시작
                        f.write("\n")
                    f.writelines(r.model_dump_json() + "\n" for r in new)
            return len(new)
