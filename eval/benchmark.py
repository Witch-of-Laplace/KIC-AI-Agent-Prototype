"""기획서 p.9 평가 하네스 (기준선 B0 / B1 / B2 / B2' / B3 · 소거 실험 · 누수 방지).

핵심 목표치 (기획서 p.2, p.9):
- 포착률 (Recall on KIC actual AGAINST votes) >= 90%
- 사람 검토 비중 (Tier 1 + Tier 2 비율) <= 60% (세부: Tier 1 심층 <= 20% + Tier 2 요약)
- Agent 기여 (B3 - B2') >= +10%p (같은 검색·규칙·검증, 계획·루프 유무만 비교)
- 근거 지지율 (주장 단위 사람 판정) >= 90%
- LLM 비용 절감 (사전 Tier로 Tier 3 탐색 생략): -45% (주총 1건 약 8.8천 -> 4.8천 원)
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import math
import re
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from kic_proxy_agent.schemas import AgendaType, MeetingBundle, Tier, VoteChoice


@dataclass(frozen=True)
class AblationConfig:
    """소거 실험(Ablation Study) 스위치 — 기획서 p.9 장치별 기여 측정."""

    name: str
    enable_planner: bool = True
    enable_auditor_repair: bool = True
    enable_lesson_memory: bool = True
    enable_pre_tier_skip: bool = True
    single_draft_sample: bool = False


# 기획서 p.9 기준선(+ B1+ 확장 규칙 기준선) + 소거 실험 프리셋
BASELINES: dict[str, str] = {
    "B0": "경영진 권고 그대로 (포착 0%)",
    "B1": "규칙 엔진만 (LLM 없음)",
    "B1+": "규칙 엔진 + 추출 피처 종합 (TSR·지지율·레드플래그·작년 선례, LLM 없음)",
    "B2": "설명서 통째 입력 단일 LLM 호출",
    "B2'": "같은 검색·규칙·검증, 계획·루프 없음 (고정 파이프라인, 1샘플 완화안)",
    "B3": "본 Agent (Planner + Investigator + Drafter + Auditor + Memory)",
}

B2_PRIME_CONFIG = AblationConfig(
    name="B2_prime",
    enable_planner=False,
    enable_auditor_repair=False,
    enable_lesson_memory=False,
    enable_pre_tier_skip=True,
    single_draft_sample=True,
)

ABLATION_PRESETS: list[AblationConfig] = [
    AblationConfig("B3_full", True, True, True, True),
    AblationConfig("B3_no_planner", False, True, True, True),
    AblationConfig("B3_no_auditor", True, False, True, True),
    AblationConfig("B3_no_lessons", True, True, False, True),
    AblationConfig("B3_no_pre_tier_skip", True, True, True, False),
]


@dataclass
class EvalCase:
    """평가용 단일 보수 안건(2026 N-PX 실제 KIC 투표 정답 포함)."""

    case_id: str
    ground_truth_kic_vote: VoteChoice
    predicted_tier: Tier
    predicted_vote: VoteChoice | None
    supported_claims: int = 1
    total_claims: int = 1
    llm_calls: int = 4  # 대형 LLM 호출 횟수 (비용 실측용)
    confidence: float = 1.0  # Auditor/Drafter 확신도 (0.0~1.0, #32 보정·곡선용)
    cost_krw: float = 0.0  # 실측 LLM 비용(원화, #33 비용·지연 측정용)


@dataclass
class EvalMetrics:
    """기준선별 평가 요약 지표 (기획서 p.9 전 항목)."""

    baseline_name: str
    total_cases: int
    actual_against_count: int
    against_recall_pct: float  # 목표 >= 90%
    human_review_rate_pct: float  # 목표 <= 60%
    tier1_rate_pct: float  # 목표 <= 20%
    citation_support_rate_pct: float  # 목표 >= 90%
    avg_llm_calls: float
    total_cost_krw: float = 0.0
    avg_cost_krw: float = 0.0


def compute_metrics(baseline_name: str, cases: list[EvalCase]) -> EvalMetrics:
    """기획서 p.9 목표치 산식 계산 (포착 = 규칙·레드 플래그·LLM 반대 신호의 합집합 OR)."""
    total = len(cases)
    if total == 0:
        return EvalMetrics(baseline_name, 0, 0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    actual_against = [c for c in cases if c.ground_truth_kic_vote == VoteChoice.AGAINST]
    caught = [
        c
        for c in actual_against
        if c.predicted_tier in (Tier.TIER_1, Tier.TIER_2) or c.predicted_vote == VoteChoice.AGAINST
    ]
    human_reviewed = [c for c in cases if c.predicted_tier in (Tier.TIER_1, Tier.TIER_2)]
    tier1_only = [c for c in cases if c.predicted_tier == Tier.TIER_1]

    total_claims = sum(c.total_claims for c in cases)
    supported_claims = sum(c.supported_claims for c in cases)
    avg_calls = sum(c.llm_calls for c in cases) / total
    total_cost = round(sum(c.cost_krw for c in cases), 4)
    avg_cost = round(total_cost / total, 4)

    recall = (len(caught) / len(actual_against) * 100.0) if actual_against else 0.0
    review_rate = len(human_reviewed) / total * 100.0
    tier1_rate = len(tier1_only) / total * 100.0
    cite_rate = (supported_claims / total_claims * 100.0) if total_claims else 0.0

    return EvalMetrics(
        baseline_name=baseline_name,
        total_cases=total,
        actual_against_count=len(actual_against),
        against_recall_pct=round(recall, 2),
        human_review_rate_pct=round(review_rate, 2),
        tier1_rate_pct=round(tier1_rate, 2),
        citation_support_rate_pct=round(cite_rate, 2),
        avg_llm_calls=round(avg_calls, 2),
        total_cost_krw=total_cost,
        avg_cost_krw=avg_cost,
    )


def compute_vote_metrics(cases: list[EvalCase]) -> dict[str, Any]:
    """Tier 상향의 공짜 포착 효과를 배제한 순수 투표(predicted_vote == AGAINST) Recall·Precision·F1."""
    total = len(cases)
    tp = sum(
        c.ground_truth_kic_vote == VoteChoice.AGAINST and c.predicted_vote == VoteChoice.AGAINST
        for c in cases
    )
    actual_ag = sum(c.ground_truth_kic_vote == VoteChoice.AGAINST for c in cases)
    pred_ag = sum(c.predicted_vote == VoteChoice.AGAINST for c in cases)
    correct = sum(c.predicted_vote == c.ground_truth_kic_vote for c in cases)
    rec = (tp / actual_ag * 100.0) if actual_ag else 0.0
    prec = (tp / pred_ag * 100.0) if pred_ag else 0.0
    f1 = (2.0 * rec * prec / (rec + prec)) if (rec + prec) > 0 else 0.0
    return {
        "vote_against_recall_pct": round(rec, 2),
        "vote_against_precision_pct": round(prec, 2),
        "vote_against_f1_pct": round(f1, 2),
        "vote_accuracy_pct": round(correct / total * 100.0, 2) if total else 0.0,
        "predicted_against_count": pred_ag,
    }


def compute_base_rate_adjusted_metrics(
    cases: list[EvalCase], *, actual_against_base_rate: float = 0.0969
) -> dict[str, Any]:
    """50:50 층화 표본 결과를 실제 KIC 2026 보수 반대 기저율(9.69%)로 가중 환산한다."""
    ag = [c for c in cases if c.ground_truth_kic_vote == VoteChoice.AGAINST]
    fo = [c for c in cases if c.ground_truth_kic_vote != VoteChoice.AGAINST]
    p = min(1.0, max(0.0, float(actual_against_base_rate)))
    ag_rev = (
        sum(c.predicted_tier in (Tier.TIER_1, Tier.TIER_2) for c in ag) / len(ag) * 100.0
        if ag
        else 0.0
    )
    fo_rev = (
        sum(c.predicted_tier in (Tier.TIER_1, Tier.TIER_2) for c in fo) / len(fo) * 100.0
        if fo
        else 0.0
    )
    ag_t1 = sum(c.predicted_tier == Tier.TIER_1 for c in ag) / len(ag) * 100.0 if ag else 0.0
    fo_t1 = sum(c.predicted_tier == Tier.TIER_1 for c in fo) / len(fo) * 100.0 if fo else 0.0
    exp_rev = round(p * ag_rev + (1.0 - p) * fo_rev, 2) if (ag and fo) else 0.0
    exp_t1 = round(p * ag_t1 + (1.0 - p) * fo_t1, 2) if (ag and fo) else 0.0
    return {
        "base_rate_pct": round(p * 100.0, 2),
        "against_review_rate_pct": round(ag_rev, 2),
        "for_review_rate_pct": round(fo_rev, 2),
        "against_tier1_rate_pct": round(ag_t1, 2),
        "for_tier1_rate_pct": round(fo_t1, 2),
        "expected_human_review_rate_pct": exp_rev,
        "expected_tier1_rate_pct": exp_t1,
        "meets_review_le_60": bool(ag and fo and exp_rev <= 60.0),
        "meets_tier1_le_20": bool(ag and fo and exp_t1 <= 20.0),
    }


def wilson_ci_pct(successes: int, total: int, z: float = 1.959964) -> list[float]:
    """이항 비율의 95% Wilson score 신뢰구간([하한%, 상한%])을 반환한다."""
    if total <= 0:
        return [0.0, 0.0]
    p, z2 = successes / total, z * z
    den = 1.0 + z2 / total
    ctr = (p + z2 / (2.0 * total)) / den
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * total)) / total)) / den
    return [round(max(0.0, (ctr - half) * 100.0), 2), round(min(100.0, (ctr + half) * 100.0), 2)]


@dataclass(frozen=True)
class CalibrationBin:
    """확신도 구간별 보정 통계 (기획서 p.9, #32)."""

    lower: float
    upper: float
    count: int
    mean_confidence: float
    empirical_accuracy: float
    gap: float


@dataclass(frozen=True)
class CalibrationReport:
    """Expected Calibration Error(ECE) 및 확신도 구간별 보정 리포트 (#32)."""

    total_cases: int
    ece: float
    mean_confidence: float
    overall_accuracy: float
    bins: list[CalibrationBin] = field(default_factory=list)


@dataclass(frozen=True)
class ReviewRecallPoint:
    """확신도 임계치별 검토량(Human Review %)–포착률(AGAINST Recall %) 곡선 지점 (#32)."""

    confidence_threshold: float
    human_review_rate_pct: float
    against_recall_pct: float
    reviewed_count: int
    caught_against_count: int


def compute_confidence_calibration(
    cases: list[EvalCase], *, num_bins: int = 5
) -> CalibrationReport:
    """확신도 구간별 정확도와 Expected Calibration Error(ECE)를 계산한다 (#32)."""
    n_bins = max(1, num_bins)
    total = len(cases)
    if total == 0:
        return CalibrationReport(0, 0.0, 0.0, 0.0, [])

    buckets: list[list[tuple[float, float]]] = [[] for _ in range(n_bins)]
    sum_conf = 0.0
    sum_acc = 0.0
    for c in cases:
        conf = min(1.0, max(0.0, float(c.confidence)))
        acc = (
            1.0
            if (c.predicted_vote is not None and c.predicted_vote == c.ground_truth_kic_vote)
            else 0.0
        )
        idx = min(n_bins - 1, int(conf * n_bins))
        buckets[idx].append((conf, acc))
        sum_conf += conf
        sum_acc += acc

    bins: list[CalibrationBin] = []
    ece = 0.0
    for b, items in enumerate(buckets):
        lo, hi = round(b / n_bins, 4), round((b + 1) / n_bins, 4)
        if not items:
            bins.append(CalibrationBin(lo, hi, 0, 0.0, 0.0, 0.0))
            continue
        mean_c = sum(x[0] for x in items) / len(items)
        emp_acc = sum(x[1] for x in items) / len(items)
        gap = abs(emp_acc - mean_c)
        ece += (len(items) / total) * gap
        bins.append(
            CalibrationBin(lo, hi, len(items), round(mean_c, 4), round(emp_acc, 4), round(gap, 4))
        )

    return CalibrationReport(
        total_cases=total,
        ece=round(ece, 4),
        mean_confidence=round(sum_conf / total, 4),
        overall_accuracy=round(sum_acc / total, 4),
        bins=bins,
    )


DEFAULT_CONFIDENCE_THRESHOLDS: tuple[float, ...] = (0.0, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 1.01)


def compute_review_recall_curve(
    cases: list[EvalCase],
    *,
    thresholds: list[float] | tuple[float, ...] = DEFAULT_CONFIDENCE_THRESHOLDS,
    include_tier_policy: bool = True,
) -> list[ReviewRecallPoint]:
    """확신도 임계치별 검토량–포착률 곡선을 산출한다 (임계치 미만이면 사람 검토로 상향, #32)."""
    total = len(cases)
    actual_against = [c for c in cases if c.ground_truth_kic_vote == VoteChoice.AGAINST]
    pts: list[ReviewRecallPoint] = []
    for tau in sorted(thresholds):
        if total == 0:
            pts.append(ReviewRecallPoint(round(tau, 4), 0.0, 0.0, 0, 0))
            continue

        def _is_reviewed(c: EvalCase, cutoff: float = tau) -> bool:
            by_tier = include_tier_policy and c.predicted_tier in (Tier.TIER_1, Tier.TIER_2)
            return by_tier or (float(c.confidence) < cutoff)

        reviewed = [c for c in cases if _is_reviewed(c)]
        caught = [
            c
            for c in actual_against
            if _is_reviewed(c) or (include_tier_policy and c.predicted_vote == VoteChoice.AGAINST)
        ]
        rev_rate = round(len(reviewed) / total * 100.0, 2)
        rec_rate = round((len(caught) / len(actual_against) * 100.0) if actual_against else 0.0, 2)
        pts.append(ReviewRecallPoint(round(tau, 4), rev_rate, rec_rate, len(reviewed), len(caught)))
    return pts


def estimate_cost_reduction_pct(baseline_calls: float, agent_calls: float) -> float:
    """사전 Tier로 Tier 3 탐색 생략에 따른 대형 LLM 호출 절감률(%) 계산."""
    if baseline_calls <= 0:
        return 0.0
    return round(((baseline_calls - agent_calls) / baseline_calls) * 100.0, 2)


_EDGAR_STATE_RE = re.compile(r"/[A-Z]{2,4}/?$")
_LEGAL_ONLY_RE = re.compile(
    r"(?:\s*\([^)]*\)|\s*,?\s*(?:&\s*)?\b(?:inc|corp|corporation|company|co|ltd|limited|plc|llc|lp|com)\b\.?)+$",
    re.IGNORECASE,
)
_CORP_SUFFIX_RE = re.compile(
    r"(?:\s*\([^)]*\)|\s*,?\s*(?:&\s*)?\b(?:inc|corp|corporation|company|co|ltd|limited|plc|llc|lp|holdings|group|com)\b\.?)+$",
    re.IGNORECASE,
)
_BRAND_TAIL_RE = re.compile(
    r"(?:\s*,?\s*\b(?:technologies|technology|scientific|networks|systems|semiconductor|pharmaceuticals|international|financial|services|partners|bancorp|trust)\b\.?)+$",
    re.IGNORECASE,
)
_GENERIC_BRAND_STEMS = frozenset(
    [
        "advanced",
        "american",
        "atlantic",
        "axis",
        "capital",
        "central",
        "commercial",
        "consolidated",
        "digital",
        "eastern",
        "energy",
        "ever",
        "first",
        "general",
        "global",
        "health",
        "industrial",
        "match",
        "national",
        "northern",
        "pacific",
        "public",
        "pure",
        "southern",
        "standard",
        "united",
        "universal",
        "western",
    ]
)
_AMBIGUOUS_2CHAR_TICKERS = frozenset(
    [
        "AM",
        "AN",
        "AS",
        "AT",
        "BE",
        "BY",
        "DO",
        "EL",
        "GO",
        "HE",
        "IF",
        "IN",
        "IS",
        "IT",
        "ME",
        "MY",
        "NO",
        "OF",
        "ON",
        "OR",
        "SO",
        "TO",
        "UP",
        "US",
        "WE",
    ]
)
_TITLE_CUT_RE = re.compile(
    r"\b(?:(?:co[\s-]+)?(?:chairman|chair|president|chief|executive|officer|ceo|cfo|coo|cto|"
    r"founder|principal|managing)|former|vice|senior|evp|svp|board|director|interim|acting|"
    r"technoking)\b",
    re.IGNORECASE,
)
_NAME_SUFFIX_RE = re.compile(
    r"(?:,\s*|\s+)(?:M\.?D\.?|Ph\.?D\.?|J\.?D\.?|M\.?B\.?A\.?|C\.?P\.?A\.?|Esq\.?|Jr\.?|Sr\.?|II|III|IV)(?=\b|[.,\s]|$)",
    re.IGNORECASE,
)
_SURNAME_PARTICLES = frozenset(
    {"van", "von", "de", "del", "della", "la", "le", "di", "da", "st", "st."}
)
_AMBIGUOUS_SURNAMES = frozenset(
    {
        "april",
        "august",
        "banks",
        "base",
        "bell",
        "best",
        "black",
        "blue",
        "board",
        "bond",
        "brown",
        "case",
        "cash",
        "chair",
        "cross",
        "east",
        "fair",
        "field",
        "ford",
        "gold",
        "good",
        "grant",
        "gray",
        "green",
        "grey",
        "gross",
        "hall",
        "head",
        "high",
        "hill",
        "july",
        "june",
        "king",
        "lake",
        "lane",
        "lead",
        "long",
        "major",
        "march",
        "mark",
        "north",
        "page",
        "park",
        "power",
        "price",
        "real",
        "rice",
        "rich",
        "right",
        "rose",
        "sharp",
        "short",
        "silver",
        "smart",
        "snow",
        "south",
        "star",
        "steel",
        "stock",
        "stone",
        "strong",
        "swift",
        "tower",
        "ward",
        "well",
        "west",
        "white",
        "will",
        "wolf",
        "wood",
        "woods",
        "young",
    }
)
_HONORIFIC_RE = re.compile(r"^(?:mr|ms|mrs|dr|prof)\.?\s+", re.IGNORECASE)
_URL_RE = re.compile(
    r"(?:https?://[^\s<>\"')]+|(?<!\w)(?:www|ir|investors?)\.[A-Za-z0-9-]+\.[A-Za-z]{2,}(?:\.[A-Za-z]{2,})?(?:/[^\s<>\"')]*)?)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_ACCESSION_RE = re.compile(r"\b\d{10}-\d{2}-\d{6}\b")
_YEAR_202X_RE = re.compile(r"(?<!\d)20(2[0-9])(?!\d)")
_PROTECTED_FACT_KEYS = frozenset(
    [
        "proposal_kind",
        "doc_id",
        "doc_ids",
        "footnote_doc_ids",
        "table_doc_id",
        "owner_doc_id",
        "source_doc_ids",
        "confidence",
        "status",
        "source",
        "kind",
        "key",
        "rule_id",
    ]
)


def _has_url_hint(text: str) -> bool:
    return (
        "http" in text
        or "HTTP" in text
        or "www." in text
        or "WWW." in text
        or " ir." in text
        or "\nir." in text
        or "(ir." in text
        or "investor." in text
        or "investors." in text
    )


def _compile_ticker_regex(ticker: str) -> tuple[re.Pattern[str], bool] | None:
    """티커 정규식을 컴파일한다. 1글자·일반 영단어 2글자 티커는 거래소/괄호 문맥만 매칭."""
    t = ticker.strip()
    if not t:
        return None
    if len(t) == 1 or t.upper() in _AMBIGUOUS_2CHAR_TICKERS:
        pat = re.compile(
            rf"((?:\(|(?:NYSE|NASDAQ|Nasdaq|AMEX|ticker|symbol|trading\s+symbol)[:\s\"'“”(\[]+)){re.escape(t)}(?=\)|\s|$|[,.;:\"”'\]])"
        )
        return pat, True
    return re.compile(rf"(?<!\w){re.escape(t)}(?!\w)"), False


def _company_aliases(company_name: str) -> list[str]:
    """기업명 원문과 EDGAR 법인·주코드·업종 접미사 제거 약칭을 긴 순 반환."""
    raw = company_name.strip()
    if not raw:
        return []
    aliases: list[str] = [raw]
    cleaned = _EDGAR_STATE_RE.sub("", raw).strip(" ,.-&")
    no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", cleaned or raw).strip(" ,.-&")
    legal_only = _LEGAL_ONLY_RE.sub("", no_paren or raw).strip(" ,.-&")
    core = _CORP_SUFFIX_RE.sub("", no_paren or raw).strip(" ,.-&")
    brand = _BRAND_TAIL_RE.sub("", core).strip(" ,.-&")
    for cand, min_len, check_generic in (
        (cleaned, 1, False),
        (no_paren, 1, False),
        (legal_only, 3, True),
        (core, 3, True),
        (brand, 4, True),
    ):
        if len(cand) >= min_len and cand not in aliases:
            if check_generic and cand.lower() in _GENERIC_BRAND_STEMS:
                continue
            aliases.append(cand)
    return sorted(aliases, key=len, reverse=True)


def _clean_person_name(raw: str) -> str:
    """직함·경칭·학위 접미사를 걷어낸 순수 인명(2단어 이상)."""
    text = re.sub(r"\s+", " ", raw).strip()
    if m := _TITLE_CUT_RE.search(text):
        text = text[: m.start()]
    text = _NAME_SUFFIX_RE.sub("", text)
    text = _HONORIFIC_RE.sub("", text).strip(" ,;:-()")
    parts = [p.strip(",") for p in text.split() if len(p.strip(".,")) >= 1]
    return " ".join(parts) if len(parts) >= 2 else ""


def _extract_executive_names(meeting: MeetingBundle) -> list[str]:
    """XBRL PEO 대조 및 SCT 표 행에서 중복 없는 임원 실명 목록을 추출한다."""
    raw_names = [p.name for p in meeting.xbrl_reconciliation.peo_reconciliations if p.name]
    for ag in meeting.agendas:
        sct = ag.extracted_facts.get("sct")
        rows = ((sct.get("extraction") or {}).get("rows") or []) if isinstance(sct, dict) else []
        raw_names.extend(
            r["name"] for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)
        )
    return list(dict.fromkeys(c for r in raw_names if (c := _clean_person_name(r))))


def _escape_person(term: str) -> str:
    return re.sub(r"['’]", "['’]", re.escape(term))


def _compile_people_regex(names: list[str]) -> re.Pattern[str] | None:
    """임원 실명 변형(전체명·First Last·경칭+성·비모호 단독 성)을 단일 정규식으로 컴파일한다."""
    ci_terms: list[str] = []
    honorific_lasts: list[str] = []
    standalone_lasts: list[str] = []
    for name in names:
        toks = [t.strip(",") for t in name.split() if t.strip(",")]
        if len(toks) < 2:
            continue
        ci_terms.append(_escape_person(name))
        last = toks[-1]
        compound_last = (
            f"{toks[-2]} {last}"
            if len(toks) >= 3 and toks[-2].lower() in _SURNAME_PARTICLES
            else None
        )
        if len(toks) >= 3:
            ci_terms.append(_escape_person(f"{toks[0]} {compound_last or last}"))
        if len(last) >= 3:
            honorific_lasts.append(_escape_person(compound_last or last))
        if compound_last and len(last) >= 4:
            standalone_lasts.append(_escape_person(compound_last))
        if len(last) >= 4 and last[0].isupper() and last.lower() not in _AMBIGUOUS_SURNAMES:
            standalone_lasts.append(_escape_person(last))
    branches: list[str] = []
    ci_parts = sorted(set(ci_terms), key=lambda s: (-len(s), s))
    if honorific_lasts:
        ordered_lasts = sorted(set(honorific_lasts), key=lambda s: (-len(s), s))
        ci_parts.append(rf"(?:Mr|Ms|Mrs|Dr)\.?\s+(?:{'|'.join(ordered_lasts)})")
    if ci_parts:
        branches.append(rf"(?i:{'|'.join(ci_parts)})")
    if standalone_lasts:
        ordered_standalone = sorted(set(standalone_lasts), key=lambda s: (-len(s), s))
        branches.append(rf"(?:{'|'.join(ordered_standalone)})")
    return re.compile(rf"(?<!\w)(?:{'|'.join(branches)})(?!\w)") if branches else None


def anonymize_meeting_for_eval(
    meeting: MeetingBundle, *, mask_people: bool = True
) -> MeetingBundle:
    """누수 방지(기획서 p.9): 기업명(EDGAR 약칭)·티커·URL/이메일·임원명·연도·선례·정답을 마스킹한다."""
    masked_name, masked_ticker, masked_cik = "[COMPANY_MASKED]", "[TICKER]", "[CIK_MASKED]"
    aliases = _company_aliases(meeting.company_name)
    company_re = (
        re.compile(rf"(?<!\w)(?:{'|'.join(re.escape(a) for a in aliases)})(?!\w)", re.IGNORECASE)
        if aliases
        else None
    )
    ticker_spec = _compile_ticker_regex(meeting.ticker)
    people_re = _compile_people_regex(_extract_executive_names(meeting)) if mask_people else None
    cik_digits = "".join(ch for ch in meeting.cik if ch.isdigit())
    cik_re = re.compile(rf"(?<!\d){re.escape(cik_digits.zfill(10))}(?!\d)") if cik_digits else None
    cik_short = cik_digits.lstrip("0")
    cik_ctx_re = (
        re.compile(rf"(?i)(\bCIK\s*[:#]?\s*|/data/)0*{re.escape(cik_short)}(?!\d)")
        if cik_short
        else None
    )

    def _mask(text: str) -> str:
        out = text
        if _has_url_hint(out):
            out = _URL_RE.sub("[URL_MASKED]", out)
        if "@" in out:
            out = _EMAIL_RE.sub("[EMAIL_MASKED]", out)
        if "-" in out:
            out = _ACCESSION_RE.sub("[ACCESSION_MASKED]", out)
        if cik_re is not None:
            out = cik_re.sub("[CIK_MASKED]", out)
        if cik_ctx_re is not None:
            out = cik_ctx_re.sub(r"\1[CIK_MASKED]", out)
        if company_re is not None:
            out = company_re.sub(masked_name, out)
        if ticker_spec is not None:
            t_re, contextual = ticker_spec
            out = t_re.sub(r"\1" + masked_ticker if contextual else masked_ticker, out)
        if people_re is not None:
            out = people_re.sub("[EXEC_MASKED]", out)
        return _YEAR_202X_RE.sub("20XX", out) if "202" in out else out

    # #161 근거 조각의 접수번호(CIK 포함)·연도가 doc_id에 남지 않도록 doc_id·source_doc_ids를 함께 마스킹
    doc_id_map: dict[str, str] = {}
    used_doc_ids: set[str] = set()
    acc_seq = 0
    for d in meeting.documents:
        did = d.doc_id
        if _ACCESSION_RE.search(did):
            acc_seq += 1
            did = _ACCESSION_RE.sub(str(acc_seq), did)
        if cik_re is not None:
            did = cik_re.sub("CIK", did)
        if "202" in did:
            did = _YEAR_202X_RE.sub("20XX", did)
        cand, n = did, 2
        while cand in used_doc_ids:
            cand, n = f"{did}-{n}", n + 1
        used_doc_ids.add(cand)
        if cand != d.doc_id:
            doc_id_map[d.doc_id] = cand

    def _remap_doc_ids(val: Any) -> Any:
        if isinstance(val, str):
            return doc_id_map.get(val, val)
        if isinstance(val, list):
            return [_remap_doc_ids(x) for x in val]
        if isinstance(val, dict):
            return {k: _remap_doc_ids(v) for k, v in val.items()}
        return val

    def _mask_val(v: Any, key: str = "") -> Any:
        if key in _PROTECTED_FACT_KEYS:
            return _remap_doc_ids(v) if doc_id_map else v
        if isinstance(v, str):
            return _mask(v)
        if isinstance(v, list):
            return [_mask_val(x) for x in v]
        if isinstance(v, dict):
            return {k: _mask_val(val, k) for k, val in v.items()}
        return v

    new_docs = [
        d.model_copy(
            update={
                "doc_id": doc_id_map.get(d.doc_id, d.doc_id),
                "text": _mask(d.text),
                "section": _mask(d.section),
            }
        )
        for d in meeting.documents
    ]
    new_agendas = [
        a.model_copy(
            update={
                "title": _mask(a.title),
                "source_doc_ids": [doc_id_map.get(did, did) for did in a.source_doc_ids],
                "extracted_facts": {k: _mask_val(v, k) for k, v in a.extracted_facts.items()},
            }
        )
        for a in meeting.agendas
    ]
    new_priors = [
        p.model_copy(
            update={
                "precedent_id": _mask(p.precedent_id),
                "company_cik": masked_cik if p.company_cik else p.company_cik,
                "company_name": masked_name,
                "rationale": _mask(p.rationale),
            }
        )
        for p in meeting.prior_kic_votes
    ]
    xbrl = meeting.xbrl_reconciliation
    new_xbrl = xbrl.model_copy(
        update={
            "peo_reconciliations": [
                pr.model_copy(
                    update={
                        "name": _mask(pr.name) if pr.name else None,
                        "member": f"[MEMBER_{i}]" if pr.member else None,
                        "missing_reason": _mask(pr.missing_reason) if pr.missing_reason else None,
                    }
                )
                for i, pr in enumerate(xbrl.peo_reconciliations, start=1)
            ],
            "missing_reason": _mask(xbrl.missing_reason) if xbrl.missing_reason else None,
        }
    )
    return meeting.model_copy(
        update={
            "meeting_id": "MTG-MASKED",
            "cik": masked_cik if meeting.cik else meeting.cik,
            "company_name": masked_name,
            "ticker": masked_ticker,
            "meeting_date": "20XX-MM-DD",
            "filing_url": "https://www.sec.gov/Archives/edgar/data/[MASKED]/def14a.htm",
            "filing_hash": "sha256:masked",
            "collected_at": "20XX-01-01T00:00:00Z",
            "xbrl_reconciliation": new_xbrl,
            "documents": new_docs,
            "agendas": new_agendas,
            "prior_kic_votes": new_priors,
            "ground_truth_npx_votes": {},
        }
    )


def _collect_fact_strings(val: Any, key: str = "") -> list[str]:
    if key in _PROTECTED_FACT_KEYS or key in (
        "extraction",
        "fact_sources",
        "tsr_sources",
        "ceo_pay_sources",
    ):
        return []
    if isinstance(val, str):
        return [val]
    if isinstance(val, list):
        return [s for item in val for s in _collect_fact_strings(item)]
    if isinstance(val, dict):
        return [s for k, v in val.items() for s in _collect_fact_strings(v, k)]
    return []


def audit_anonymization_leaks(
    raw: MeetingBundle, anon: MeetingBundle, *, check_people: bool = True
) -> list[str]:
    """익명화된 MeetingBundle에 기업 약칭·티커·연도·URL·이메일·PEO 실명·정답 누수가 남았는지 점검한다."""
    leaks: list[str] = ["ground_truth_npx_votes_present"] if anon.ground_truth_npx_votes else []
    doc_text = "\n".join(d.text for d in anon.documents)
    parts = [
        anon.meeting_id,
        anon.cik,
        anon.company_name,
        anon.ticker,
        anon.meeting_date,
        anon.filing_url,
        doc_text,
    ]
    parts += [d.section for d in anon.documents] + [a.title for a in anon.agendas]
    parts += [s for a in anon.agendas for s in _collect_fact_strings(a.extracted_facts)]
    parts += [p.name for p in anon.xbrl_reconciliation.peo_reconciliations if p.name]
    for pr in anon.prior_kic_votes:
        parts.extend(
            x for x in (pr.precedent_id, pr.company_cik, pr.company_name, pr.rationale) if x
        )
    corpus = "\n".join(parts)
    id_corpus = "\n".join(d.doc_id for d in anon.documents)
    id_and_text = f"{corpus}\n{id_corpus}"
    if "202" in id_and_text and _YEAR_202X_RE.search(id_and_text):
        leaks.append("year_202x_leak")
    if "-" in id_and_text and _ACCESSION_RE.search(id_and_text):
        leaks.append("accession_leak")
    cik_digits = "".join(ch for ch in raw.cik if ch.isdigit())
    cik_short = cik_digits.lstrip("0")
    if cik_digits and (
        re.search(rf"(?<!\d){re.escape(cik_digits.zfill(10))}(?!\d)", id_and_text)
        or (
            cik_short
            and re.search(rf"(?i)(?:\bCIK\s*[:#]?\s*|/data/)0*{re.escape(cik_short)}(?!\d)", corpus)
        )
    ):
        leaks.append("cik_leak")
    if alias := next(
        (
            a
            for a in _company_aliases(raw.company_name)
            if re.search(rf"(?<!\w){re.escape(a)}(?!\w)", corpus, re.IGNORECASE)
        ),
        None,
    ):
        leaks.append(f"company_alias:{alias}")
    ticker_spec = _compile_ticker_regex(raw.ticker)
    if ticker_spec is not None and ticker_spec[0].search(corpus):
        leaks.append(f"ticker:{raw.ticker.strip()}")
    if _has_url_hint(doc_text) and _URL_RE.search(doc_text):
        leaks.append("url_in_docs")
    if "@" in doc_text and _EMAIL_RE.search(doc_text):
        leaks.append("email_in_docs")
    if check_people:
        people_re = _compile_people_regex(_extract_executive_names(raw))
        if people_re is not None and (m := people_re.search(corpus)):
            leaks.append(f"exec_name:{m.group(0)}")
    return leaks


def _find_sct_peo_pair(facts: dict[str, Any]) -> tuple[str, int, float, float] | None:
    """다중 PEO 공시에서 ceo_pay_yoy_pct가 비었을 때 SCT 행의 현직 PEO 연속 2개년을 찾는다."""
    sct = facts.get("sct")
    rows = ((sct.get("extraction") or {}).get("rows") or []) if isinstance(sct, dict) else []
    by_name: dict[str, dict[int, float]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        name, yr, tot = (
            str(row.get("name") or ""),
            row.get("year"),
            (row.get("values") or {}).get("total"),
        )
        if name and isinstance(yr, int) and isinstance(tot, dict) and tot.get("amount") is not None:
            by_name.setdefault(name, {})[yr] = float(tot["amount"])
    cands = [
        (max(yrs), name, yrs[max(yrs)], yrs[max(yrs) - 1])
        for name, yrs in by_name.items()
        if "former" not in name.lower()
        and ("chief executive" in name.lower() or re.search(r"\bceo\b", name.lower()))
        and (max(yrs) - 1) in yrs
        and yrs[max(yrs) - 1] > 0
    ]
    if not cands:
        return None
    yr, name, curr, prev = max(cands)
    return name, yr, curr, prev


def is_perturbable_meeting(meeting: MeetingBundle) -> bool:
    """주총 내 보수 YoY 수치 교란이 실제로 가능한 안건이 존재하는지 확인한다."""
    return any(
        a.extracted_facts.get("ceo_pay_yoy_pct") is not None
        or (
            a.agenda_type == AgendaType.SAY_ON_PAY
            and _find_sct_peo_pair(a.extracted_facts) is not None
        )
        for a in meeting.agendas
    )


def perturb_compensation_yoy(
    meeting: MeetingBundle, *, delta_yoy_pct: float = 35.0, target_yoy_pct: float | None = None
) -> MeetingBundle:
    """누수 방지 수치 교란 대조(50건, 기획서 p.9): 보수 YoY·SCT·XBRL·원문 표 금액/비율을 일관 교란한다."""
    new_agendas, pct_reps, dollar_reps, xbrl_ups = [], {}, [], []
    for agenda in meeting.agendas:
        facts = copy.deepcopy(agenda.extracted_facts)
        old_yoy = old_curr = prev_usd = row_name = row_year = None
        if facts.get("ceo_pay_yoy_pct") is not None:
            old_yoy = float(facts["ceo_pay_yoy_pct"])
            prev_usd = float(facts["ceo_pay_prev_usd"]) if facts.get("ceo_pay_prev_usd") else None
            old_curr = (
                float(facts["ceo_pay_curr_usd"])
                if facts.get("ceo_pay_curr_usd") is not None
                else None
            )
        elif agenda.agenda_type == AgendaType.SAY_ON_PAY and (pair := _find_sct_peo_pair(facts)):
            row_name, row_year, old_curr, prev_usd = pair
            old_yoy = round((old_curr - prev_usd) / prev_usd * 100.0, 2)
            facts["ceo_pay_prev_usd"] = prev_usd

        if old_yoy is not None:
            new_yoy = round(
                float(target_yoy_pct) if target_yoy_pct is not None else old_yoy + delta_yoy_pct, 2
            )
            new_curr: float | None = None
            if prev_usd and prev_usd > 0:
                raw_curr = round(prev_usd * (1.0 + new_yoy / 100.0), 2)
                if raw_curr <= 0.0:
                    new_curr, new_yoy = 0.0, -100.0
                else:
                    new_curr = raw_curr
            facts["ceo_pay_yoy_pct"] = new_yoy
            if new_curr is not None:
                facts["ceo_pay_curr_usd"] = new_curr
            if old_curr is not None and new_curr is not None:
                xbrl_ups.append((old_curr, new_curr))
                if old_curr >= 100_000:
                    dollar_reps.append((old_curr, new_curr))
                if isinstance(sct := facts.get("sct"), dict):
                    if (
                        sct.get("peo_total_usd") is not None
                        and abs(float(sct["peo_total_usd"]) - old_curr) <= 1.0
                    ):
                        sct["peo_total_usd"] = new_curr
                    for row in (sct.get("extraction") or {}).get("rows") or []:
                        if (
                            not isinstance(row, dict)
                            or (row_name and row.get("name") != row_name)
                            or (row_year is not None and row.get("year") != row_year)
                        ):
                            continue
                        tot = (row.get("values") or {}).get("total")
                        if (
                            isinstance(tot, dict)
                            and tot.get("amount") is not None
                            and abs(float(tot["amount"]) - old_curr) <= 1.0
                        ):
                            tot["amount"] = new_curr
                            if isinstance(tot.get("raw"), str):
                                tot["raw"] = f"${round(new_curr):,}"
            s1, s2 = re.escape(f"{abs(old_yoy):.1f}"), re.escape(f"{abs(old_yoy):.2f}")
            pct_alt = s1 if s1 == s2 else f"(?:{s2}|{s1})"
            pat = re.compile(rf"(?<!\d)([+-]?){pct_alt}%")
            for doc_id in agenda.source_doc_ids:
                pct_reps[doc_id] = (pat, new_yoy)
        new_agendas.append(agenda.model_copy(update={"extracted_facts": facts}))

    xbrl = meeting.xbrl_reconciliation
    if xbrl_ups and xbrl.status == "matched":
        x_upd: dict[str, Any] = {"peo_reconciliations": list(xbrl.peo_reconciliations)}
        for old_c, new_c in xbrl_ups:
            if (
                xbrl.ceo_total_comp_sct_usd is not None
                and abs(xbrl.ceo_total_comp_sct_usd - old_c) <= 1000.0
            ):
                x_upd["ceo_total_comp_sct_usd"] = new_c
                if xbrl.ceo_total_comp_xbrl_usd is not None:
                    x_upd["ceo_total_comp_xbrl_usd"] = new_c
            x_upd["peo_reconciliations"] = [
                pr.model_copy(
                    update={
                        "sct_usd": new_c,
                        "xbrl_usd": new_c if pr.xbrl_usd is not None else None,
                    }
                )
                if (
                    pr.status == "matched"
                    and pr.sct_usd is not None
                    and abs(pr.sct_usd - old_c) <= 1000.0
                )
                else pr
                for pr in x_upd["peo_reconciliations"]
            ]
        xbrl = xbrl.model_copy(update=x_upd)

    dollar_pats = [
        (
            s_old := f"{round(old_c):,}",
            re.compile(rf"(?<!\d){re.escape(s_old)}(?!\d)"),
            f"{round(new_c):,}",
        )
        for old_c, new_c in dollar_reps
    ]
    new_docs = []
    for doc in meeting.documents:
        text = doc.text
        if doc.doc_id in pct_reps:
            pat, new_yoy = pct_reps[doc.doc_id]
            text = pat.sub(lambda m, v=new_yoy: f"{v:+.1f}%" if m.group(1) else f"{v:.1f}%", text)
        for needle, d_pat, d_rep in dollar_pats:
            if needle in text:
                text = d_pat.sub(d_rep, text)
        new_docs.append(doc if text == doc.text else doc.model_copy(update={"text": text}))
    return meeting.model_copy(
        update={"xbrl_reconciliation": xbrl, "agendas": new_agendas, "documents": new_docs}
    )


def mcnemar_exact_p_value(b_only: int, c_only: int) -> float:
    """불일치 쌍(b_only vs c_only)에 대한 양측 정확 McNemar(이항 부호) 검정 p-value."""
    n = int(b_only) + int(c_only)
    if n <= 0:
        return 1.0
    k = min(int(b_only), int(c_only))
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2**n)
    return round(min(1.0, 2.0 * tail), 6)


@dataclass(frozen=True)
class PairedComparisonReport:
    """B3(본 Agent) vs B2'(고정 파이프라인) 동일 표본 짝 비교 결과 (기획서 p.9, #29/#31)."""

    b2_prime: EvalMetrics
    b3: EvalMetrics
    recall_gain_pp: float
    cost_reduction_pct: float
    paired_flips: list[str] = field(default_factory=list)
    mcnemar_p_value: float = 1.0
    b3_only_caught: list[str] = field(default_factory=list)
    b2_prime_only_caught: list[str] = field(default_factory=list)


def run_agenda_eval(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    ablation: AblationConfig | None = None,
    anonymize: bool = True,
    rule_engine: Any | None = None,
    memory: Any | None = None,
    details_out: list[dict[str, Any]] | None = None,
    progress_label: str | None = None,
) -> tuple[EvalMetrics, list[EvalCase]]:
    """실데이터/샘플 MeetingBundle에 평가 스위치(AblationConfig)와 누수 방지를 적용해 실행한다 (#29)."""
    import sys

    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
    from kic_proxy_agent.llm.client import validate_citations_deterministic
    from kic_proxy_agent.llm.real_client import (
        DEFAULT_MAX_SNIPPET_CHARS,
        DEFAULT_MAX_TABLE_SNIPPET_CHARS,
        _excerpt_section_snippet,
        _truncate_snippet,
    )
    from kic_proxy_agent.llm.runtime import estimate_cost
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    def _rec_uncached_krw(r: Any, trk: Any) -> float:
        if r.provider == "mock":
            return 0.0
        rep = getattr(r, "reported_cost_usd", None)
        if rep is not None:
            return round(float(rep) * trk.usd_to_krw, 4)
        return estimate_cost(
            r.model, r.input_tokens, r.output_tokens, pricing=trk.pricing, usd_to_krw=trk.usd_to_krw
        )[1]

    cfg = ablation or ABLATION_PRESETS[0]
    eng = rule_engine or RuleEngine()
    valid_rules = eng.get_valid_rule_ids()
    cases: list[EvalCase] = []
    total_mtgs = len(meetings)

    with tempfile.TemporaryDirectory() as tmp:
        tracker = getattr(llm, "cost_tracker", None)

        for idx, raw_mtg in enumerate(meetings):
            mtg_rec_start = len(tracker.records()) if tracker is not None else 0
            mem = memory or LocalJsonMemoryStore(base_dir=Path(tmp) / f"m_{idx}")
            graph = build_agenda_graph(rule_engine=eng, llm=llm, memory=mem, ablation=cfg)
            mtg = anonymize_meeting_for_eval(raw_mtg) if anonymize else raw_mtg
            if mtg.prior_kic_votes:
                mem.seed_precedents(mtg.prior_kic_votes)
            qg = run_quality_gate(mtg)
            valid_docs = {d.doc_id for d in mtg.documents}
            for agenda in mtg.agendas:
                cid = f"{raw_mtg.meeting_id}:{agenda.agenda_id}"
                if cid not in labels:
                    continue
                before_calls = len(tracker.records()) if tracker is not None else 0
                out = graph.invoke({"meeting": mtg, "agenda": agenda, "quality_gate": qg})
                res = out["result"]
                if tracker is not None:
                    new_recs = tracker.records()[before_calls:]
                    calls = len(new_recs)
                    case_cost = round(sum(_rec_uncached_krw(r, tracker) for r in new_recs), 4)
                else:
                    calls = (
                        (1 if cfg.enable_planner else 0)
                        + len(res.draft_samples)
                        + 1
                        + res.replan_count * 2
                    )
                    case_cost = 0.0
                ev_docs = {e.doc_id for e in res.evidences if e.snippet.strip()}
                ok, _ = validate_citations_deterministic(
                    res.selected_draft, ev_docs & valid_docs, valid_rules
                )
                total_c = max(1, len(res.selected_draft.claims))
                conf = min(1.0, max(0.0, float(res.audit.confidence)))
                cases.append(
                    EvalCase(
                        case_id=cid,
                        ground_truth_kic_vote=labels[cid],
                        predicted_tier=res.final_tier,
                        predicted_vote=res.selected_draft.recommended_vote,
                        supported_claims=total_c if ok else 0,
                        total_claims=total_c,
                        llm_calls=calls,
                        confidence=conf,
                        cost_krw=case_cost,
                    )
                )
                if details_out is not None:
                    sample_votes = Counter(d.recommended_vote for d in res.draft_samples)
                    s_agree = (
                        round(sample_votes.most_common(1)[0][1] / len(res.draft_samples), 4)
                        if res.draft_samples
                        else 1.0
                    )
                    details_out.append(
                        {
                            "case_id": cid,
                            "ticker": raw_mtg.ticker,
                            "agenda_id": agenda.agenda_id,
                            "ground_truth": labels[cid].value,
                            "predicted_vote": res.selected_draft.recommended_vote.value,
                            "predicted_tier": int(res.final_tier),
                            "pre_tier": int(res.pre_tier.pre_tier),
                            "triggered_rule_ids": list(res.pre_tier.triggered_rule_ids),
                            "audit_passed": bool(res.audit.passed),
                            "audit_failure_type": res.audit.failure_type.value,
                            "confidence": conf,
                            "replan_count": res.replan_count,
                            "sample_agreement": s_agree,
                            "tier_escalation_reasons": list(res.tier_escalation_reasons),
                            "claims_count": len(res.selected_draft.claims),
                            "evidence_id_count": sum(
                                len(c.evidence_ids) for c in res.selected_draft.claims
                            ),
                            "rule_id_count": sum(
                                len(c.rule_ids) for c in res.selected_draft.claims
                            ),
                            "judgment_deferred": res.judgment_deferred,
                            "quality_gate_passed": qg.passed,
                            "claims": [
                                c.model_dump(mode="json") for c in res.selected_draft.claims
                            ],
                            "evidences": {
                                e.doc_id: (
                                    _truncate_snippet(e.snippet, DEFAULT_MAX_TABLE_SNIPPET_CHARS)
                                    if e.kind in ("table", "footnote")
                                    else _excerpt_section_snippet(
                                        e.snippet, DEFAULT_MAX_SNIPPET_CHARS
                                    )
                                )
                                for e in res.evidences
                            },
                        }
                    )
            if progress_label:
                tag = raw_mtg.ticker or raw_mtg.cik
                if tracker is not None:
                    m_recs = tracker.records()[mtg_rec_start:]
                    live_n = sum(1 for r in m_recs if not r.cached and r.provider != "mock")
                    cache_n = sum(1 for r in m_recs if r.cached)
                    cum_usd = tracker.summary()["total_cost_usd"]
                    print(
                        f"[{progress_label} {idx + 1}/{total_mtgs}] {tag} "
                        f"| calls={len(m_recs)} (live={live_n}, cache={cache_n}) | cum=${cum_usd:.4f}",
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(
                        f"[{progress_label} {idx + 1}/{total_mtgs}] {tag}",
                        file=sys.stderr,
                        flush=True,
                    )

    return compute_metrics(cfg.name, cases), cases


def stratified_meeting_subset(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    limit: int | None,
    *,
    seed: int = 42,
) -> list[MeetingBundle]:
    """실제 반대/찬성 비율을 균형 있게 유지하며 결정론적 층화 표본을 뽑는다 (#150)."""
    if limit is None or limit >= len(meetings):
        return list(meetings)
    if limit <= 0:
        return []
    import random

    rng = random.Random(seed)
    against_mtgs, other_mtgs = [], []
    for m in sorted(meetings, key=lambda x: x.meeting_id):
        has_ag = any(
            labels.get(f"{m.meeting_id}:{a.agenda_id}") == VoteChoice.AGAINST for a in m.agendas
        )
        (against_mtgs if has_ag else other_mtgs).append(m)
    rng.shuffle(against_mtgs)
    rng.shuffle(other_mtgs)
    n_ag = min(len(against_mtgs), limit // 2)
    n_ot = min(len(other_mtgs), limit - n_ag)
    picked = against_mtgs[:n_ag] + other_mtgs[:n_ot]
    if len(picked) < limit:
        rem = against_mtgs[n_ag:] + other_mtgs[n_ot:]
        picked.extend(rem[: limit - len(picked)])
    picked_ids = {m.meeting_id for m in picked}
    return [m for m in meetings if m.meeting_id in picked_ids]


def run_b1_plus(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    rule_engine: Any | None = None,
) -> tuple[EvalMetrics, list[EvalCase]]:
    """B1+(LLM 0회): 규칙 엔진 + 추출 피처(TSR·전년 저지지율·레드플래그 6종·작년 KIC 반대 선례) 종합 (#150)."""
    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine, escalate_tier

    eng = rule_engine or RuleEngine()
    against_rules = {
        r["rule_id"] for r in eng.config.get("rules", []) if r.get("default_action") == "against"
    }
    cases: list[EvalCase] = []
    for m in meetings:
        qg = run_quality_gate(m)
        for a in m.agendas:
            cid = f"{m.meeting_id}:{a.agenda_id}"
            if cid not in labels:
                continue
            pre = eng.evaluate_pre_tier(m, a, qg)
            has_rule = bool(
                set(pre.triggered_rule_ids) & against_rules
            ) or eng.non_audit_fee_exceeded(a)
            has_rf = bool(a.detected_red_flags)
            has_low_sup = (
                a.prior_year_support_pct is not None
                and a.prior_year_support_pct < eng.thresholds.say_on_pay_tier1_below_pct
            )
            has_prior_ag = any(
                p.agenda_type == a.agenda_type and p.vote == VoteChoice.AGAINST
                for p in m.prior_kic_votes
            )
            vote = (
                VoteChoice.AGAINST
                if (has_rule or has_rf or has_low_sup or has_prior_ag)
                else VoteChoice.FOR
            )
            # 반대 초안은 finalize_tier처럼 최소 Tier 2 — 검토량 없이 포착만 세지 않게 (#150)
            tier = (
                escalate_tier(pre.pre_tier, Tier.TIER_2)
                if vote == VoteChoice.AGAINST
                else pre.pre_tier
            )
            cases.append(
                EvalCase(
                    case_id=cid,
                    ground_truth_kic_vote=labels[cid],
                    predicted_tier=tier,
                    predicted_vote=vote,
                    supported_claims=0,
                    total_claims=0,
                    llm_calls=0,
                )
            )
    return compute_metrics("B1+", cases), cases


def run_b2_prime(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    anonymize: bool = True,
    rule_engine: Any | None = None,
    progress_label: str | None = None,
) -> tuple[EvalMetrics, list[EvalCase]]:
    """기준선 B2'(같은 검색·규칙·검증, 계획·루프 없음, 1샘플 완화안) 실행 (#29, #150)."""
    return run_agenda_eval(
        meetings,
        labels,
        llm=llm,
        ablation=B2_PRIME_CONFIG,
        anonymize=anonymize,
        rule_engine=rule_engine,
        progress_label=progress_label,
    )


def compare_b3_vs_b2_prime(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    anonymize: bool = True,
    rule_engine: Any | None = None,
) -> PairedComparisonReport:
    """동일 표본에서 B3와 B2'를 짝 비교해 Agent 기여(+%p)와 호출 절감률(%)을 산출한다 (#29/#31)."""
    m_b2p, cases_b2p = run_b2_prime(
        meetings, labels, llm=llm, anonymize=anonymize, rule_engine=rule_engine
    )
    m_b3, cases_b3 = run_agenda_eval(
        meetings,
        labels,
        llm=llm,
        ablation=ABLATION_PRESETS[0],
        anonymize=anonymize,
        rule_engine=rule_engine,
    )
    by_id = {c.case_id: c for c in cases_b2p}
    flips = [
        c.case_id
        for c in cases_b3
        if c.case_id in by_id
        and (
            c.predicted_vote != by_id[c.case_id].predicted_vote
            or c.predicted_tier != by_id[c.case_id].predicted_tier
        )
    ]

    def _caught(c: EvalCase) -> bool:
        return (
            c.predicted_tier in (Tier.TIER_1, Tier.TIER_2) or c.predicted_vote == VoteChoice.AGAINST
        )

    against_pairs = [
        (c, by_id[c.case_id])
        for c in cases_b3
        if c.case_id in by_id and c.ground_truth_kic_vote == VoteChoice.AGAINST
    ]
    b3_only = [c.case_id for c, p in against_pairs if _caught(c) and not _caught(p)]
    b2p_only = [c.case_id for c, p in against_pairs if not _caught(c) and _caught(p)]
    return PairedComparisonReport(
        b2_prime=m_b2p,
        b3=m_b3,
        recall_gain_pp=round(m_b3.against_recall_pct - m_b2p.against_recall_pct, 2),
        cost_reduction_pct=estimate_cost_reduction_pct(m_b2p.avg_llm_calls, m_b3.avg_llm_calls),
        paired_flips=flips,
        mcnemar_p_value=mcnemar_exact_p_value(len(b3_only), len(b2p_only)),
        b3_only_caught=b3_only,
        b2_prime_only_caught=b2p_only,
    )


def run_full_benchmark(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice] | None = None,
    *,
    llm: Any,
    whole_proxy_llm: Any | None = None,
    anonymize: bool = True,
    rule_engine: Any | None = None,
) -> dict[str, EvalMetrics]:
    """기획서 p.9 5대 기준선(B0·B1·B2·B2'·B3)을 동일 라벨 표본에서 일괄 실행한다."""
    from kic_proxy_agent.engine.baselines import (
        MockWholeProxyLLM,
        labels_from_meetings,
        run_baselines,
    )

    resolved = labels if labels is not None else labels_from_meetings(meetings)
    b2_caller = whole_proxy_llm or getattr(llm, "call_whole_proxy", None) or MockWholeProxyLLM()
    out = run_baselines(meetings, resolved, llm=b2_caller, engine=rule_engine)
    out["B2'"], _ = run_b2_prime(
        meetings, resolved, llm=llm, anonymize=anonymize, rule_engine=rule_engine
    )
    out["B3"], _ = run_agenda_eval(
        meetings,
        resolved,
        llm=llm,
        ablation=ABLATION_PRESETS[0],
        anonymize=anonymize,
        rule_engine=rule_engine,
    )
    return out


def run_ablation_suite(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    presets: list[AblationConfig] | None = None,
    anonymize: bool = True,
    rule_engine: Any | None = None,
) -> dict[str, EvalMetrics]:
    """소거 실험 프리셋 전체(Full / -Planner / -Auditor / -Lessons / -PreTierSkip)를 일괄 실행한다."""
    return {
        cfg.name: run_agenda_eval(
            meetings, labels, llm=llm, ablation=cfg, anonymize=anonymize, rule_engine=rule_engine
        )[0]
        for cfg in (presets or ABLATION_PRESETS)
    }


def _meeting_batch_year(path: Path, mtg: MeetingBundle) -> int | None:
    stem = path.name.removesuffix(".meeting.json")
    meta = path.with_name(stem + ".json")
    if meta.is_file():
        try:
            yr = json.loads(meta.read_text(encoding="utf-8")).get("year")
            if yr and str(yr).isdigit():
                return int(yr)
        except (OSError, ValueError):
            pass
    tail = stem.rsplit("_", 1)[-1]
    if tail.isdigit() and len(tail) == 4:
        return int(tail)
    m_yr = (mtg.meeting_date or "")[:4]
    return int(m_yr) if m_yr.isdigit() and len(m_yr) == 4 else None


def load_real_eval_dataset(
    batch_dir: Path, targets_csv: Path | None = None, *, limit: int | None = None
) -> tuple[list[MeetingBundle], dict[str, VoteChoice]]:
    """실데이터 batch(.meeting.json)와 KIC N-PX 타깃 CSV(SAY_ON_PAY 정답)를 로드한다 (#29)."""
    vote_by_cik: dict[str, VoteChoice] = {}
    vote_by_cik_year: dict[tuple[str, int], VoteChoice] = {}
    has_year_col = False
    if targets_csv is not None:
        with targets_csv.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            has_year_col = "year" in (reader.fieldnames or [])
            for row in reader:
                raw_cik = (row.get("cik") or "").strip()
                raw_v = (row.get("kic_vote") or "").strip().lower()
                raw_y = (row.get("year") or "").strip()
                if raw_cik.isdigit() and raw_v in ("for", "against", "abstain"):
                    ck = str(int(raw_cik))
                    vote = VoteChoice(raw_v)
                    if has_year_col and raw_y.isdigit():
                        vote_by_cik_year[(ck, int(raw_y))] = vote
                    else:
                        vote_by_cik[ck] = vote
    meetings, labels = [], {}
    for path in sorted(batch_dir.glob("*.meeting.json")):
        mtg = MeetingBundle.model_validate_json(path.read_text(encoding="utf-8"))
        cik_key = str(int(mtg.cik)) if mtg.cik.strip().isdigit() else mtg.cik.strip()
        target_vote: VoteChoice | None = None
        if targets_csv is not None:
            if has_year_col:
                mtg_yr = _meeting_batch_year(path, mtg)
                target_vote = (
                    vote_by_cik_year.get((cik_key, mtg_yr)) if mtg_yr is not None else None
                )
            else:
                target_vote = vote_by_cik.get(cik_key)
            if target_vote is None:
                continue
        meetings.append(mtg)
        if target_vote is not None:
            for ag in mtg.agendas:
                if ag.agenda_type == AgendaType.SAY_ON_PAY:
                    labels[f"{mtg.meeting_id}:{ag.agenda_id}"] = target_vote
        else:
            for ag_id, vote in mtg.ground_truth_npx_votes.items():
                labels[f"{mtg.meeting_id}:{ag_id}"] = vote
        if limit is not None and len(meetings) >= limit:
            break
    return meetings, labels


def verify_real_eval_switches(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    delta_yoy_pct: float = 35.0,
) -> dict[str, Any]:
    """실데이터에서 #29(누수 방지·수치 교란·평가 스위치 4종·B2' 짝 비교)를 일괄 검증한다."""
    from kic_proxy_agent.engine.quality_gate import run_quality_gate

    leaks_by_m: dict[str, list[str]] = {}
    qg_anon = qg_pert = facts_pert = docs_pert = 0
    pert_mtgs: list[MeetingBundle] = []
    for m in meetings:
        qg_raw = run_quality_gate(m).passed
        anon = anonymize_meeting_for_eval(m)
        if leaks := audit_anonymization_leaks(m, anon):
            leaks_by_m[m.ticker or m.meeting_id] = leaks
        qg_anon += int(run_quality_gate(anon).passed == qg_raw)
        pert = perturb_compensation_yoy(m, delta_yoy_pct=delta_yoy_pct)
        pert_mtgs.append(pert)
        qg_pert += int(run_quality_gate(pert).passed == qg_raw)
        facts_pert += int(
            any(a.extracted_facts != b.extracted_facts for a, b in zip(m.agendas, pert.agendas))
        )
        docs_pert += int(any(a.text != b.text for a, b in zip(m.documents, pert.documents)))
    paired = compare_b3_vs_b2_prime(meetings, labels, llm=llm, anonymize=True)
    ablation = {
        "B3_full": paired.b3,
        **run_ablation_suite(
            meetings, labels, llm=llm, presets=ABLATION_PRESETS[1:], anonymize=True
        ),
    }
    pert_m, _ = run_agenda_eval(pert_mtgs, labels, llm=llm, anonymize=True)
    return {
        "meetings": len(meetings),
        "labeled_cases": len(labels),
        "anonymization": {
            "clean_meetings": len(meetings) - len(leaks_by_m),
            "leaks": leaks_by_m,
            "quality_gate_preserved": qg_anon,
        },
        "perturbation": {
            "delta_yoy_pct": delta_yoy_pct,
            "facts_perturbed": facts_pert,
            "doc_text_perturbed": docs_pert,
            "quality_gate_preserved": qg_pert,
            "perturbed_eval": asdict(pert_m),
        },
        "paired_b3_vs_b2_prime": asdict(paired),
        "ablation_suite": {k: asdict(v) for k, v in ablation.items()},
    }


def main(argv: list[str] | None = None) -> int:
    """#29 실데이터 평가 스위치·누수 방지·수치 교란·B2' 검증 CLI."""
    from kic_proxy_agent.llm import RealAgentLLMClient

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="KIC #29 실데이터 평가 스위치·누수 방지·B2' 검증 CLI")
    ap.add_argument("--batch-dir", type=Path, required=True)
    ap.add_argument("--targets", type=Path, default=None)
    ap.add_argument("--mode", choices=("verify", "compare", "ablation", "full"), default="verify")
    ap.add_argument("--delta-yoy", type=float, default=35.0)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    meetings, labels = load_real_eval_dataset(args.batch_dir, args.targets, limit=args.limit)
    llm = RealAgentLLMClient(force_mock=not args.live, use_cache=args.live, load_dotenv=args.live)
    runners = {
        "compare": lambda: asdict(
            compare_b3_vs_b2_prime(meetings, labels, llm=llm, anonymize=True)
        ),
        "ablation": lambda: {
            k: asdict(v)
            for k, v in run_ablation_suite(meetings, labels, llm=llm, anonymize=True).items()
        },
        "full": lambda: {
            k: asdict(v)
            for k, v in run_full_benchmark(meetings, labels, llm=llm, anonymize=True).items()
        },
        "verify": lambda: verify_real_eval_switches(
            meetings, labels, llm=llm, delta_yoy_pct=args.delta_yoy
        ),
    }
    payload: Any = runners[args.mode]()
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    if args.mode != "verify":
        return 0
    an, pt = payload["anonymization"], payload["perturbation"]
    return (
        0
        if (
            not an["leaks"]
            and an["quality_gate_preserved"] == payload["meetings"]
            and pt["quality_gate_preserved"] == payload["meetings"]
        )
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
