"""지난 결정·선례·감사 로그 보기 (#184). 읽기 전용: 저장소에 쓰지 않는다.

값은 감사 로그·선례·실행 기록에 있는 것만 쓴다 (없으면 빈 값).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from kic_proxy_agent.schemas import AgendaType, AuditLogEntry, Precedent, PrecedentStatus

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
