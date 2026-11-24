"""Block 5 사전 Tier 실데이터 입력 연결 (이슈 #16).

수집기(#6: 13F HoldingRecord, 8-K 5.07 MeetingVoteResult, submissions 공시 목록)와
이사 추출(#14) 결과를 MeetingBundle·AgendaItem의 사전 Tier 입력 칸에 옮긴다.
판정은 그대로 `RuleEngine.evaluate_pre_tier`가 한다. 값은 위험 쪽으로만 채운다:
위임장 경쟁 플래그는 끄지 않고, 보유 비중은 더 클 때만 올리며, 이미 있는 지지율은 덮어쓰지 않는다.
모든 값은 출처(accession·section 또는 doc_id)를 함께 남기고, 원문에 없으면 비워 둔다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Protocol

from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    HoldingRecord,
    MeetingBundle,
    MeetingVoteResult,
    normalize_cik,
)

# 반대 측(dissident) 위임장 또는 경쟁 위임장 서식 — 하나라도 있으면 위임장 경쟁으로 본다
CONTEST_FORMS = frozenset(
    {"PREC14A", "DEFC14A", "PREC14C", "DEFC14C", "PREN14A", "DEFN14A", "DFAN14A"}
)
CONTEST_LOOKBACK_DAYS = 365
_ELECT = re.compile(r"^(?:election of director|elect(?:ion of)?)\s*:?\s*", re.IGNORECASE)


@dataclass(frozen=True)
class Exposure:
    weight_bps: float
    report_period: str
    lag_days: int | None  # 13F 기준일 → 주총일 (13F는 기준일 후 최대 45일 뒤 공시)
    sources: list[str]  # "accession section"


@dataclass(frozen=True)
class PriorSupport:
    support_pct: float
    meeting_date: str
    include_abstentions: bool
    source_accession_number: str | None
    source_section: str | None


@dataclass
class PreTierInputsReport:
    exposure: Exposure | None = None
    prior_support: dict[str, PriorSupport] = field(default_factory=dict)  # agenda_id →
    contest_filings: list[str] = field(default_factory=list)
    directors_matched: list[str] = field(default_factory=list)  # agenda_id
    warnings: list[str] = field(default_factory=list)


class DirectorFacts(Protocol):
    def to_extracted_facts(self) -> dict[str, Any]: ...


class DirectorLookup(Protocol):
    """#14 `DirectorExtraction`과 같은 모양 (이름 → 추출 레코드)."""

    def get(self, name: str) -> DirectorFacts | None: ...


def kic_exposure(
    holdings: list[HoldingRecord],
    *,
    cik: str | None = None,
    cusips: list[str] | tuple[str, ...] = (),
    as_of: str | None = None,
) -> Exposure | None:
    """주총일(as_of) 이전 가장 최근 13F에서 이 회사 보유 비중(bps). 주식 종류별 행은 합산."""
    want_cik = normalize_cik(cik) if cik else None
    want_cusips = {c.upper() for c in cusips}

    def matches(h: HoldingRecord) -> bool:
        return (want_cik is not None and h.cik == want_cik) or h.cusip in want_cusips

    rows = [h for h in holdings if matches(h) and (not as_of or h.report_period <= as_of)]
    if not rows:
        return None
    period = max(h.report_period for h in rows)
    latest = [h for h in rows if h.report_period == period]
    lag = (date.fromisoformat(as_of) - date.fromisoformat(period)).days if as_of else None
    return Exposure(
        weight_bps=round(sum(h.weight_bps for h in latest), 2),
        report_period=period,
        lag_days=lag,
        sources=[f"{h.source_accession_number} {h.source_section}" for h in latest],
    )


def prior_say_on_pay_support(
    results: list[MeetingVoteResult],
    *,
    before: str | None = None,
    include_abstentions: bool = True,
) -> PriorSupport | None:
    """주총일(before) 이전 가장 최근 Say-on-Pay 결과의 지지율. 기본 분모는 찬성+반대+기권."""
    sops = [
        r
        for r in results
        if r.agenda_type is AgendaType.SAY_ON_PAY and (not before or r.meeting_date < before)
    ]
    for r in sorted(sops, key=lambda r: r.meeting_date, reverse=True):
        pct = r.support_pct(include_abstentions=include_abstentions)
        if pct is not None:
            return PriorSupport(
                pct,
                r.meeting_date,
                include_abstentions,
                r.source_accession_number,
                r.source_section,
            )
    return None


def proxy_contest_filings(
    submissions: dict[str, Any], *, since: str | None = None, until: str | None = None
) -> list[str]:
    """submissions JSON에서 기간 안의 위임장 경쟁 서식 공시 ("서식 accession (접수일)")."""
    cols = submissions.get("filings", {}).get("recent", {})
    out: list[str] = []
    for form, acc, filed in zip(
        cols.get("form", []),
        cols.get("accessionNumber", []),
        cols.get("filingDate", []),
        strict=False,
    ):
        if form not in CONTEST_FORMS:
            continue
        if (since and filed < since) or (until and filed > until):
            continue
        out.append(f"{form} {acc} ({filed})")
    return out


def director_name(agenda: AgendaItem) -> str | None:
    """안건의 이사 이름: extracted_facts['director_name'] 또는 제목 'Election of Director: 이름'."""
    name = agenda.extracted_facts.get("director_name")
    if name:
        return str(name)
    title = agenda.title.rsplit(":", 1)[-1] if ":" in agenda.title else _ELECT.sub("", agenda.title)
    title = title.strip()
    return title if title and title != agenda.title.strip() else None


def _attach_director(agenda: AgendaItem, rec: DirectorFacts) -> AgendaItem:
    facts = rec.to_extracted_facts()
    doc_ids = [
        str(src["doc_id"])
        for src in facts.get("fact_sources", {}).values()
        if isinstance(src, dict) and src.get("doc_id")
    ]
    merged_ids = list(dict.fromkeys([*agenda.source_doc_ids, *doc_ids]))
    return agenda.model_copy(
        update={
            "extracted_facts": {**agenda.extracted_facts, **facts},
            "source_doc_ids": merged_ids,
        }
    )


def connect_pretier_inputs(
    meeting: MeetingBundle,
    *,
    holdings: list[HoldingRecord] | None = None,
    cusips: list[str] | tuple[str, ...] = (),
    vote_results: list[MeetingVoteResult] | None = None,
    submissions: dict[str, Any] | None = None,
    contest_since: str | None = None,
    directors: DirectorLookup | None = None,
    include_abstentions: bool = True,
) -> tuple[MeetingBundle, PreTierInputsReport]:
    """수집·추출 결과를 사전 Tier 입력에 채운 MeetingBundle 사본과 출처 보고를 돌려준다.

    주어지지 않은 입력은 건드리지 않는다. 품질 게이트(#15)는 이 결과에 그대로 돌린다.
    """
    report = PreTierInputsReport()
    as_of = meeting.meeting_date or None
    update: dict[str, Any] = {}

    if holdings is not None:
        exp = kic_exposure(holdings, cik=meeting.cik, cusips=cusips, as_of=as_of)
        report.exposure = exp
        if exp is None:
            report.warnings.append(f"13F에서 CIK {meeting.cik} 보유 행을 찾지 못함 (비중 유지)")
        elif exp.weight_bps > meeting.kic_holding_weight_bps:
            update["kic_holding_weight_bps"] = exp.weight_bps

    if submissions is not None:
        since = contest_since
        if since is None and as_of:
            since = (date.fromisoformat(as_of) - timedelta(days=CONTEST_LOOKBACK_DAYS)).isoformat()
        report.contest_filings = proxy_contest_filings(submissions, since=since, until=as_of)
        if report.contest_filings:
            update["is_proxy_contest"] = True

    prior = (
        prior_say_on_pay_support(
            vote_results, before=as_of, include_abstentions=include_abstentions
        )
        if vote_results is not None
        else None
    )
    if vote_results is not None and prior is None:
        report.warnings.append("주총 이전 Say-on-Pay 8-K 5.07 결과 없음 (지지율 미기재)")

    agendas: list[AgendaItem] = []
    for agenda in meeting.agendas:
        if agenda.agenda_type is AgendaType.SAY_ON_PAY and prior is not None:
            report.prior_support[agenda.agenda_id] = prior
            if agenda.prior_year_support_pct is None:
                source = {
                    "accession_number": prior.source_accession_number,
                    "section": prior.source_section,
                    "meeting_date": prior.meeting_date,
                    "include_abstentions": prior.include_abstentions,
                }
                facts = {**agenda.extracted_facts, "prior_year_support_source": source}
                agenda = agenda.model_copy(
                    update={"prior_year_support_pct": prior.support_pct, "extracted_facts": facts}
                )
            elif agenda.prior_year_support_pct != prior.support_pct:
                report.warnings.append(
                    f"{agenda.agenda_id}: 기존 지지율 {agenda.prior_year_support_pct} 유지, "
                    f"8-K 5.07 값 {prior.support_pct} ({prior.source_accession_number})"
                )
        if agenda.agenda_type is AgendaType.DIRECTOR_ELECTION and directors is not None:
            name = director_name(agenda)
            rec = directors.get(name) if name else None
            if rec is None:
                report.warnings.append(f"{agenda.agenda_id}: 이사 추출 결과에서 '{name}' 못 찾음")
            else:
                agenda = _attach_director(agenda, rec)
                report.directors_matched.append(agenda.agenda_id)
        agendas.append(agenda)

    if agendas != meeting.agendas:
        update["agendas"] = agendas
    return (meeting.model_copy(update=update) if update else meeting), report
