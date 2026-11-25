"""이슈 #7: KIC N-PX 미국 발행사 필터링·DEF 14A 안건 매칭·미국 재집계·표본 100건 검증기.

원문에 없는 값은 만들지 않으며, 모호하거나 근거가 부족한 행은 `matched=False`로 남긴다.
"""

from __future__ import annotations

import csv
import random
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    HoldingRecord,
    MeetingBundle,
    NpxVoteRecord,
    VoteChoice,
    normalize_cik,
)

_NON_ANNUAL_SOP = re.compile(
    r"\b(?:frequency|golden\s+parachute|merger[- ]related|change[- ]in[- ]control|"
    r"every\s+(?:one|two|three|1|2|3)\s+years?)\b",
    re.IGNORECASE,
)
_TITLE_PREFIX = re.compile(r"^(?:mr|ms|mrs|dr|director|nominee)\.?\s+", re.IGNORECASE)
_NAME_SUFFIX = re.compile(r",?\s+(?:jr|sr|ii|iii|iv)\.?$", re.IGNORECASE)
_CORP_NOISE = re.compile(
    r"\b(?:inc|corp|corporation|co|ltd|limited|plc|llc|lp|holdings|group|the)\b\.?",
    re.IGNORECASE,
)
_ELECT_PREFIX = re.compile(r"^(?:elect(?:ion)?\s+(?:of\s+)?director(?:s)?\s*:?\s*)", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_AUDIT_FIELDS = (
    "issuer_name",
    "cik",
    "meeting_date",
    "agenda_type",
    "proposal_desc",
    "kic_vote",
    "matched",
    "agenda_id",
    "proposal_number",
    "score",
    "reason",
    "source_accession_number",
    "source_section",
    "human_verified_correct",
)


def _norm_company(name: str) -> str:
    clean = _CORP_NOISE.sub(" ", re.sub(r"\([^)]*\)", " ", name))
    return " ".join(_WORD_RE.findall(clean.lower()))


def _name_tokens(text: str) -> list[str]:
    clean = _ELECT_PREFIX.sub("", re.sub(r"\([^)]*\)|[*†‡§]", "", text)).strip()
    clean = _NAME_SUFFIX.sub("", _TITLE_PREFIX.sub("", clean)).strip()
    return [t for t in re.findall(r"[a-z]+", clean.lower()) if len(t) > 1]


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(_WORD_RE.findall(a.lower())), set(_WORD_RE.findall(b.lower()))
    return (len(sa & sb) / len(sa | sb)) if (sa and sb) else 0.0


def is_us_npx_record(
    rec: NpxVoteRecord,
    *,
    us_ciks: set[str] | None = None,
    us_cusips: set[str] | None = None,
) -> bool:
    """미국 상장(SEC 등록 CIK 또는 13F 미국 보유 CUSIP) 발행사 N-PX 레코드 여부."""
    if rec.cik:
        return us_ciks is None or rec.cik in us_ciks
    return bool(rec.cusip and us_cusips and rec.cusip.upper() in us_cusips)


def filter_us_npx_records(
    records: list[NpxVoteRecord],
    *,
    holdings: list[HoldingRecord] | None = None,
    us_ciks: set[str] | None = None,
) -> list[NpxVoteRecord]:
    """KIC N-PX 전체에서 미국 발행사 레코드만 선별한다."""
    us_cusips = {h.cusip.upper() for h in (holdings or [])}
    return [r for r in records if is_us_npx_record(r, us_ciks=us_ciks, us_cusips=us_cusips)]


def is_annual_say_on_pay(rec: NpxVoteRecord) -> bool:
    """연례 Say-on-Pay(임원 보수 승인) 안건 여부 — 빈도 투표·황금낙하산(M&A) 제외."""
    return rec.agenda_type is AgendaType.SAY_ON_PAY and not _NON_ANNUAL_SOP.search(
        rec.proposal_desc
    )


@dataclass(frozen=True)
class YearTypeSummary:
    """연도·안건 유형별 미국 KIC 투표 재집계 요약 (#7)."""

    filing_year: int
    agenda_type: AgendaType
    total: int
    votes_for: int
    votes_against: int
    votes_abstain: int
    against_rate_pct: float
    against_mgmt_count: int


def summarize_us_npx(
    records: list[NpxVoteRecord],
) -> dict[tuple[int, AgendaType], YearTypeSummary]:
    """미국 N-PX 레코드를 (연도, 안건 유형)별로 재집계한다."""
    buckets: dict[tuple[int, AgendaType], list[NpxVoteRecord]] = defaultdict(list)
    for r in records:
        buckets[(r.filing_year, r.agenda_type)].append(r)
    out: dict[tuple[int, AgendaType], YearTypeSummary] = {}
    for (yr, kind), items in sorted(buckets.items(), key=lambda kv: (kv[0][0], kv[0][1].value)):
        n = len(items)
        v_ag = sum(r.kic_vote is VoteChoice.AGAINST for r in items)
        out[(yr, kind)] = YearTypeSummary(
            filing_year=yr,
            agenda_type=kind,
            total=n,
            votes_for=sum(r.kic_vote is VoteChoice.FOR for r in items),
            votes_against=v_ag,
            votes_abstain=sum(r.kic_vote is VoteChoice.ABSTAIN for r in items),
            against_rate_pct=round(v_ag / n * 100.0, 2) if n else 0.0,
            against_mgmt_count=sum(r.against_management for r in items),
        )
    return out


@dataclass(frozen=True)
class AgendaMatch:
    """N-PX 1건 ↔ DEF 14A AgendaItem 매칭 결과 (출처·근거 포함)."""

    issuer_name: str
    cik: str | None
    meeting_date: str
    agenda_type: AgendaType
    proposal_desc: str
    kic_vote: VoteChoice
    source_accession_number: str | None
    source_section: str | None
    matched: bool
    agenda_id: str | None = None
    proposal_number: str | None = None
    score: float = 0.0
    reason: str = ""


def _company_and_date_ok(rec: NpxVoteRecord, meeting: MeetingBundle, max_days: int) -> bool:
    if rec.cik and meeting.cik:
        if normalize_cik(rec.cik) != normalize_cik(meeting.cik):
            return False
    elif _norm_company(rec.issuer_name) != _norm_company(meeting.company_name):
        return False
    if meeting.meeting_date:
        try:
            d1, d2 = date.fromisoformat(rec.meeting_date), date.fromisoformat(meeting.meeting_date)
            if abs((d1 - d2).days) > max_days:
                return False
        except ValueError:
            pass
    return True


def _score_candidate(rec: NpxVoteRecord, agenda: AgendaItem, pool_size: int) -> tuple[float, str]:
    if rec.agenda_type is AgendaType.DIRECTOR_ELECTION:
        rn = _name_tokens(rec.proposal_desc)
        an = _name_tokens(str(agenda.extracted_facts.get("director_name") or agenda.title))
        if rn and an and rn[-1] == an[-1]:
            if len(rn) >= 2 and len(an) >= 2 and rn[0] == an[0]:
                return 0.95, "director_full_name"
            return 0.85, "director_surname"
        return 0.0, "director_mismatch"
    if rec.agenda_type is AgendaType.SAY_ON_PAY and is_annual_say_on_pay(rec) and pool_size == 1:
        return 0.95, "unique_say_on_pay"
    if rec.agenda_type is AgendaType.AUDITOR_RATIFICATION and pool_size == 1:
        return 0.95, "unique_auditor"
    return round(_jaccard(rec.proposal_desc, agenda.title), 4), "token_jaccard"


def _make_match(
    rec: NpxVoteRecord,
    *,
    matched: bool,
    agenda_id: str | None = None,
    proposal_number: str | None = None,
    score: float = 0.0,
    reason: str = "",
) -> AgendaMatch:
    return AgendaMatch(
        issuer_name=rec.issuer_name,
        cik=rec.cik,
        meeting_date=rec.meeting_date,
        agenda_type=rec.agenda_type,
        proposal_desc=rec.proposal_desc,
        kic_vote=rec.kic_vote,
        source_accession_number=getattr(rec, "source_accession_number", None),
        source_section=getattr(rec, "source_section", None),
        matched=matched,
        agenda_id=agenda_id,
        proposal_number=proposal_number,
        score=score,
        reason=reason,
    )


def match_npx_to_agendas(
    records: list[NpxVoteRecord],
    meeting: MeetingBundle,
    *,
    max_date_diff_days: int = 14,
    min_token_score: float = 0.35,
) -> list[AgendaMatch]:
    """주총 1건의 DEF 14A 안건 목록에 해당 회사의 N-PX 레코드를 결정론적으로 매칭한다."""
    results: list[AgendaMatch] = []
    for rec in records:
        if not _company_and_date_ok(rec, meeting, max_date_diff_days):
            results.append(_make_match(rec, matched=False, reason="company_or_date_mismatch"))
            continue
        cands = [a for a in meeting.agendas if a.agenda_type is rec.agenda_type]
        if not cands:
            results.append(_make_match(rec, matched=False, reason="no_same_type_agenda"))
            continue
        scored = sorted(
            ((_score_candidate(rec, a, len(cands)), a) for a in cands),
            key=lambda x: x[0][0],
            reverse=True,
        )
        (best_score, best_reason), best_ag = scored[0]
        second_score = scored[1][0][0] if len(scored) > 1 else 0.0
        if best_score < min_token_score or (len(scored) > 1 and best_score - second_score < 0.10):
            results.append(
                _make_match(rec, matched=False, score=best_score, reason="ambiguous_or_low_score")
            )
            continue
        results.append(
            _make_match(
                rec,
                matched=True,
                agenda_id=best_ag.agenda_id,
                proposal_number=best_ag.proposal_number,
                score=best_score,
                reason=best_reason,
            )
        )
    return results


def export_audit_sample_csv(
    matches: list[AgendaMatch],
    path: Path,
    *,
    sample_size: int = 100,
    seed: int = 2026,
) -> list[AgendaMatch]:
    """#7 수동 검수용 표본(기본 100건) CSV를 내보낸다."""
    pool = list(matches)
    random.Random(seed).shuffle(pool)
    picked = pool[: min(sample_size, len(pool))]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=_AUDIT_FIELDS)
        w.writeheader()
        for m in picked:
            row = {k: getattr(m, k, "") for k in _AUDIT_FIELDS}
            row["agenda_type"] = m.agenda_type.value
            row["kic_vote"] = m.kic_vote.value
            row["score"] = f"{m.score:.4f}"
            row["human_verified_correct"] = ""
            w.writerow({k: ("" if v is None else v) for k, v in row.items()})
    return picked


def evaluate_matching_accuracy(
    verifications: list[bool], *, target_pct: float = 95.0
) -> dict[str, Any]:
    """#7 완료 기준: 수동 확인 표본 정확도 >= 95% 판정."""
    total = len(verifications)
    correct = sum(bool(v) for v in verifications)
    acc = round(correct / total * 100.0, 2) if total else 0.0
    return {
        "total": total,
        "correct": correct,
        "accuracy_pct": acc,
        "target_pct": target_pct,
        "meets_target": total > 0 and acc >= target_pct,
    }
