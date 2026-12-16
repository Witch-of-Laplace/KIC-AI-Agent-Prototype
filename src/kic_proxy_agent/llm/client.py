"""LLM 역할 추상화 (Planner / Drafter / Auditor / Synthesis) 및 보안·신뢰성 유틸.

기획서 p.6 모델 분리 및 보안 원칙:
- Planner / Investigator / Drafter / Synthesis: 대형 Agent 모델 (Claude Sonnet급)
- Auditor (교차 검토): 이종 모델 (GPT급, 자기 평가 편향 방지)
- 표·각주 추출(Block 3): 소형 모델 (mini급)
- 보안: 외부 공시 문서는 반드시 데이터 칸(wrap_untrusted_document)으로만 전달.
- 폭주·예외: API 3회 재시도(retry_with_backoff) 후 실패 시 체크포인트에서 재개.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from kic_proxy_agent.schemas import (
    AgendaAnalysisResult,
    AgendaItem,
    AgendaType,
    AuditFailureType,
    AuditResult,
    Claim,
    EvidenceItem,
    InvestigationPlan,
    LessonMemory,
    MeetingBundle,
    Precedent,
    PrecedentStatus,
    PreTierResult,
    RepairAction,
    SearchBudget,
    SynthesisIssue,
    SynthesisReport,
    VoteChoice,
    VoteDraft,
)

T = TypeVar("T")

_CLOSE_UNTRUSTED_RE = re.compile(r"</\s*untrusted_filing_data\s*>", re.IGNORECASE)


def wrap_untrusted_document(doc_id: str, section: str, text: str) -> str:
    """외부 위임장 설명서 원문을 프롬프트 지시와 격리된 데이터 칸으로 감싼다 (기획서 p.6)."""
    safe_id = doc_id.replace('"', "'").replace("\n", " ").replace("\r", " ")
    safe_sec = _CLOSE_UNTRUSTED_RE.sub(
        "[/untrusted_filing_data]", section.replace('"', "'").replace("\n", " ").replace("\r", " ")
    )
    safe_text = _CLOSE_UNTRUSTED_RE.sub("[/untrusted_filing_data]", text)
    return (
        f'<untrusted_filing_data doc_id="{safe_id}" section="{safe_sec}">\n'
        f"{safe_text}\n"
        "</untrusted_filing_data>"
    )


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_retries: int = 3,
    base_delay_sec: float = 0.05,
    retry_if: Callable[[Exception], bool] | None = None,
) -> T:
    """API 호출 3회 재시도 래퍼 — 모두 실패하면 예외를 전파해 LangGraph 체크포인트에서 재개 (기획서 p.6)."""
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:
            if retry_if is not None and not retry_if(exc):
                raise
            last_err = exc
            if attempt < max_retries - 1 and base_delay_sec > 0:
                time.sleep(base_delay_sec * (2**attempt))
    assert last_err is not None
    raise last_err


class AgentLLMClient(Protocol):
    """Agent 노드들이 의존하는 LLM 계약."""

    def plan_investigation(
        self,
        agenda: AgendaItem,
        pre_tier: PreTierResult,
        mapped_rules: list[dict[str, Any]],
        budget: SearchBudget,
        precedents: list[Precedent],
        lessons: list[LessonMemory],
        replan_reason: str | None = None,
        human_instruction: str | None = None,
        human_question_answer: str | None = None,
        missing_queries: list[str] | None = None,
        additional_filing_note: str | None = None,
    ) -> InvestigationPlan: ...

    def draft_votes(
        self,
        agenda: AgendaItem,
        plan: InvestigationPlan,
        evidences: list[EvidenceItem],
        precedents: list[Precedent],
        peer_precedents: list[Precedent],
        mapped_rules: list[dict[str, Any]],
        human_instruction: str | None = None,
        human_question_answer: str | None = None,
        recalculated_metrics: dict[str, float] | None = None,
        audit_feedback: str | None = None,
    ) -> list[VoteDraft]: ...

    def audit_draft(
        self,
        agenda: AgendaItem,
        draft: VoteDraft,
        evidences: list[EvidenceItem],
        valid_doc_ids: set[str],
        valid_rule_ids: set[str],
        replan_count: int,
        recalculated_metrics: dict[str, float] | None = None,
        synthesis_feedback: str | None = None,
    ) -> AuditResult: ...

    def check_meeting_synthesis(
        self,
        meeting: MeetingBundle,
        agenda_results: dict[str, AgendaAnalysisResult],
    ) -> SynthesisReport: ...


def validate_citations_deterministic(
    draft: VoteDraft,
    valid_doc_ids: set[str],
    valid_rule_ids: set[str],
) -> tuple[bool, list[str]]:
    """기획서 p.6 환각 방지 하드 가드: 없는 원문 ID·조항 ID 인용 시 즉시 오류."""
    invalid: list[str] = []
    if not draft.claims:
        return False, ["NO_CLAIMS"]

    for idx, claim in enumerate(draft.claims, start=1):
        if not claim.evidence_ids:
            invalid.append(f"claim#{idx}:missing_evidence_id")
        if not claim.rule_ids:
            invalid.append(f"claim#{idx}:missing_rule_id")
        for doc_id in claim.evidence_ids:
            if doc_id not in valid_doc_ids:
                invalid.append(f"invalid_doc_id:{doc_id}")
        for rule_id in claim.rule_ids:
            if rule_id not in valid_rule_ids:
                invalid.append(f"invalid_rule_id:{rule_id}")

    return len(invalid) == 0, invalid


def _to_float(val: Any) -> float | None:
    """숫자형 값을 float로 안전 변환한다(bool·비수치 문자열은 None)."""
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


_CLAIM_YOY_RE = re.compile(
    r"(?:([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*%\s*YoY|YoY\s*([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*%)",
    re.IGNORECASE,
)
# 한국어 초안: "CEO 보수는 전년 대비 29.6% 증가". 이익·TSR 증감과 섞이지 않게 같은 절에 보수가 나와야 한다 (#264)
_CLAIM_YOY_KO_RE = re.compile(
    r"전년(?:도)?\s*(?:대비|보다)\s*(?:약\s*)?([+-]?\d+(?:,\d{3})*(?:\.\d+)?)\s*%"
)
_PAY_WORD_RE = re.compile(r"보수|compensation|\bpay\b", re.IGNORECASE)
_DECREASE_RE = re.compile(r"^\s*(?:YoY)?[^\d.,]{0,8}?(?:감소|줄|하락|삭감)", re.IGNORECASE)


def _claimed_yoy(statement: str) -> list[tuple[float, int, int]]:
    """주장 문장에 적힌 CEO 보수 증감률 (값, 시작, 끝). 부호 없이 '감소'라고 쓰면 음수로 읽는다."""
    matches = list(_CLAIM_YOY_RE.finditer(statement))
    for m in _CLAIM_YOY_KO_RE.finditer(statement):
        clause = re.split(r"[.!?]\s|,\s", statement[: m.start()])[-1]
        if _PAY_WORD_RE.search(clause) and not any(
            m.end() >= o.start() and o.end() >= m.start() for o in matches
        ):
            matches.append(m)
    found = []
    for m in matches:
        raw = next(g for g in m.groups() if g)
        value = _to_float(raw.replace(",", ""))
        if value is None:
            continue
        if raw[0] not in "+-" and _DECREASE_RE.search(statement[m.end() :]):
            value = -value
        found.append((value, m.start(), m.end()))
    return found


_YOY_THRESHOLD_PRE_RE = re.compile(
    r"(?:threshold|임계값?|기준|상한|>=|>|≤|<=|l2-comp-\d+)\s*[\(:]?\s*$",
    re.IGNORECASE,
)
_YOY_THRESHOLD_POST_RE = re.compile(
    r"^\s*(?:threshold|임계값?|기준|이상|초과|\))",
    re.IGNORECASE,
)


def check_numeric_consistency(
    agenda: AgendaItem,
    recalculated_metrics: dict[str, float] | None,
    draft: VoteDraft | None = None,
) -> AuditResult | None:
    """결정론적 수치 검증 하드 가드: 추출·주장 수치와 재계산 수치가 어긋나면 수리 경로 반환."""
    recalc = recalculated_metrics or {}
    facts = agenda.extracted_facts
    if agenda.agenda_type == AgendaType.SAY_ON_PAY and "ceo_pay_yoy_pct" not in recalc:
        prev_v = _to_float(facts.get("ceo_pay_prev_usd"))
        curr_v = _to_float(facts.get("ceo_pay_curr_usd"))
        claimed = _to_float(facts.get("ceo_pay_yoy_pct"))
        if prev_v and curr_v is not None and claimed is not None:
            expected = round(((curr_v - prev_v) / prev_v) * 100.0, 2)
            if abs(expected - claimed) > 1.0:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.NUMERIC_ERROR,
                    repair_action=RepairAction.RECALCULATE,
                    confidence=0.45,
                    notes=f"보수 YoY 수치 불일치(추출 {claimed:.2f}% vs 계산 {expected:.2f}%)",
                )
    if (
        agenda.agenda_type == AgendaType.AUDITOR_RATIFICATION
        and "non_audit_fee_ratio" not in recalc
    ):
        audit_f = _to_float(facts.get("audit_fees_usd"))
        non_f = _to_float(facts.get("non_audit_fees_usd"))
        claimed_r = _to_float(facts.get("non_audit_fee_ratio"))
        if (
            audit_f is not None
            and non_f is not None
            and claimed_r is not None
            and (audit_f + non_f) > 0
        ):
            expected_r = round(non_f / (audit_f + non_f), 4)
            if abs(expected_r - claimed_r) > 0.02:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.NUMERIC_ERROR,
                    repair_action=RepairAction.RECALCULATE,
                    confidence=0.45,
                    notes=f"비감사 보수 비율 불일치(추출 {claimed_r:.3f} vs 계산 {expected_r:.3f})",
                )
    if draft is not None and agenda.agenda_type == AgendaType.SAY_ON_PAY:
        expected_yoy = _to_float(recalc.get("ceo_pay_yoy_pct"))
        if expected_yoy is None:
            prev_v = _to_float(facts.get("ceo_pay_prev_usd"))
            curr_v = _to_float(facts.get("ceo_pay_curr_usd"))
            if prev_v and prev_v > 0 and curr_v is not None:
                expected_yoy = round(((curr_v - prev_v) / prev_v) * 100.0, 2)
            else:
                expected_yoy = _to_float(facts.get("ceo_pay_yoy_pct"))
        if expected_yoy is not None:
            for cl in draft.claims:
                claimed_vals = _claimed_yoy(cl.statement)
                if any(abs(v - expected_yoy) <= 1.5 for v, _, _ in claimed_vals):
                    continue
                for stated, start, end in claimed_vals:
                    pre = cl.statement[max(0, start - 18) : start]
                    post = cl.statement[end : end + 16]
                    if _YOY_THRESHOLD_PRE_RE.search(pre) or _YOY_THRESHOLD_POST_RE.search(post):
                        continue
                    if abs(stated - expected_yoy) > 1.5:
                        action = (
                            RepairAction.RECALCULATE
                            if "ceo_pay_yoy_pct" not in recalc
                            else RepairAction.REDRAFT
                        )
                        return AuditResult(
                            passed=False,
                            failure_type=AuditFailureType.NUMERIC_ERROR,
                            repair_action=action,
                            confidence=0.45,
                            notes=(
                                f"초안 주장 YoY 수치 불일치"
                                f"(초안 {stated:+.1f}% vs 기준 {expected_yoy:+.2f}%)"
                            ),
                        )
    return None


def enforce_synthesis_consistency(
    meeting: MeetingBundle,
    agenda_results: dict[str, AgendaAnalysisResult],
    report: SynthesisReport | None = None,
) -> SynthesisReport:
    """Block 11 안전망: 유효 ID 필터링 + 보수안 반대·보수위원장 찬성 모순 강제 탐지 (#23)."""
    valid_ids = set(agenda_results.keys())
    recheck = [aid for aid in (report.recheck_agenda_ids if report else []) if aid in valid_ids]
    issues = list(report.issues) if report else []

    sops = [r for r in agenda_results.values() if r.agenda.agenda_type == AgendaType.SAY_ON_PAY]
    chairs = [
        r
        for r in agenda_results.values()
        if r.agenda.agenda_type == AgendaType.DIRECTOR_ELECTION
        and r.agenda.extracted_facts.get("is_comp_committee_chair")
    ]
    for sop in sops:
        sop_vote = sop.selected_draft.recommended_vote
        sop_flagged = sop.selected_draft.engagement_flag
        for chair in chairs:
            if chair.agenda.agenda_id in recheck:
                continue
            if (
                sop_vote == VoteChoice.AGAINST
                and chair.selected_draft.recommended_vote == VoteChoice.FOR
            ):
                recheck.append(chair.agenda.agenda_id)
                issues.append(
                    SynthesisIssue(
                        issue_id="SYN-COMP-CHAIR-01",
                        related_agenda_ids=[sop.agenda.agenda_id, chair.agenda.agenda_id],
                        description=(
                            f"보수 안건({sop.agenda.agenda_id})은 반대(AGAINST)이나 "
                            f"보수위원장 선임({chair.agenda.agenda_id})은 찬성(FOR)으로 정책 일관성 모순 -> Block 9 재검증 필요."
                        ),
                        suggested_action="보수위원장 선임 안건 Block 9 재검증 및 Tier 상향",
                    )
                )
            elif sop_flagged and chair.final_tier >= 2:
                recheck.append(chair.agenda.agenda_id)
                issues.append(
                    SynthesisIssue(
                        issue_id="SYN-COMP-CHAIR-02",
                        related_agenda_ids=[sop.agenda.agenda_id, chair.agenda.agenda_id],
                        description=(
                            f"보수 안건({sop.agenda.agenda_id})에 관여 플래그가 부여되어 "
                            f"보수위원장({chair.agenda.agenda_id}) 선임과 연계 점검(Block 9 재검증 및 최소 Tier 2) 수행."
                        ),
                        suggested_action="보수위원장 안건 Block 9 재검증 및 최소 Tier 2 노출",
                    )
                )
    return SynthesisReport(
        meeting_id=meeting.meeting_id,
        has_contradiction=bool(issues or recheck),
        issues=issues,
        recheck_agenda_ids=list(dict.fromkeys(recheck)),
    )


class MockAgentLLMClient:
    """기획서 데모 시나리오 1~5 및 자기 수리 경로를 정확히 재현하는 결정론적 Mock LLM 클라이언트."""

    def plan_investigation(
        self,
        agenda: AgendaItem,
        pre_tier: PreTierResult,
        mapped_rules: list[dict[str, Any]],
        budget: SearchBudget,
        precedents: list[Precedent],
        lessons: list[LessonMemory],
        replan_reason: str | None = None,
        human_instruction: str | None = None,
        human_question_answer: str | None = None,
        missing_queries: list[str] | None = None,
        additional_filing_note: str | None = None,
    ) -> InvestigationPlan:
        mapped_rule_ids = [r["rule_id"] for r in mapped_rules]
        lesson_ids = [l.lesson_id for l in lessons]

        # 공개 자료로 판단 불가한 내부 확인 필요 플래그 -> 담당자 질문 도구 발동 (기획서 p.5~6)
        question_for_human: str | None = None
        if agenda.extracted_facts.get("requires_human_clarification") and not human_question_answer:
            question_for_human = str(
                agenda.extracted_facts.get(
                    "clarification_question",
                    "공개 자료에 비공개 기업 관여 이력이 확인되지 않습니다. 최근 기업 대화 결과를 입력해 주세요.",
                )
            )

        # 추가 공시(DEFA14A / 8-K) 재계획 분기 (기획서 p.5)
        if additional_filing_note:
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=f"추가 공시({additional_filing_note}) 반영에 따라 해당 안건의 신규 근거를 재탐색한다.",
                required_evidence=["추가 공시(DEFA14A/8-K) 원문", "기존 초안 대비 변동 사항"],
                planned_queries=["DEFA14A supplemental proxy amendment compensation"],
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                replan_reason=f"추가 공시 감지: {additional_filing_note}",
                question_for_human=question_for_human,
            )

        # 재계획(담당자 지시) 분기
        if human_instruction:
            queries = (
                [
                    "Shareholder Engagement 2025 Say-on-Pay Response excise tax gross-up",
                    human_instruction,
                ]
                if agenda.agenda_type == AgendaType.SAY_ON_PAY
                else [human_instruction]
            )
            if missing_queries:
                queries.extend(missing_queries)
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=f"담당자 지시('{human_instruction}')에 따라 작년 반대 사유 해소 여부를 원문에서 검증한다.",
                required_evidence=[
                    "전년 주주 관여 및 제도 개선 공시 원문",
                    "작년 KIC N-PX 반대 사유 대조",
                ],
                planned_queries=queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                replan_reason=f"담당자 지시: {human_instruction}",
                question_for_human=question_for_human,
            )

        # 재계획(Auditor 근거 부족) 분기
        if replan_reason and missing_queries:
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis="1차 조사에서 누락된 각주/예외 사정 원문을 추가 탐색하여 판단을 보정한다.",
                required_evidence=[
                    "Summary Compensation Table 각주 원문",
                    "예외 보상 성과연동 조건",
                ],
                planned_queries=missing_queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                replan_reason=replan_reason,
                question_for_human=question_for_human,
            )

        # Tier 3: 탐색 생략 (기획서 p.5~6 비용 -45% 핵심)
        if budget.skip_investigation:
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis="사전 Tier 3(기존 정책 충족) 안건으로 추가 탐색을 생략하고 기본 초안만 생성한다.",
                required_evidence=["기본 추출 표 1건"],
                planned_queries=[],
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                question_for_human=question_for_human,
            )

        # 초기 계획 (안건 유형별)
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            # 1차 계획은 보수 표(source_doc_ids로 이미 로드됨)만 본다. 예외 보상 각주는
            # Auditor가 누락을 잡아 재탐색하거나(데모 시나리오 2), 교훈 메모리가 쌓이면
            # 다음 기업부터 1차 계획에 자동 반영된다(학습 루프).
            queries: list[str] = []
            # 교훈 메모리가 축적되어 있으면 1차 계획부터 각주/예외 쿼리를 자동 반영 (학습 루프)
            for lesson in lessons:
                if lesson.recommended_query and lesson.recommended_query not in queries:
                    queries.append(lesson.recommended_query)
            raw_yoy = _to_float(agenda.extracted_facts.get("ceo_pay_yoy_pct"))
            yoy_txt = f"CEO 보수 변동({raw_yoy:+.1f}% YoY)" if raw_yoy is not None else "보수 구성"
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=(
                    f"{yoy_txt} 및 선례/레드 플래그가 존재하므로 "
                    "성과-보수 연계성과 예외 보상 각주 사유를 확인해야 한다."
                ),
                required_evidence=[
                    "Summary Compensation Table 보수 구성",
                    "작년 KIC N-PX 투표 및 동종 선례 대조",
                ],
                planned_queries=queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                question_for_human=question_for_human,
            )

        if agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            name = agenda.extracted_facts.get("director_name", "이사")
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=f"{name} 후보의 겸직 수·이사회 참석률 예외 각주 및 위원회 책임을 확인한다.",
                required_evidence=["이사 프로필 표", "이사회 참석률 각주"],
                planned_queries=[f"{name} Board Attendance Footnote public company boards"],
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                question_for_human=question_for_human,
            )

        return InvestigationPlan(
            agenda_id=agenda.agenda_id,
            hypothesis="안건 핵심 표와 KIC 규칙 조항을 대조한다.",
            required_evidence=["안건 원문 표"],
            planned_queries=[agenda.title],
            mapped_rule_ids=mapped_rule_ids,
            budget=budget,
            applied_lesson_ids=lesson_ids,
            question_for_human=question_for_human,
        )

    def draft_votes(
        self,
        agenda: AgendaItem,
        plan: InvestigationPlan,
        evidences: list[EvidenceItem],
        precedents: list[Precedent],
        peer_precedents: list[Precedent],
        mapped_rules: list[dict[str, Any]],
        human_instruction: str | None = None,
        human_question_answer: str | None = None,
        recalculated_metrics: dict[str, float] | None = None,
        audit_feedback: str | None = None,
    ) -> list[VoteDraft]:
        doc_ids = {e.doc_id for e in evidences}
        non_empty_ev_ids = {e.doc_id for e in evidences if e.snippet.strip()}
        non_empty_src = (
            [d for d in agenda.source_doc_ids if d in non_empty_ev_ids]
            or [e.doc_id for e in evidences if e.snippet.strip()][:1]
            or agenda.source_doc_ids
            or sorted(doc_ids)
        )
        all_prec_ids = list(
            dict.fromkeys(
                p.precedent_id
                for p in (*precedents, *peer_precedents)
                if p.status == PrecedentStatus.CONFIRMED and p.rationale.strip()
            )
        )
        num_samples = max(1, plan.budget.draft_samples)

        recalc = recalculated_metrics or {}
        raw_yoy = _to_float(
            recalc.get("ceo_pay_yoy_pct", agenda.extracted_facts.get("ceo_pay_yoy_pct"))
        )
        effective_yoy = raw_yoy if raw_yoy is not None else 0.0

        # 1. 보수 안건 (A사/B사 및 DEFA14A 추가 공시 시나리오)
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            footnote_docs = [e for e in evidences if e.kind == "footnote"]
            response_docs = [e for e in evidences if "RESP" in e.doc_id or "DEFA" in e.doc_id]
            has_perf_one_off = any(
                "one-time" in e.snippet.lower()
                and "performance" in e.snippet.lower()
                and ("$7.5m" in e.snippet.lower() or "100% performance-vested" in e.snippet.lower())
                for e in footnote_docs
            )
            has_discretionary_no_perf = any(
                "discretionary" in e.snippet.lower() and "no performance" in e.snippet.lower()
                for e in footnote_docs
            )
            yoy_label = (
                f"{raw_yoy:+.1f}% YoY 급증"
                if (raw_yoy is not None and raw_yoy >= 20.0)
                else (f"{raw_yoy:+.1f}% YoY 변동" if raw_yoy is not None else "변동(원문 미확정)")
            )
            table_id = (
                next((d for d in agenda.source_doc_ids if d in non_empty_ev_ids), None)
                or next((e.doc_id for e in evidences if e.snippet.strip()), None)
                or (agenda.source_doc_ids[0] if agenda.source_doc_ids else None)
                or next(iter(doc_ids), "UNKNOWN-DOC")
            )

            if has_discretionary_no_perf:
                fn_id = footnote_docs[0].doc_id
                peer_note = (
                    f" 직전 확정 선례({peer_precedents[0].precedent_id}: 성과조건부 일회성 보상만 찬성)와 "
                    "대조 시 본 안건은 비성과 재량 보상으로 반대 사유에 해당합니다."
                    if peer_precedents
                    else ""
                )
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.89,
                    summary=(
                        f"CEO 보수 {yoy_label} 및 각주({fn_id}) 확인 결과 "
                        f"성과조건 없는 재량 특별 보상으로 확인되어 반대 초안을 제시합니다.{peer_note}"
                    ),
                    claims=[
                        Claim(
                            statement=(
                                f"CEO 보수 {yoy_label} 관련 각주({fn_id})상 "
                                "성과 조건 없는 일회성 재량 보너스가 포함됨."
                            ),
                            evidence_ids=[table_id, fn_id],
                            rule_ids=["L1-COMP-01", "L2-COMP-01", "RF-COMP-03"],
                        )
                    ],
                    counter_argument=(
                        "찬성 논거: 경영진 교체기 인재 유지 목적의 단발성 보상이라는 이사회 설명을 참작할 수 있음."
                    ),
                    cited_precedent_ids=all_prec_ids,
                )
            elif has_perf_one_off and response_docs:
                fn_id = footnote_docs[0].doc_id
                resp_id = response_docs[0].doc_id
                extra_note = (
                    f" 담당자 확인('{human_question_answer}') 반영."
                    if human_question_answer
                    else ""
                )
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=True,
                    confidence=0.86,
                    summary=(
                        "작년 KIC 반대 사유(세금 대납)가 폐지되었고 성과주 비중이 65%로 상향되었으며, "
                        f"CEO 보수 급증분({effective_yoy:+.1f}%)은 인수 연동 100% 성과조건부 일회성 보상임이 "
                        f"각주에서 확인되어 '찬성 + 관여 플래그' 초안을 제시합니다.{extra_note}"
                    ),
                    claims=[
                        Claim(
                            statement="전년 반대 사유였던 세금 대납(Gross-up)을 2026년 1월 폐지하고 성과주 비중을 50%→65%로 상향함.",
                            evidence_ids=[resp_id],
                            rule_ids=["L1-COMP-01", "RF-COMP-02"],
                        ),
                        Claim(
                            statement=f"CEO 보수 {effective_yoy:+.1f}% 급증은 $7.5M 일회성 특별 보상 때문이며 100% 3년 성과연동 조건부로 제외 시 +4.8% 증가.",
                            evidence_ids=[table_id, fn_id],
                            rule_ids=["L1-COMP-01", "RF-COMP-03"],
                        ),
                    ],
                    counter_argument=(
                        "반대 논거: TSR(8.4%)이 피어 중앙값(14.2%)을 하회하는 상황에서 "
                        "$7.5M 규모 일회성 특별 보상 부여는 여전히 과도한 재량 보상으로 해석될 여지가 있음."
                    ),
                    cited_precedent_ids=all_prec_ids,
                )
            elif has_perf_one_off:
                fn_id = footnote_docs[0].doc_id
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=True,
                    confidence=0.81,
                    summary=(
                        f"각주({fn_id}) 재탐색 결과 보수 급증({effective_yoy:+.1f}%)은 100% 성과연동 일회성 특별 보상에 기인하여 "
                        "'찬성 + 관여 플래그'로 판정을 보정했습니다(작년 KIC 반대 선례와 상충하여 Tier 1 원문 확인 필요)."
                    ),
                    claims=[
                        Claim(
                            statement=f"CEO 총보수는 {effective_yoy:+.1f}% 증가했으나 각주({fn_id})상 $7.5M 일회성 성과연동 보상 제외 시 경상 보수는 +4.8% 증가.",
                            evidence_ids=[table_id, fn_id],
                            rule_ids=["L1-COMP-01", "RF-COMP-03"],
                        )
                    ],
                    counter_argument=(
                        "반대 논거: 2025년 KIC 반대 이력 및 피어 대비 낮은 TSR(8.4% vs 14.2%)을 감안하면 "
                        "일회성 보상에 대한 엄격한 반대 입장 유지도 타당함."
                    ),
                    cited_precedent_ids=all_prec_ids,
                )
            else:
                support_pct = agenda.prior_year_support_pct
                tsr = _to_float(agenda.extracted_facts.get("company_tsr_pct"))
                peer_tsr = _to_float(agenda.extracted_facts.get("peer_median_tsr_pct"))
                yoy_ge_30 = raw_yoy is not None and effective_yoy >= 30.0
                tsr_below = tsr is not None and peer_tsr is not None and tsr < peer_tsr
                has_comp_risk = bool(
                    agenda.detected_red_flags
                    or yoy_ge_30
                    or (support_pct is not None and support_pct < 80.0)
                )
                if has_comp_risk:
                    if yoy_ge_30 and tsr_below:
                        stmt = f"CEO 총보수가 {effective_yoy:+.1f}% YoY 급증했으나 TSR이 피어 중앙값 미만임."
                        summary_txt = f"CEO 보수 {effective_yoy:+.1f}% 급증 대비 TSR 부진으로 반대 초안(단, Stock Awards 각주 미확인)."
                        r_ids = ["L2-COMP-01", "RF-COMP-03"]
                    elif yoy_ge_30:
                        stmt = f"CEO 총보수가 {effective_yoy:+.1f}% YoY 급증하여 성과 연계성 확인이 필요함."
                        summary_txt = f"CEO 보수 {effective_yoy:+.1f}% 급증 신호로 반대 초안(단, 각주·성과 연계 확인 필요)."
                        r_ids = ["L1-COMP-01", *(agenda.detected_red_flags or ["L2-COMP-01"])]
                    else:
                        stmt = "보수 레드 플래그 또는 전년 저조한 지지율이 확인됨."
                        summary_txt = "보수 레드 플래그·지지율 위험 신호로 반대 초안을 제시합니다."
                        r_ids = ["L1-COMP-01", *(agenda.detected_red_flags or [])]
                    base = VoteDraft(
                        agenda_id=agenda.agenda_id,
                        recommended_vote=VoteChoice.AGAINST,
                        engagement_flag=False,
                        confidence=0.68,
                        summary=summary_txt,
                        claims=[Claim(statement=stmt, evidence_ids=[table_id], rule_ids=r_ids)],
                        counter_argument="찬성 논거: 원문 표에 언급된 각주(Footnote)에 일회성 인수 보상 등 예외 사유가 존재할 수 있어 추가 확인 필요.",
                        cited_precedent_ids=all_prec_ids,
                    )
                else:
                    base = VoteDraft(
                        agenda_id=agenda.agenda_id,
                        recommended_vote=VoteChoice.FOR,
                        engagement_flag=False,
                        confidence=0.88,
                        summary="원문 보수 표 검토 결과 특이 레드 플래그 및 과도한 보수 급증 신호가 없어 찬성 초안을 제시합니다.",
                        claims=[
                            Claim(
                                statement="원문 보수 표 기준 레드 플래그 및 과도한 보수 인상 신호 미감지.",
                                evidence_ids=[table_id],
                                rule_ids=["L1-COMP-01"],
                            )
                        ],
                        counter_argument="반대 논거: 세부 성과목표(Non-GAAP 조정 등) 공시 충분성에 대한 점검 여지가 있음.",
                        cited_precedent_ids=all_prec_ids,
                    )

        # 2. 이사 선임 안건
        elif agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            facts = agenda.extracted_facts
            name = facts.get("director_name") or agenda.title
            raw_boards = facts.get("outside_boards")
            boards = int(raw_boards) if raw_boards is not None else None
            raw_att = facts.get("attendance_pct")
            attendance = float(raw_att) if raw_att is not None else None
            att_below_75 = bool(facts.get("attendance_below_75")) or (
                attendance is not None and attendance < 75.0
            )
            max_boards = 2 if facts.get("is_active_ceo") else 4
            overboarded = boards is not None and boards > max_boards
            fn_ids = [e.doc_id for e in evidences if e.kind == "footnote"]
            unexcused_low_att = att_below_75 and not fn_ids
            rights_issue = bool(facts.get("shareholder_rights_issue"))
            src_ids = non_empty_src

            if overboarded or rights_issue or unexcused_low_att:
                ev_ids = sorted(set(src_ids + fn_ids))
                claims = []
                if att_below_75:
                    att_stmt = (
                        f"이사회 참석률 {attendance:.0f}% 미달은 예정된 수술 사유로 각주에 소명됨."
                        if (fn_ids and attendance is not None)
                        else "이사회 참석률 기준(75%) 미달 및 정당한 예외 사유 소명 미확인."
                    )
                    claims.append(
                        Claim(
                            statement=att_stmt,
                            evidence_ids=fn_ids or src_ids,
                            rule_ids=["L1-DIR-03", "L3-DIR-01"],
                        )
                    )
                if overboarded and boards is not None:
                    claims.append(
                        Claim(
                            statement=f"상장사 사외이사 {boards}곳 겸직으로 KIC 과다 겸직 기준({max_boards}곳)을 초과함.",
                            evidence_ids=ev_ids,
                            rule_ids=["L1-DIR-02", "L3-DIR-02"],
                        )
                    )
                if rights_issue:
                    claims.append(
                        Claim(
                            statement="주주권리 보호 미흡 사안(초다수결 유지)에 책임이 있음.",
                            evidence_ids=src_ids,
                            rule_ids=["L1-DIR-04"],
                        )
                    )
                if overboarded and attendance is not None and attendance < 75.0:
                    sum_txt = f"{name}: 출석률 미달({attendance:.0f}%)은 예외 각주로 소명되나, 상장사 {boards}곳 과다 겸직(기준 {max_boards}곳 초과)으로 반대."
                elif unexcused_low_att:
                    sum_txt = f"{name}: 이사회 참석률 기준(75%) 미달 및 예외 소명 미확인으로 반대."
                else:
                    sum_txt = (
                        f"{name}: 이사 결격 사유(과다 겸직 또는 주주권 침해 책임) 확인으로 반대."
                    )
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.91,
                    summary=sum_txt,
                    claims=claims,
                    counter_argument="찬성 논거: 감사위원회 핵심 전문성 및 일시적 참석률 저하를 참작할 수 있음.",
                    cited_precedent_ids=all_prec_ids,
                )
            else:
                if attendance is not None and boards is not None:
                    sum_txt = f"{name}: 참석률 {attendance:.0f}%, 겸직 {boards}곳으로 이사 선임 기준 충족(찬성)."
                    stmt = f"{name}은 독립이사로서 참석률 {attendance:.0f}%, 상장사 겸직 {boards}곳으로 결격 사유 없음."
                else:
                    sum_txt = f"{name}: 원문상 결격 사유(출석률 75% 미달·과다 겸직) 미감지로 이사 선임 기준 충족(찬성)."
                    stmt = f"{name} 후보 원문 검토 결과 출석률 미달·과다 겸직 등 결격 사유 미감지."
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=False,
                    confidence=0.90,
                    summary=sum_txt,
                    claims=[Claim(statement=stmt, evidence_ids=src_ids, rule_ids=["L1-DIR-01"])],
                    counter_argument="반대 논거: 보수위원회 위원장으로서 보수 안건에 대한 책임 연계 검토가 필요할 수 있음.",
                    cited_precedent_ids=all_prec_ids,
                )

        # 3~4. 외부감사인 · 정관 변경 · 주주제안 · 기타 안건 (안건 유형별 조항 매핑·수치 창작 금지)
        else:
            ev_ids = non_empty_src

            def _mk(
                vote: VoteChoice,
                conf: float,
                summary: str,
                stmt: str,
                r_ids: list[str],
                counter: str,
            ) -> VoteDraft:
                return VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=vote,
                    confidence=conf,
                    summary=summary,
                    claims=[Claim(statement=stmt, evidence_ids=ev_ids, rule_ids=r_ids)],
                    counter_argument=counter,
                    cited_precedent_ids=all_prec_ids,
                )

            if agenda.agenda_type == AgendaType.AUDITOR_RATIFICATION:
                raw_ratio = _to_float(
                    recalc.get(
                        "non_audit_fee_ratio", agenda.extracted_facts.get("non_audit_fee_ratio")
                    )
                )
                if raw_ratio is not None and raw_ratio > 0.50:
                    pct = raw_ratio * 100
                    base = _mk(
                        VoteChoice.AGAINST,
                        0.92,
                        f"비감사 보수 비율 {pct:.1f}%(>50%) 초과로 독립성 우려 -> 반대.",
                        f"외부감사인 비감사 보수 비율 {pct:.1f}%로 기준(50%)을 초과함.",
                        ["L3-AUD-01"],
                        "찬성 논거: 일회성 세무·실사 자문 비용일 경우 예외 참작 여지가 있음.",
                    )
                elif raw_ratio is not None:
                    pct = raw_ratio * 100
                    base = _mk(
                        VoteChoice.FOR,
                        0.95,
                        f"비감사 보수 비율 {pct:.1f}%(<=50%)로 기존 정책 충족 -> 찬성(Tier 3).",
                        f"외부감사인 비감사 보수 비율 {pct:.1f}%로 기준(50%) 이내.",
                        ["L3-AUD-01"],
                        "반대 논거: 장기 감사인 연속 수임에 따른 독립성 점검 필요.",
                    )
                else:
                    base = _mk(
                        VoteChoice.FOR,
                        0.82,
                        "외부감사인 선임 원문 확인(비감사 보수 비율 수치 미추출) -> 기본 찬성 초안.",
                        "감사인 추인 원문 확인(보수 표 세부 비율 미기재로 결격 신호 미감지).",
                        ["L3-AUD-01"],
                        "반대 논거: 감사 보수 세부 내역 원문 대조가 필요할 수 있음.",
                    )
            elif agenda.agenda_type == AgendaType.CHARTER_AMENDMENT:
                base = _mk(
                    VoteChoice.FOR,
                    0.80,
                    "정관 변경 안건 원문 검토 결과 주주권 침해 조항 미감지 -> 찬성 초안(담당자 확인 대상).",
                    "정관 변경 원문 검토(단순과반 등 주주권리 기준 대조).",
                    ["L1-GOV-02"],
                    "반대 논거: 세부 정관 문구가 소수주주 권리를 제한하는지 원문 조문 확인 필요.",
                )
            elif agenda.agenda_type == AgendaType.SHAREHOLDER_PROPOSAL:
                base = _mk(
                    VoteChoice.FOR,
                    0.74,
                    "주주제안 안건으로 주주권리 강화 원칙에 따른 심층 검토 초안 제시.",
                    "주주제안 원문 및 이사회 반대 의견서 대조 검토.",
                    ["L1-GOV-01"],
                    "반대 논거: 기존 지배구조 정책으로 취지가 달성되었거나 과도한 비용을 유발할 수 있음.",
                )
            else:
                kind = agenda.extracted_facts.get("proposal_kind") or "일반"
                base = _mk(
                    agenda.management_rec or VoteChoice.FOR,
                    0.78,
                    f"기타 안건({kind}: {agenda.title}) 원문 및 지배구조 원칙 검토 초안.",
                    f"기타 안건({kind}) 원문 검토 완료.",
                    ["L1-GOV-01"],
                    "반대 논거: 지분 희석률 또는 세부 조건에 대한 추가 검토 여지가 있음.",
                )

        return [base.model_copy(update={"sample_index": i + 1}) for i in range(num_samples)]

    def audit_draft(
        self,
        agenda: AgendaItem,
        draft: VoteDraft,
        evidences: list[EvidenceItem],
        valid_doc_ids: set[str],
        valid_rule_ids: set[str],
        replan_count: int,
        recalculated_metrics: dict[str, float] | None = None,
        synthesis_feedback: str | None = None,
    ) -> AuditResult:
        # 1. 결정론적 인용 무결성 검사 (환각 가드)
        ok, invalid = validate_citations_deterministic(draft, valid_doc_ids, valid_rule_ids)
        if not ok:
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.INVALID_CITATION,
                repair_action=RepairAction.REDRAFT,
                confidence=0.40,
                notes=f"유효하지 않은 근거/조항 ID 인용 발견: {invalid}",
                invalid_ids=invalid,
            )

        # 2. 결정론적 수치 오류 검증 -> 코드 재계산(RECALCULATE) 수리 경로 (기획서 p.5~6)
        if (num_err := check_numeric_consistency(agenda, recalculated_metrics)) is not None:
            return num_err

        # 3. 데모 시나리오 2: 보수 표에 'Footnote' 참조가 있으나 각주 원문 미확보 시 재탐색 지시
        has_footnote_evidence = any(e.kind == "footnote" for e in evidences)
        mentions_footnote = any("footnote" in e.snippet.lower() for e in evidences)
        if (
            agenda.agenda_type == AgendaType.SAY_ON_PAY
            and mentions_footnote
            and not has_footnote_evidence
        ):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.MISSING_EVIDENCE,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.55,
                notes="Summary Compensation Table에 'Footnote' 참조가 있으나 각주 원문이 탐색되지 않아 재탐색 필요.",
                missing_queries=["Footnote special retention discretionary award performance"],
            )

        # 4. Block 11 Synthesis 모순 피드백으로 Block 9 재검증에 회부된 경우 (기획서 p.5)
        if synthesis_feedback:
            if "반대(AGAINST)" in synthesis_feedback and draft.recommended_vote == VoteChoice.FOR:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.RULE_CONFLICT,
                    repair_action=RepairAction.ESCALATE_TIER1,
                    confidence=0.62,
                    notes=(
                        f"[Synthesis 재검증] {synthesis_feedback} — 보수위원장 책임(L1-DIR-01)과 "
                        "개별 결격 없음이 충돌하여 판단 보류 및 Tier 1 상향."
                    ),
                )
            return AuditResult(
                passed=True,
                failure_type=AuditFailureType.NONE,
                repair_action=RepairAction.ACCEPT,
                confidence=min(draft.confidence, 0.80),
                notes=f"[Synthesis 재검증 완료] {synthesis_feedback} — 연계 검토 노트 반영 및 최소 Tier 2 유지.",
            )

        # 5. 정상 통과
        return AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=draft.confidence,
            notes="인용 무결성, 수치 정합성, 예외 각주 확인 완료.",
        )

    def check_meeting_synthesis(
        self,
        meeting: MeetingBundle,
        agenda_results: dict[str, AgendaAnalysisResult],
    ) -> SynthesisReport:
        """Block 11: 주총 단위 안건 간 모순 점검 (시나리오 4: 보수안 <-> 보수위원 선임)."""
        return enforce_synthesis_consistency(meeting, agenda_results)
