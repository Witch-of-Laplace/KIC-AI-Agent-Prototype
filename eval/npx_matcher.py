"""이슈 #7: KIC N-PX 미국 발행사 필터링·DEF 14A 안건 매칭·미국 재집계·표본 100건 검증기.

원문에 없는 값은 만들지 않으며, 모호하거나 근거가 부족한 행은 `matched=False`로 남긴다.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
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
    r"every\s+(?:(?:one|two|three|1|2|3)\s+)?years?)\b",
    re.IGNORECASE,
)
_FREQ_SOP = re.compile(
    r"\b(?:frequency|every\s+(?:(?:one|two|three|1|2|3)\s+)?years?)\b", re.IGNORECASE
)
_TITLE_PREFIX = re.compile(r"^(?:mr|ms|mrs|dr|director|nominee)\.?\s+", re.IGNORECASE)
_NAME_SUFFIX = re.compile(r",?\s+(?:jr|sr|ii|iii|iv)\.?$", re.IGNORECASE)
_CORP_NOISE = re.compile(
    r"\b(?:inc|corp|corporation|co|ltd|limited|plc|llc|lp|holdings|group|the)\b\.?",
    re.IGNORECASE,
)
_ELECT_PREFIX = re.compile(r"^(?:elect(?:ion)?\s+(?:of\s+)?director(?:s)?\s*:?\s*)", re.IGNORECASE)
_ITEM_PREFIX = re.compile(
    r"^(?:(?:item|proposal)\s*)?\d{1,2}[a-z]?(?:\.\d{1,2})?\s*[:.\-–—)]\s*", re.IGNORECASE
)
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
SUBMISSIONS_BASE = "https://data.sec.gov/submissions/"
SUBMISSIONS_URL = SUBMISSIONS_BASE + "CIK{cik}.json"
_MISSING_DEF14A_RE = re.compile(r"DEF\s*14A.*(?:없습니다|not\s+found|missing)", re.IGNORECASE)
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
    "matched_agenda_title",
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
    folded = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    clean = re.sub(r"\([^)]*\)|[*†‡§]", "", folded).strip()
    clean = _ELECT_PREFIX.sub("", _ITEM_PREFIX.sub("", clean)).strip()
    clean = _NAME_SUFFIX.sub("", _TITLE_PREFIX.sub("", clean)).strip()
    return [t for t in re.findall(r"[a-z]+", clean.lower()) if len(t) > 1]


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(_WORD_RE.findall(a.lower())), set(_WORD_RE.findall(b.lower()))
    return (len(sa & sb) / len(sa | sb)) if (sa and sb) else 0.0


def _edgar_cache_path(cache_dir: Path, url: str) -> Path:
    key = hashlib.sha256(url.encode()).hexdigest()
    return cache_dir / key[:2] / key


def _older_submission_pages(raw: dict[str, Any], since: str | None) -> list[str]:
    files = raw.get("filings", {}).get("files", [])
    if not isinstance(files, list):
        return []
    return [
        str(p["name"])
        for p in files
        if isinstance(p, dict)
        and p.get("name")
        and (not since or not p.get("filingTo") or str(p["filingTo"]) >= since)
    ]


def has_def14a_in_submissions(
    raw: dict[str, Any], *, since: str | None = None, meeting_date: str | None = None
) -> bool:
    """SEC submissions JSON에 대상 기간(또는 주총일 이전 1년 윈도우) DEF 14A가 있는지 판정한다 (#88)."""
    cols = raw.get("filings", {}).get("recent")
    cols = cols if isinstance(cols, dict) else raw
    lo, hi = since, None
    if meeting_date:
        lo = (date.fromisoformat(meeting_date) - timedelta(days=365)).isoformat()
        hi = meeting_date
    return any(
        f == "DEF 14A" and (lo is None or str(d) >= lo) and (hi is None or str(d) <= hi)
        for f, d in zip(cols.get("form", []), cols.get("filingDate", []), strict=False)
    )


def _classify_submissions(
    ciks: set[str] | list[str],
    load_url: Any,
    *,
    since: str | None = None,
    meeting_dates: dict[str, str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    eligible, excluded, unknown = set(), set(), set()
    mdates = {normalize_cik(k): v for k, v in (meeting_dates or {}).items() if v}
    for cik in sorted({normalize_cik(c) for c in ciks if c}):
        mdate = mdates.get(cik)
        eff_since = (
            (date.fromisoformat(mdate) - timedelta(days=365)).isoformat() if mdate else since
        )
        raw = load_url(SUBMISSIONS_URL.format(cik=cik))
        if raw is None:
            unknown.add(cik)
            continue
        if has_def14a_in_submissions(raw, since=since, meeting_date=mdate):
            eligible.add(cik)
            continue
        # 424B2 대량 공시 발행사는 older page에 DEF 14A가 있을 수 있으므로 미확인 페이지는 unknown 유지
        incomplete = False
        for name in _older_submission_pages(raw, eff_since):
            older = load_url(SUBMISSIONS_BASE + name)
            if older is None:
                incomplete = True
            elif has_def14a_in_submissions(older, since=since, meeting_date=mdate):
                eligible.add(cik)
                break
        else:
            (unknown if incomplete else excluded).add(cik)
    return eligible, excluded, unknown


def load_def14a_eligibility_from_cache(
    ciks: set[str] | list[str],
    cache_dir: Path,
    *,
    since: str | None = None,
    meeting_dates: dict[str, str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """`data/cache/edgar/` 캐시로 (eligible, excluded, unknown) CIK를 분류한다 (#88)."""

    def _read(url: str) -> dict[str, Any] | None:
        p = _edgar_cache_path(cache_dir, url)
        try:
            return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
        except (OSError, ValueError):
            return None

    return _classify_submissions(ciks, _read, since=since, meeting_dates=meeting_dates)


def fetch_def14a_eligibility(
    ciks: set[str] | list[str],
    client: Any,
    *,
    since: str | None = None,
    meeting_dates: dict[str, str] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """EdgarClient로 submissions(캐시 우선·older page 포함)를 조회해 DEF 14A 대상을 가른다 (#88)."""

    def _fetch(url: str) -> dict[str, Any] | None:
        try:
            return json.loads(client.get(url, use_cache=True))
        except Exception:  # noqa: BLE001 — 단건 조회 실패는 unknown으로 격리
            return None

    return _classify_submissions(ciks, _fetch, since=since, meeting_dates=meeting_dates)


def load_non_def14a_ciks_from_batch_summary(summary_path: Path) -> set[str]:
    """`ingest batch`의 `summary.json`에서 DEF 14A 부재 실패 CIK를 추출한다 (#88)."""
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    out = {
        normalize_cik(str(r["cik"]))
        for r in data.get("companies", [])
        if r.get("status") == "failed"
        and r.get("cik")
        and _MISSING_DEF14A_RE.search(str(r.get("error") or ""))
    }
    for r in data.get("failures", []):
        head = str(r.get("key") or "").split("_", 1)[0]
        if head.isdigit() and _MISSING_DEF14A_RE.search(str(r.get("error") or "")):
            out.add(normalize_cik(head))
    return out


def is_us_npx_record(
    rec: NpxVoteRecord,
    *,
    us_ciks: set[str] | None = None,
    us_cusips: set[str] | None = None,
    exclude_ciks: set[str] | None = None,
) -> bool:
    """미국 상장(SEC 등록 CIK 또는 13F 미국 보유 CUSIP) 발행사 N-PX 레코드 여부."""
    if rec.cik:
        norm = normalize_cik(rec.cik)
        if exclude_ciks and norm in exclude_ciks:
            return False
        return us_ciks is None or norm in us_ciks
    return bool(rec.cusip and us_cusips and rec.cusip.upper() in us_cusips)


def filter_us_npx_records(
    records: list[NpxVoteRecord],
    *,
    holdings: list[HoldingRecord] | None = None,
    us_ciks: set[str] | None = None,
    exclude_ciks: set[str] | None = None,
) -> list[NpxVoteRecord]:
    """KIC N-PX 전체에서 미국 발행사 레코드만 선별한다 (비-DEF 14A 해외 발행사 제외 지원)."""
    us_cusips = {h.cusip.upper() for h in (holdings or [])}
    norm_us = {normalize_cik(c) for c in us_ciks} if us_ciks is not None else None
    norm_ex = {normalize_cik(c) for c in exclude_ciks} if exclude_ciks else None
    return [
        r
        for r in records
        if is_us_npx_record(r, us_ciks=norm_us, us_cusips=us_cusips, exclude_ciks=norm_ex)
    ]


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
    matched_agenda_title: str | None = None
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
    if (
        rec.agenda_type is AgendaType.SAY_ON_PAY
        and _FREQ_SOP.search(rec.proposal_desc)
        and agenda.extracted_facts.get("proposal_kind") == "say_on_frequency"
    ):
        return 0.95, "say_on_frequency"
    if rec.agenda_type is AgendaType.AUDITOR_RATIFICATION and pool_size == 1:
        return 0.95, "unique_auditor"
    return round(_jaccard(rec.proposal_desc, agenda.title), 4), "token_jaccard"


def _make_match(
    rec: NpxVoteRecord,
    *,
    matched: bool,
    agenda_id: str | None = None,
    proposal_number: str | None = None,
    matched_agenda_title: str | None = None,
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
        matched_agenda_title=matched_agenda_title,
        score=score,
        reason=reason,
    )


def _compatible_agenda_types(rec: NpxVoteRecord) -> set[AgendaType]:
    if rec.agenda_type is AgendaType.OTHER:
        return {AgendaType.OTHER, AgendaType.CHARTER_AMENDMENT}
    if rec.agenda_type is AgendaType.SAY_ON_PAY and not is_annual_say_on_pay(rec):
        return {AgendaType.SAY_ON_PAY, AgendaType.OTHER}
    return {rec.agenda_type}


def match_npx_to_agendas(
    records: list[NpxVoteRecord],
    meeting: MeetingBundle,
    *,
    max_date_diff_days: int = 45,
    min_token_score: float = 0.35,
) -> list[AgendaMatch]:
    """주총 1건의 DEF 14A 안건 목록에 해당 회사의 N-PX 레코드를 결정론적으로 매칭한다."""
    results: list[AgendaMatch] = []
    for rec in records:
        if not _company_and_date_ok(rec, meeting, max_date_diff_days):
            results.append(_make_match(rec, matched=False, reason="company_or_date_mismatch"))
            continue
        allowed = _compatible_agenda_types(rec)
        cands = [a for a in meeting.agendas if a.agenda_type in allowed]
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
        if best_score < min_token_score or (
            len(scored) > 1 and best_score - second_score < 0.10 - 1e-9
        ):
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
                matched_agenda_title=best_ag.title,
                score=best_score,
                reason=best_reason,
            )
        )
    return results


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv_cell(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in _CSV_FORMULA_PREFIXES:
        return f"'{val}"
    return "" if val is None else val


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
            w.writerow({k: _safe_csv_cell(v) for k, v in row.items()})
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


def score_audit_sample_csv(path: Path, *, target_pct: float = 95.0) -> dict[str, Any]:
    """수동 검수가 기입된 `npx_audit_100.csv`의 `human_verified_correct` 열을 읽어 정확도를 판정한다."""
    truthy = {"true", "1", "yes", "y", "o", "pass"}
    falsy = {"false", "0", "no", "n", "x", "fail"}
    verifications: list[bool] = []
    unverified = 0
    with path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            raw = str(row.get("human_verified_correct") or "").strip().lower()
            if not raw:
                unverified += 1
            elif raw in truthy:
                verifications.append(True)
            elif raw in falsy:
                verifications.append(False)
            else:
                raise ValueError(f"해석할 수 없는 human_verified_correct 값: {raw!r}")
    if not verifications:
        raise ValueError(f"{path}에 수동 검수(human_verified_correct)가 기입된 행이 없습니다")
    return {
        **evaluate_matching_accuracy(verifications, target_pct=target_pct),
        "unverified": unverified,
    }
