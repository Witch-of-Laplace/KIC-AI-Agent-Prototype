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
# 13F는 기준일 후 최대 45일 뒤 공시 — 주총일에 공시가 보장된 보고서만 쓴다 (docs/decisions.md)
FILING_LAG_13F_DAYS = 45
# '전년' Say-on-Pay 지지율로 인정하는 기간 상한 (약 18개월). 넘으면 비워 두고 경고만 남긴다
PRIOR_SUPPORT_LOOKBACK_DAYS = 548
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
    """주총일(as_of)에 공시가 보장된 가장 최근 13F에서 이 회사 보유 비중(bps).

    기준일 + 45일(공시 기한)이 주총일 이후인 보고서는 미래 정보라 쓰지 않는다.
    주식 종류별 행은 합산한다.
    """
    want_cik = normalize_cik(cik) if cik else None
    want_cusips = {c.upper() for c in cusips}
    as_of_date = date.fromisoformat(as_of) if as_of else None
    lag_limit = timedelta(days=FILING_LAG_13F_DAYS)

    def matches(h: HoldingRecord) -> bool:
        return (want_cik is not None and h.cik == want_cik) or h.cusip in want_cusips

    def public_by_as_of(h: HoldingRecord) -> bool:
        return as_of_date is None or date.fromisoformat(h.report_period) + lag_limit <= as_of_date

    rows = [h for h in holdings if matches(h) and public_by_as_of(h)]
    if not rows:
        return None
    period = max(h.report_period for h in rows)
    latest = [h for h in rows if h.report_period == period]
    lag = (as_of_date - date.fromisoformat(period)).days if as_of_date else None
    return Exposure(
        weight_bps=round(sum(h.weight_bps for h in latest), 2),
        report_period=period,
        lag_days=lag,
        sources=[f"{h.source_accession_number} {h.source_section}" for h in latest],
    )


def prior_say_on_pay_support(
    results: list[MeetingVoteResult],
    *,
    cik: str | None = None,
    before: str | None = None,
    include_abstentions: bool = True,
    max_age_days: int = PRIOR_SUPPORT_LOOKBACK_DAYS,
) -> PriorSupport | None:
    """이 회사(cik)의 주총일(before) 이전 가장 최근 Say-on-Pay 결과의 지지율.

    before가 있으면 max_age_days보다 오래된 결과는 '전년' 지지율로 쓰지 않는다.
    기본 분모는 찬성+반대+기권.
    """
    want_cik = normalize_cik(cik) if cik else None
    earliest = (
        (date.fromisoformat(before) - timedelta(days=max_age_days)).isoformat() if before else None
    )
    sops = [
        r
        for r in results
        if r.agenda_type is AgendaType.SAY_ON_PAY
        and (want_cik is None or r.cik == want_cik)
        and (not before or r.meeting_date < before)
        and (not earliest or r.meeting_date >= earliest)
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


def _attach_director(
    agenda: AgendaItem, rec: DirectorFacts, report: PreTierInputsReport
) -> AgendaItem:
    """추출 결과를 붙이되 이미 있는 값은 유지한다 (다르면 경고만). 위험 값이 바뀌지 않게."""
    facts = rec.to_extracted_facts()
    merged = dict(agenda.extracted_facts)
    for key, value in facts.items():
        if key == "fact_sources":
            continue
        if key not in merged:
            merged[key] = value
        elif merged[key] != value:
            report.warnings.append(
                f"{agenda.agenda_id}: 기존 {key}={merged[key]!r} 유지, 이사 추출 값 {value!r}"
            )
    old = merged.get("fact_sources")
    sources = dict(old) if isinstance(old, dict) else {}
    new_sources = facts.get("fact_sources")
    added_ids: list[str] = []
    if isinstance(new_sources, dict):
        for key, src in new_sources.items():
            if key in sources or key in agenda.extracted_facts:
                continue  # 채택하지 않은 값의 출처는 붙이지 않는다
            sources[key] = src
            if isinstance(src, dict) and src.get("doc_id"):
                added_ids.append(str(src["doc_id"]))
    if sources:
        merged["fact_sources"] = sources
    merged_ids = list(dict.fromkeys([*agenda.source_doc_ids, *added_ids]))
    return agenda.model_copy(update={"extracted_facts": merged, "source_doc_ids": merged_ids})


def connect_pretier_inputs(
    meeting: MeetingBundle,
    *,
    holdings: list[HoldingRecord] | None = None,
    cusips: list[str] | tuple[str, ...] = (),
    vote_results: list[MeetingVoteResult] | None = None,
    submissions: dict[str, Any] | None = None,
    contest_since: str | None = None,
    as_of_fallback: str | None = None,
    directors: DirectorLookup | None = None,
    include_abstentions: bool = True,
) -> tuple[MeetingBundle, PreTierInputsReport]:
    """수집·추출 결과를 사전 Tier 입력에 채운 MeetingBundle 사본과 출처 보고를 돌려준다.

    주어지지 않은 입력은 건드리지 않는다. 품질 게이트(#15)는 이 결과에 그대로 돌린다.
    `as_of_fallback`(위임장 접수일): 주총일을 못 읽었을 때 기준일. 없으면 가장 최근 자료를 쓰게 되어
    올해 표결 결과가 '전년 지지율'로 들어간다 (#150).
    """
    report = PreTierInputsReport()
    as_of: str | None = None
    if meeting.meeting_date:
        try:
            as_of = date.fromisoformat(meeting.meeting_date).isoformat()
        except ValueError:
            report.warnings.append(
                f"주총일 {meeting.meeting_date!r}이 YYYY-MM-DD가 아님 — 날짜 기준 계산 생략"
            )
    if as_of is None and as_of_fallback:
        as_of = date.fromisoformat(as_of_fallback).isoformat()
        report.warnings.append(f"주총일 없음 — 위임장 접수일 {as_of} 이전 자료만 사용")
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
            vote_results,
            cik=meeting.cik,
            before=as_of,
            include_abstentions=include_abstentions,
        )
        if vote_results is not None
        else None
    )
    if vote_results is not None and prior is None:
        report.warnings.append(
            f"CIK {meeting.cik}: 주총 전 {PRIOR_SUPPORT_LOOKBACK_DAYS}일 안의 "
            "Say-on-Pay 8-K 5.07 결과 없음 (지지율 미기재)"
        )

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
                agenda = _attach_director(agenda, rec, report)
                report.directors_matched.append(agenda.agenda_id)
        agendas.append(agenda)

    if agendas != meeting.agendas:
        update["agendas"] = agendas
    return (meeting.model_copy(update=update) if update else meeting), report
