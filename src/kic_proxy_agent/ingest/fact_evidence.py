"""코드가 구조화 원천에서 읽은 값을 인용 가능한 근거 조각으로 만든다 (#150).

TSR(Inline XBRL ecd 태그)과 전년 Say-on-Pay 결과(8-K Item 5.07 표)는 extracted_facts에만 있고
근거 발췌(doc_id)로는 없어서, 감사(Block 9)가 "인용 원문에 없는 수치"로 보고 재계획을 반복했다.
여기서는 값을 새로 만들지 않고 원천의 태그·컨텍스트·접수번호와 함께 그대로 옮긴다.
"""

from __future__ import annotations

from typing import Any

from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    DocumentChunk,
    MeetingBundle,
    MeetingVoteResult,
)

XBRL_TSR_DOC_PREFIX = "XBRL-PVP-TSR"
VOTE_RESULT_DOC_PREFIX = "8K-507-SOP"


def _fmt(v: Any) -> str:
    return f"{v:,.2f}" if isinstance(v, (int, float)) else str(v)


def tsr_chunk(agenda: AgendaItem) -> DocumentChunk | None:
    facts = agenda.extracted_facts
    srcs = facts.get("tsr_sources") or []
    co, peer = facts.get("company_tsr_pct"), facts.get("peer_median_tsr_pct")
    if len(srcs) != 2 or co is None or peer is None:
        return None
    fy = srcs[0].get("fiscal_year")
    labels = ("Company TSR", "Peer group TSR")
    lines = [
        f"Pay Versus Performance - Inline XBRL tagged values (fiscal year {fy}).",
        "Value of initial fixed $100 investment; cumulative TSR % = value - 100.",
    ]
    for label, s, pct in zip(labels, srcs, (co, peer), strict=True):
        where = (
            f", table cell {s['doc_id']} row {s['row']} col {s['col']}" if s.get("doc_id") else ""
        )
        lines.append(
            f"{label}: ${_fmt(s.get('raw_value'))} -> {_fmt(pct)}% "
            f"(tag {s.get('tag')}, context {s.get('context_ref')}, period end {s.get('end_date')}"
            f"{where})"
        )
    return DocumentChunk(
        doc_id=f"{XBRL_TSR_DOC_PREFIX}-FY{fy}",
        section="Pay Versus Performance (Inline XBRL ecd tags in this DEF 14A)",
        page=0,
        kind="table",
        text="\n".join(lines),
    )


def vote_result_chunk(
    agenda: AgendaItem, vote_results: list[MeetingVoteResult] | None
) -> DocumentChunk | None:
    src = agenda.extracted_facts.get("prior_year_support_source") or {}
    acc = src.get("accession_number")
    if not acc or agenda.prior_year_support_pct is None or not vote_results:
        return None
    r = next(
        (
            x
            for x in vote_results
            if x.source_accession_number == acc and x.agenda_type is AgendaType.SAY_ON_PAY
        ),
        None,
    )
    if r is None:
        return None
    denom = "For + Against + Abstain" if src.get("include_abstentions") else "For + Against"
    head = f"Form 8-K Item 5.07 (accession {acc}, {r.source_section or 'vote table'})"
    counts = (
        f"For {r.votes_for:,} | Against {r.votes_against:,} | Abstain {r.abstentions:,} | "
        f"Broker non-votes {r.broker_non_votes:,}"
    )
    support = f"Support = For / ({denom}) = {agenda.prior_year_support_pct:.2f}%"
    text = "\n".join(
        [
            f"{head}: annual meeting {r.meeting_date} results.",
            f"Proposal: {r.proposal_desc}",
            counts,
            f"{support} (broker non-votes excluded)",
        ]
    )
    return DocumentChunk(
        doc_id=f"{VOTE_RESULT_DOC_PREFIX}-{acc}",
        section=f"8-K Item 5.07 prior Say-on-Pay result ({r.meeting_date})",
        page=0,
        kind="table",
        text=text,
    )


def attach_fact_evidence(
    meeting: MeetingBundle, vote_results: list[MeetingVoteResult] | None = None
) -> MeetingBundle:
    """보수 안건의 TSR·전년 지지율을 근거 조각으로 붙이고 source_doc_ids에 연결한 사본."""
    docs = list(meeting.documents)
    have = {d.doc_id for d in docs}
    agendas: list[AgendaItem] = []
    changed = False
    for agenda in meeting.agendas:
        if agenda.agenda_type is AgendaType.SAY_ON_PAY:
            ids = list(agenda.source_doc_ids)
            for chunk in (tsr_chunk(agenda), vote_result_chunk(agenda, vote_results)):
                if chunk is None:
                    continue
                if chunk.doc_id not in have:
                    docs.append(chunk)
                    have.add(chunk.doc_id)
                if chunk.doc_id not in ids:
                    ids.append(chunk.doc_id)
            if ids != agenda.source_doc_ids:
                agenda = agenda.model_copy(update={"source_doc_ids": ids})
                changed = True
        agendas.append(agenda)
    if not changed:
        return meeting
    return meeting.model_copy(update={"documents": docs, "agendas": agendas})
