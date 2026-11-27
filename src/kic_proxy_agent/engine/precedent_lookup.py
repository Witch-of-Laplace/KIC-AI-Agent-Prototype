"""선례·조항 조회 실데이터 (이슈 #19): 작년 KIC N-PX 투표 → rules.yaml 조항 L1 → L2 → L3.

- 선례: 같은 CIK·같은 안건 유형의 KIC N-PX 투표 중 이번 주총일 전 548일 안의 가장 최근 주총분.
  주총일 당일·이후 투표(당해 정답)는 넣지 않는다.
- N-PX에는 투표 사유가 없으므로 선례는 모두 candidate(rationale="")다. 사람이 사유를 적어야
  confirmed가 된다 (불변식: 사유 없는 선례 미확정, query_precedents 기본값이 인용을 막음).
- 조항: RuleEngine.map_rules_for_agenda(L1 → L2 → L3 정렬)를 그대로 쓴다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import (
    AgendaType,
    MeetingBundle,
    NpxVoteRecord,
    Precedent,
    PrecedentStatus,
    normalize_cik,
)

# 전년 Say-on-Pay 지지율과 같은 창(약 18개월): 3년 주기 안건의 오래된 투표를 '작년'으로 쓰지 않는다
PRIOR_WINDOW_DAYS = 548


@dataclass
class PrecedentLookup:
    cik: str
    agenda_type: AgendaType
    meeting_date: str
    precedents: list[Precedent] = field(default_factory=list)  # L1: 작년 KIC 투표 (candidate)
    clauses: list[dict[str, Any]] = field(default_factory=list)  # rules.yaml L1 → L2 → L3
    warnings: list[str] = field(default_factory=list)


def load_npx_records(npx_dir: Path) -> list[NpxVoteRecord]:
    """`ingest kic`가 쓴 npx_YYYY.json들의 records (파일 이름 순)."""
    records: list[NpxVoteRecord] = []
    for path in sorted(npx_dir.glob("npx_*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        records.extend(NpxVoteRecord.model_validate(r) for r in data.get("records", []))
    return records


def _section_key(rec: NpxVoteRecord) -> tuple[int, str]:
    sec = rec.source_section or ""
    digits = "".join(ch for ch in sec if ch.isdigit())
    return (int(digits) if digits else -1, sec)


def npx_precedents(
    records: list[NpxVoteRecord],
    *,
    cik: str,
    agenda_type: AgendaType,
    before: str,
    window_days: int = PRIOR_WINDOW_DAYS,
) -> list[Precedent]:
    """`before`(이번 주총일) 전 window_days 안 가장 최근 주총의 같은 유형 KIC 투표 → candidate 선례."""
    cik = normalize_cik(cik)
    end = date.fromisoformat(before)
    since = (end - timedelta(days=window_days)).isoformat()
    hits = [
        r
        for r in records
        if r.cik == cik and r.agenda_type is agenda_type and since <= r.meeting_date < before
    ]
    if not hits:
        return []
    latest = max(r.meeting_date for r in hits)
    out: list[Precedent] = []
    for r in sorted((r for r in hits if r.meeting_date == latest), key=_section_key):
        acc, sec = r.source_accession_number or "NPX", r.source_section or ""
        out.append(
            Precedent(
                precedent_id=f"NPX-{acc}-{sec}",
                company_cik=cik,
                company_name=r.issuer_name,
                year=int(r.meeting_date[:4]),
                agenda_type=agenda_type,
                vote=r.kic_vote,
                status=PrecedentStatus.CANDIDATE,  # N-PX에 사유 없음 → 확정하지 않음
                rationale="",
                evidence_ids=[f"{acc}#{sec}"],
            )
        )
    return out


def lookup_precedents(
    records: list[NpxVoteRecord],
    engine: RuleEngine,
    *,
    cik: str,
    agenda_type: AgendaType,
    meeting_date: str,
) -> PrecedentLookup:
    """L1 작년 KIC 투표 선례 → rules.yaml 조항(L1 → L2 → L3) 한 번에 조회."""
    precs = npx_precedents(records, cik=cik, agenda_type=agenda_type, before=meeting_date)
    result = PrecedentLookup(
        cik=normalize_cik(cik),
        agenda_type=agenda_type,
        meeting_date=meeting_date,
        precedents=precs,
        clauses=engine.map_rules_for_agenda(agenda_type),
    )
    if not precs:
        result.warnings.append(
            f"작년({PRIOR_WINDOW_DAYS}일 이내) 같은 안건 유형 KIC N-PX 투표 없음"
        )
    elif all(not p.rationale.strip() for p in precs):
        result.warnings.append(
            f"선례 {len(precs)}건 모두 사유 없음 — 후보(candidate)로만 조회, 확정 아님"
        )
    if not result.clauses:
        result.warnings.append(f"rules.yaml에 {agenda_type.value} 조항 없음")
    return result


def prior_votes_for_bundle(records: list[NpxVoteRecord], bundle: MeetingBundle) -> list[Precedent]:
    """bundle 안건 유형마다 작년 KIC 투표 선례 (MeetingBundle.prior_kic_votes용).

    주총일을 모르면 당해 투표가 섞일 수 있어 조회하지 않는다.
    """
    if not bundle.meeting_date:
        return []
    out: list[Precedent] = []
    for agenda_type in dict.fromkeys(a.agenda_type for a in bundle.agendas):
        out.extend(
            npx_precedents(
                records, cik=bundle.cik, agenda_type=agenda_type, before=bundle.meeting_date
            )
        )
    return out
