"""지난 결정·선례·감사 로그 보기 (#184). 읽기 전용: 저장소에 쓰지 않는다.

값은 감사 로그·선례·실행 기록에 있는 것만 쓴다 (없으면 빈 값).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AgendaType,
    AuditLogEntry,
    HumanDecision,
    Precedent,
    PrecedentStatus,
)

APPROVAL_BLOCK = "Block 12 (Human Approval)"
STATUS_KO = {
    PrecedentStatus.CANDIDATE: "후보",
    PrecedentStatus.CONFIRMED: "확정",
    PrecedentStatus.EXCLUDED: "제외",
}


@dataclass(frozen=True)
class Citation:
    """어느 실행의 어느 안건 초안이 이 선례를 인용했는지."""

    thread_id: str
    company: str
    agenda_id: str


def decision_rows(
    logs: Iterable[AuditLogEntry], companies: Mapping[str, str] | None = None
) -> list[dict]:
    """담당자 결정 이력 (최근 것부터). companies: meeting_id → 회사명 (실행 기록에서).

    찬반·Tier를 바꾸지 않은 승인은 결정에 값이 없으므로 "초안 그대로"로 적는다 (값을 지어내지 않는다).
    """
    companies = companies or {}
    keyed = []
    for order, e in enumerate(logs):
        if e.block != APPROVAL_BLOCK:
            continue
        d = e.detail
        approve_like = e.event in ("approve", "override")
        same = "초안 그대로" if approve_like else ""
        keyed.append(
            (
                (e.timestamp, order),  # 같은 초에 저장된 결정도 나중 것이 위로
                {
                    "시각": e.timestamp[:19].replace("T", " "),
                    "회사": companies.get(e.meeting_id, e.meeting_id),
                    "안건": e.agenda_id or "",
                    "담당자": d.get("reviewer") or "",
                    "결정": e.event,
                    "찬반": d.get("final_vote") or same,
                    "Tier": str(d["final_tier"]) if d.get("final_tier") is not None else same,
                    "사유": d.get("rationale") or d.get("follow_up_instruction") or "",
                },
            )
        )
    return [row for _, row in sorted(keyed, key=lambda kr: kr[0], reverse=True)]


@dataclass(frozen=True)
class DecidedAgenda:
    """결정 이력 한 줄: 안건의 지금 결정과 그 전에 저장했던 결정들."""

    agenda_id: str
    result: AgendaAnalysisResult
    decision: HumanDecision
    saved_at: str = ""  # 감사 로그 시각. 못 찾으면 빈 값
    previous: list[dict] = field(default_factory=list)  # 앞 결정 (최근 것부터, 감사 로그 detail)


def decided_agendas(record, state: Mapping, logs: Iterable[AuditLogEntry]) -> list[DecidedAgenda]:
    """실행 하나의 결정 이력 (안건 ID 순). 같은 주총의 이전 실행 기록은 시작 시각으로 가른다."""
    decisions = state.get("human_decisions") or {}
    results = state.get("agenda_results") or {}
    since = record.started_at.isoformat()
    saved: dict[str, list[AuditLogEntry]] = {}
    for e in logs:
        if (
            e.block == APPROVAL_BLOCK
            and e.event in ("approve", "override")
            and e.meeting_id == record.meeting_id
            and e.timestamp >= since
        ):
            saved.setdefault(e.agenda_id or "", []).append(e)
    out = []
    for aid in sorted(decisions):
        if aid not in results:
            continue
        entries = saved.get(aid, [])
        now = decisions[aid].model_dump(mode="json")
        last = next((i for i in reversed(range(len(entries))) if entries[i].detail == now), None)
        out.append(
            DecidedAgenda(
                agenda_id=aid,
                result=results[aid],
                decision=decisions[aid],
                saved_at=entries[last].timestamp if last is not None else "",
                previous=[
                    {**e.detail, "saved_at": e.timestamp} for e in reversed(entries[: last or 0])
                ],
            )
        )
    return out


def all_precedents(memory, status: PrecedentStatus | None = None) -> list[Precedent]:
    """모든 안건 유형의 선례 (상태로 거르기). 연도 최근 → 회사명 순."""
    found: dict[str, Precedent] = {}
    for agenda_type in AgendaType:
        for p in memory.query_precedents(None, agenda_type, only_confirmed=False):
            found[p.precedent_id] = p
    items = [p for p in found.values() if status is None or p.status == status]
    return sorted(items, key=lambda p: (-p.year, p.company_name, p.precedent_id))


def precedent_citations(runs_with_state: Iterable[tuple]) -> dict[str, list[Citation]]:
    """선례 ID → 그 선례를 인용한 (실행, 안건). 입력은 (RunRecord, 그래프 상태) 쌍."""
    cited: dict[str, list[Citation]] = {}
    for record, state in runs_with_state:
        if not state:
            continue
        company = state["meeting"].company_name if "meeting" in state else record.meeting_ref
        for agenda_id, res in sorted((state.get("agenda_results") or {}).items()):
            for pid in res.selected_draft.cited_precedent_ids:
                cited.setdefault(pid, []).append(Citation(record.thread_id, company, agenda_id))
    return cited
