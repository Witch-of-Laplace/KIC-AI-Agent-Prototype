"""기획서 p.9 평가 하네스 (기준선 B0 / B1 / B2 / B2' / B3 · 소거 실험 · 누수 방지).

핵심 목표치 (기획서 p.2, p.9):
- 포착률 (Recall on KIC actual AGAINST votes) >= 90%
- 사람 검토 비중 (Tier 1 + Tier 2 비율) <= 60% (세부: Tier 1 심층 <= 20% + Tier 2 요약)
- Agent 기여 (B3 - B2') >= +10%p (같은 검색·규칙·검증, 계획·루프 유무만 비교)
- 근거 지지율 (주장 단위 사람 판정) >= 90%
- LLM 비용 절감 (사전 Tier로 Tier 3 탐색 생략): -45% (주총 1건 약 8.8천 -> 4.8천 원)
"""

from __future__ import annotations

import math
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kic_proxy_agent.schemas import MeetingBundle, Tier, VoteChoice


@dataclass(frozen=True)
class AblationConfig:
    """소거 실험(Ablation Study) 스위치 — 기획서 p.9 장치별 기여 측정."""

    name: str
    enable_planner: bool = True
    enable_auditor_repair: bool = True
    enable_lesson_memory: bool = True
    enable_pre_tier_skip: bool = True


# 기획서 p.9 5대 기준선 + 소거 실험 프리셋
BASELINES: dict[str, str] = {
    "B0": "경영진 권고 그대로 (포착 0%)",
    "B1": "규칙 엔진만 (LLM 없음)",
    "B2": "설명서 통째 입력 단일 LLM 호출",
    "B2'": "같은 검색·규칙·검증, 계획·루프 없음 (고정 파이프라인)",
    "B3": "본 Agent (Planner + Investigator + Drafter + Auditor + Memory)",
}

B2_PRIME_CONFIG = AblationConfig(
    name="B2_prime",
    enable_planner=False,
    enable_auditor_repair=False,
    enable_lesson_memory=False,
    enable_pre_tier_skip=False,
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
        "capital",
        "central",
        "commercial",
        "consolidated",
        "digital",
        "eastern",
        "energy",
        "first",
        "general",
        "global",
        "health",
        "industrial",
        "national",
        "northern",
        "pacific",
        "public",
        "southern",
        "standard",
        "united",
        "universal",
        "western",
    ]
)
_TITLE_CUT_RE = re.compile(
    r"\b(?:chairman|chair|president|chief|executive|officer|ceo|cfo|coo|cto|former|vice|senior|"
    r"evp|svp|board|director|founder|principal|interim|acting|managing)\b",
    re.IGNORECASE,
)
_HONORIFIC_RE = re.compile(r"^(?:mr|ms|mrs|dr|prof)\.?\s+", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b")
_YEAR_202X_RE = re.compile(r"(?<!\d)20(2[0-9])(?!\d)")
_PROTECTED_FACT_KEYS = frozenset(
    [
        "proposal_kind",
        "doc_id",
        "doc_ids",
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


def _company_aliases(company_name: str) -> list[str]:
    """기업명 원문과 EDGAR 법인·주코드·업종 접미사 제거 약칭을 긴 순 반환."""
    raw = company_name.strip()
    if not raw:
        return []
    aliases: list[str] = [raw]
    cleaned = _EDGAR_STATE_RE.sub("", raw).strip(" ,.-&")
    no_paren = re.sub(r"\s*\([^)]*\)\s*", " ", cleaned or raw).strip(" ,.-&")
    core = _CORP_SUFFIX_RE.sub("", no_paren or raw).strip(" ,.-&")
    brand = _BRAND_TAIL_RE.sub("", core).strip(" ,.-&")
    for cand, min_len in ((cleaned, 1), (no_paren, 1), (core, 3), (brand, 4)):
        if len(cand) >= min_len and cand not in aliases:
            if cand == brand and cand.lower() in _GENERIC_BRAND_STEMS:
                continue
            aliases.append(cand)
    return sorted(aliases, key=len, reverse=True)


def _clean_person_name(raw: str) -> str:
    """직함·경칭을 걷어낸 순수 인명(2단어 이상)."""
    text = re.sub(r"\s+", " ", raw).strip()
    if m := _TITLE_CUT_RE.search(text):
        text = text[: m.start()]
    text = _HONORIFIC_RE.sub("", text).strip(" ,;:-()")
    parts = [p for p in text.split() if len(p.strip(".")) >= 1]
    return " ".join(parts) if len(parts) >= 2 else ""


def _extract_executive_names(meeting: MeetingBundle) -> list[str]:
    """XBRL PEO 대조 및 SCT 표 행에서 중복 없는 임원 실명 목록을 추출한다."""
    raw_names = [p.name for p in meeting.xbrl_reconciliation.peo_reconciliations]
    for ag in meeting.agendas:
        sct = ag.extracted_facts.get("sct")
        rows = ((sct.get("extraction") or {}).get("rows") or []) if isinstance(sct, dict) else []
        raw_names.extend(
            r["name"] for r in rows if isinstance(r, dict) and isinstance(r.get("name"), str)
        )
    return list(dict.fromkeys(c for r in raw_names if (c := _clean_person_name(r))))


def _compile_people_regex(names: list[str]) -> re.Pattern[str] | None:
    """임원 실명 변형(전체명·First Last·Mr./Ms./Dr. Last)을 단일 정규식으로 컴파일한다."""
    terms: list[str] = []
    honorific_lasts: list[str] = []
    for name in names:
        toks = [t.strip(",") for t in name.split() if t.strip(",")]
        if len(toks) < 2:
            continue
        terms.append(re.escape(name))
        if len(toks) >= 3:
            terms.append(re.escape(f"{toks[0]} {toks[-1]}"))
        if len(toks[-1]) >= 3:
            honorific_lasts.append(re.escape(toks[-1]))
    parts = sorted(set(terms), key=len, reverse=True)
    if honorific_lasts:
        parts.append(
            rf"(?:Mr|Ms|Mrs|Dr)\.?\s+(?:{'|'.join(sorted(set(honorific_lasts), key=len, reverse=True))})"
        )
    return re.compile(rf"(?<!\w)(?:{'|'.join(parts)})(?!\w)", re.IGNORECASE) if parts else None


def anonymize_meeting_for_eval(
    meeting: MeetingBundle, *, mask_people: bool = True
) -> MeetingBundle:
    """누수 방지(기획서 p.9): 기업명(EDGAR 약칭)·티커·URL/이메일·임원명·연도·선례·정답을 마스킹한다."""
    masked_name, masked_ticker = "[COMPANY_MASKED]", "[TICKER]"
    aliases = _company_aliases(meeting.company_name)
    company_re = (
        re.compile(rf"(?<!\w)(?:{'|'.join(re.escape(a) for a in aliases)})(?!\w)", re.IGNORECASE)
        if aliases
        else None
    )
    ticker = meeting.ticker.strip()
    ticker_re = (
        re.compile(rf"(?<!\w){re.escape(ticker)}(?!\w)", re.IGNORECASE if len(ticker) >= 3 else 0)
        if ticker
        else None
    )
    people_re = _compile_people_regex(_extract_executive_names(meeting)) if mask_people else None

    def _mask(text: str) -> str:
        out = text
        if "http" in out or "HTTP" in out:
            out = _URL_RE.sub("[URL_MASKED]", out)
        if "@" in out:
            out = _EMAIL_RE.sub("[EMAIL_MASKED]", out)
        if company_re is not None:
            out = company_re.sub(masked_name, out)
        if ticker_re is not None:
            out = ticker_re.sub(masked_ticker, out)
        if people_re is not None:
            out = people_re.sub("[EXEC_MASKED]", out)
        return _YEAR_202X_RE.sub("20XX", out) if "202" in out else out

    def _mask_val(v: Any, key: str = "") -> Any:
        if key in _PROTECTED_FACT_KEYS:
            return v
        if isinstance(v, str):
            return _mask(v)
        if isinstance(v, list):
            return [_mask_val(x) for x in v]
        if isinstance(v, dict):
            return {k: _mask_val(val, k) for k, val in v.items()}
        return v

    new_docs = [
        d.model_copy(update={"text": _mask(d.text), "section": _mask(d.section)})
        for d in meeting.documents
    ]
    new_agendas = [
        a.model_copy(
            update={
                "title": _mask(a.title),
                "extracted_facts": {k: _mask_val(v, k) for k, v in a.extracted_facts.items()},
            }
        )
        for a in meeting.agendas
    ]
    new_priors = [
        p.model_copy(
            update={
                "precedent_id": _mask(p.precedent_id),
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
                        "name": _mask(pr.name),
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


def audit_anonymization_leaks(
    raw: MeetingBundle, anon: MeetingBundle, *, check_people: bool = True
) -> list[str]:
    """익명화된 MeetingBundle에 기업 약칭·티커·연도·URL·이메일·PEO 실명·정답 누수가 남았는지 점검한다."""
    leaks: list[str] = ["ground_truth_npx_votes_present"] if anon.ground_truth_npx_votes else []
    doc_text = "\n".join(d.text for d in anon.documents)
    parts = [
        anon.meeting_id,
        anon.company_name,
        anon.ticker,
        anon.meeting_date,
        anon.filing_url,
        doc_text,
    ]
    parts += [d.section for d in anon.documents] + [a.title for a in anon.agendas]
    parts += [p.name for p in anon.xbrl_reconciliation.peo_reconciliations]
    corpus = "\n".join(parts)
    if "202" in corpus and _YEAR_202X_RE.search(corpus):
        leaks.append("year_202x_leak")
    if alias := next(
        (
            a
            for a in _company_aliases(raw.company_name)
            if re.search(rf"(?<!\w){re.escape(a)}(?!\w)", corpus, re.IGNORECASE)
        ),
        None,
    ):
        leaks.append(f"company_alias:{alias}")
    ticker = raw.ticker.strip()
    if ticker and re.search(
        rf"(?<!\w){re.escape(ticker)}(?!\w)", corpus, re.IGNORECASE if len(ticker) >= 3 else 0
    ):
        leaks.append(f"ticker:{ticker}")
    if ("http" in doc_text or "HTTP" in doc_text) and _URL_RE.search(doc_text):
        leaks.append("url_in_docs")
    if "@" in doc_text and _EMAIL_RE.search(doc_text):
        leaks.append("email_in_docs")
    if check_people and (
        pname := next(
            (
                n
                for n in _extract_executive_names(raw)
                if re.search(rf"(?<!\w){re.escape(n)}(?!\w)", corpus, re.IGNORECASE)
            ),
            None,
        )
    ):
        leaks.append(f"exec_name:{pname}")
    return leaks


def perturb_compensation_yoy(
    meeting: MeetingBundle, *, delta_yoy_pct: float = 35.0
) -> MeetingBundle:
    """누수 방지 수치 교란 대조(50건, 기획서 p.9): 보수 YoY·당해 보수액·원문 표 수치를 함께 교란한다."""
    new_agendas = []
    doc_replacements: dict[str, tuple[re.Pattern[str], float]] = {}
    for agenda in meeting.agendas:
        facts = dict(agenda.extracted_facts)
        if "ceo_pay_yoy_pct" in facts and facts["ceo_pay_yoy_pct"] is not None:
            old_yoy = float(facts["ceo_pay_yoy_pct"])
            new_yoy = round(old_yoy + delta_yoy_pct, 2)
            facts["ceo_pay_yoy_pct"] = new_yoy
            if facts.get("ceo_pay_prev_usd"):
                facts["ceo_pay_curr_usd"] = round(
                    float(facts["ceo_pay_prev_usd"]) * (1.0 + new_yoy / 100.0), 2
                )
            pat = re.compile(rf"([+-]?){re.escape(f'{abs(old_yoy):.1f}')}%")
            for doc_id in agenda.source_doc_ids:
                doc_replacements[doc_id] = (pat, new_yoy)
        new_agendas.append(agenda.model_copy(update={"extracted_facts": facts}))

    new_docs = []
    for doc in meeting.documents:
        if doc.doc_id in doc_replacements:
            pat, new_yoy = doc_replacements[doc.doc_id]

            def _fmt(match: re.Match[str], val: float = new_yoy) -> str:
                return f"{val:+.1f}%" if match.group(1) else f"{val:.1f}%"

            new_docs.append(doc.model_copy(update={"text": pat.sub(_fmt, doc.text)}))
        else:
            new_docs.append(doc)
    return meeting.model_copy(update={"agendas": new_agendas, "documents": new_docs})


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
) -> tuple[EvalMetrics, list[EvalCase]]:
    """실데이터/샘플 MeetingBundle에 평가 스위치(AblationConfig)와 누수 방지를 적용해 실행한다 (#29)."""
    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
    from kic_proxy_agent.llm.client import validate_citations_deterministic
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    cfg = ablation or ABLATION_PRESETS[0]
    eng = rule_engine or RuleEngine()
    valid_rules = eng.get_valid_rule_ids()
    cases: list[EvalCase] = []

    with tempfile.TemporaryDirectory() as tmp:
        tracker = getattr(llm, "cost_tracker", None)

        for idx, raw_mtg in enumerate(meetings):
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
                    case_cost = round(sum(r.cost_krw for r in new_recs), 4)
                else:
                    calls = (
                        (1 if cfg.enable_planner else 0)
                        + len(res.draft_samples)
                        + 1
                        + res.replan_count * 2
                    )
                    case_cost = 0.0
                ok, _ = validate_citations_deterministic(
                    res.selected_draft, valid_docs, valid_rules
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

    return compute_metrics(cfg.name, cases), cases


def run_b2_prime(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    anonymize: bool = True,
    rule_engine: Any | None = None,
) -> tuple[EvalMetrics, list[EvalCase]]:
    """기준선 B2'(같은 검색·규칙·검증, 계획·루프 없음) 실행 (#29)."""
    return run_agenda_eval(
        meetings,
        labels,
        llm=llm,
        ablation=B2_PRIME_CONFIG,
        anonymize=anonymize,
        rule_engine=rule_engine,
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
    out: dict[str, EvalMetrics] = {}
    for cfg in presets or ABLATION_PRESETS:
        metrics, _ = run_agenda_eval(
            meetings,
            labels,
            llm=llm,
            ablation=cfg,
            anonymize=anonymize,
            rule_engine=rule_engine,
        )
        out[cfg.name] = metrics
    return out
