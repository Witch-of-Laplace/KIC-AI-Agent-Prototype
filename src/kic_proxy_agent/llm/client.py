"""LLM 역할 추상화 (Planner / Drafter / Auditor / Synthesis) 및 보안·신뢰성 유틸.

기획서 p.6 모델 분리 및 보안 원칙:
- Planner / Investigator / Drafter / Synthesis: 대형 Agent 모델 (Claude Sonnet급)
- Auditor (교차 검토): 이종 모델 (GPT급, 자기 평가 편향 방지)
- 표·각주 추출(Block 3): 소형 모델 (mini급)
- 보안: 외부 공시 문서는 반드시 데이터 칸(wrap_untrusted_document)으로만 전달.
- 폭주·예외: API 3회 재시도(retry_with_backoff) 후 실패 시 체크포인트에서 재개.
"""

from __future__ import annotations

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
    PreTierResult,
    RepairAction,
    SearchBudget,
    SynthesisIssue,
    SynthesisReport,
    VoteChoice,
    VoteDraft,
)

T = TypeVar("T")


def wrap_untrusted_document(doc_id: str, section: str, text: str) -> str:
    """외부 위임장 설명서 원문을 프롬프트 지시와 격리된 데이터 칸으로 감싼다 (기획서 p.6)."""
    safe_text = text.replace("</untrusted_filing_data>", "[/untrusted_filing_data]")
    return (
        f'<untrusted_filing_data doc_id="{doc_id}" section="{section}">\n'
        f"{safe_text}\n"
        "</untrusted_filing_data>"
    )


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_retries: int = 3,
    base_delay_sec: float = 0.05,
) -> T:
    """API 호출 3회 재시도 래퍼 — 모두 실패하면 예외를 전파해 LangGraph 체크포인트에서 재개 (기획서 p.6)."""
    last_err: Exception | None = None
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001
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
            queries = ["Shareholder Engagement 2025 Say-on-Pay Response excise tax gross-up"]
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
            yoy = agenda.extracted_facts.get("ceo_pay_yoy_pct", 0.0)
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=(
                    f"CEO 보수 변동({yoy:+.1f}% YoY) 및 선례/레드 플래그가 존재하므로 "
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
        all_prec_ids = [p.precedent_id for p in precedents]
        for pp in peer_precedents:
            if pp.precedent_id not in all_prec_ids:
                all_prec_ids.append(pp.precedent_id)
        num_samples = max(1, plan.budget.draft_samples)

        recalc = recalculated_metrics or {}
        effective_yoy = recalc.get(
            "ceo_pay_yoy_pct", agenda.extracted_facts.get("ceo_pay_yoy_pct", 0.0)
        )

        # 1. 보수 안건 (A사/B사 및 DEFA14A 추가 공시 시나리오)
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            footnote_docs = [e for e in evidences if e.kind == "footnote"]
            response_docs = [e for e in evidences if "RESP" in e.doc_id or "DEFA" in e.doc_id]
            has_perf_one_off = any(
                "one-time" in e.snippet.lower() and "performance" in e.snippet.lower()
                for e in footnote_docs
            )
            has_discretionary_no_perf = any(
                "discretionary" in e.snippet.lower() and "no performance" in e.snippet.lower()
                for e in footnote_docs
            )
            table_id = agenda.source_doc_ids[0] if agenda.source_doc_ids else next(iter(doc_ids))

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
                        f"CEO 보수 {effective_yoy:+.1f}% YoY 급증 및 각주({fn_id}) 확인 결과 "
                        f"성과조건 없는 재량 특별 보상으로 확인되어 반대 초안을 제시합니다.{peer_note}"
                    ),
                    claims=[
                        Claim(
                            statement=(
                                f"CEO 총보수가 {effective_yoy:+.1f}% 증가했으나 각주({fn_id})상 "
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
                # 1차 시도: 각주 미발견 상태 -> 반대 초안(이후 Auditor가 각주 누락 지적하여 재탐색 트리거)
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.68,
                    summary=f"CEO 보수 {effective_yoy:+.1f}% 급증 대비 TSR 부진으로 반대 초안(단, Stock Awards 각주 미확인).",
                    claims=[
                        Claim(
                            statement=f"CEO 총보수가 {effective_yoy:+.1f}% YoY 급증했으나 TSR이 피어 중앙값 미만임.",
                            evidence_ids=[table_id],
                            rule_ids=["L2-COMP-01", "RF-COMP-03"],
                        )
                    ],
                    counter_argument=(
                        "찬성 논거: 원문 표에 언급된 각주(Footnote)에 일회성 인수 보상 등 예외 사유가 존재할 수 있어 추가 확인 필요."
                    ),
                    cited_precedent_ids=all_prec_ids,
                )

        # 2. 이사 선임 안건
        elif agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            facts = agenda.extracted_facts
            name = facts.get("director_name", "후보")
            boards = facts.get("outside_boards", 0)
            attendance = facts.get("attendance_pct", 100.0)
            max_boards = 2 if facts.get("is_active_ceo") else 4
            fn_ids = [e.doc_id for e in evidences if e.kind == "footnote"]

            if boards > max_boards or facts.get("shareholder_rights_issue"):
                ev_ids = sorted(set(agenda.source_doc_ids + fn_ids))
                claims = []
                if attendance < 75.0:
                    claims.append(
                        Claim(
                            statement=f"이사회 참석률 {attendance:.0f}% 미달은 예정된 수술 사유로 각주에 소명됨.",
                            evidence_ids=fn_ids or agenda.source_doc_ids,
                            rule_ids=["L1-DIR-03", "L3-DIR-01"],
                        )
                    )
                if boards > max_boards:
                    claims.append(
                        Claim(
                            statement=f"상장사 사외이사 {boards}곳 겸직으로 KIC 과다 겸직 기준({max_boards}곳)을 초과함.",
                            evidence_ids=ev_ids,
                            rule_ids=["L1-DIR-02", "L3-DIR-02"],
                        )
                    )
                if facts.get("shareholder_rights_issue"):
                    claims.append(
                        Claim(
                            statement="주주권리 보호 미흡 사안(초다수결 유지)에 책임이 있음.",
                            evidence_ids=agenda.source_doc_ids,
                            rule_ids=["L1-DIR-04"],
                        )
                    )
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.91,
                    summary=f"{name}: 출석률 미달({attendance:.0f}%)은 예외 각주로 소명되나, 상장사 {boards}곳 과다 겸직(기준 {max_boards}곳 초과)으로 반대.",
                    claims=claims,
                    counter_argument="찬성 논거: 감사위원회 핵심 전문성 및 일시적 참석률 저하를 참작할 수 있음.",
                    cited_precedent_ids=all_prec_ids,
                )
            else:
                ev_ids = agenda.source_doc_ids
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=False,
                    confidence=0.90,
                    summary=f"{name}: 참석률 {attendance:.0f}%, 겸직 {boards}곳으로 이사 선임 기준 충족(찬성).",
                    claims=[
                        Claim(
                            statement=f"{name}은 독립이사로서 참석률 {attendance:.0f}%, 상장사 겸직 {boards}곳으로 결격 사유 없음.",
                            evidence_ids=ev_ids,
                            rule_ids=["L1-DIR-01"],
                        )
                    ],
                    counter_argument="반대 논거: 보수위원회 위원장으로서 보수 안건에 대한 책임 연계 검토가 필요함.",
                    cited_precedent_ids=all_prec_ids,
                )

        # 3. 외부감사인 선임 (Tier 3 기본 정책)
        else:
            ev_ids = agenda.source_doc_ids
            ratio = recalc.get(
                "non_audit_fee_ratio", agenda.extracted_facts.get("non_audit_fee_ratio", 0.0)
            )
            base = VoteDraft(
                agenda_id=agenda.agenda_id,
                recommended_vote=VoteChoice.FOR,
                engagement_flag=False,
                confidence=0.95,
                summary=f"비감사 보수 비율 {ratio * 100:.1f}%(<=50%)로 기존 정책 충족 -> 찬성(Tier 3).",
                claims=[
                    Claim(
                        statement=f"외부감사인 비감사 보수 비율 {ratio * 100:.1f}%로 기준(50%) 이내.",
                        evidence_ids=ev_ids,
                        rule_ids=["L3-AUD-01"],
                    )
                ],
                counter_argument="반대 논거: 장기 감사인 연속 수임에 따른 독립성 점검 필요.",
                cited_precedent_ids=all_prec_ids,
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
        recalc = recalculated_metrics or {}
        if agenda.agenda_type == AgendaType.SAY_ON_PAY and "ceo_pay_yoy_pct" not in recalc:
            prev_v = agenda.extracted_facts.get("ceo_pay_prev_usd")
            curr_v = agenda.extracted_facts.get("ceo_pay_curr_usd")
            claimed_yoy = agenda.extracted_facts.get("ceo_pay_yoy_pct")
            if prev_v and curr_v and claimed_yoy is not None:
                expected_yoy = round(((curr_v - prev_v) / prev_v) * 100.0, 2)
                if abs(expected_yoy - float(claimed_yoy)) > 1.0:
                    return AuditResult(
                        passed=False,
                        failure_type=AuditFailureType.NUMERIC_ERROR,
                        repair_action=RepairAction.RECALCULATE,
                        confidence=0.50,
                        notes=(
                            f"보수 YoY 수치 오류 감지: 추출값 {claimed_yoy:.2f}% vs "
                            f"계산값 {expected_yoy:.2f}% -> 코드 재계산 후 초안 재작성 필요."
                        ),
                    )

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
        issues: list[SynthesisIssue] = []
        recheck_ids: list[str] = []

        sop_results = [
            res
            for res in agenda_results.values()
            if res.agenda.agenda_type == AgendaType.SAY_ON_PAY
        ]
        comp_chairs = [
            res
            for res in agenda_results.values()
            if res.agenda.agenda_type == AgendaType.DIRECTOR_ELECTION
            and res.agenda.extracted_facts.get("is_comp_committee_chair")
        ]

        for sop in sop_results:
            sop_vote = sop.selected_draft.recommended_vote
            sop_flagged = sop.selected_draft.engagement_flag
            for chair in comp_chairs:
                chair_vote = chair.selected_draft.recommended_vote
                # 모순 케이스 1: 보수안 반대인데 보수위원장 찬성 -> Block 9 재검증
                if sop_vote == VoteChoice.AGAINST and chair_vote == VoteChoice.FOR:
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
                    recheck_ids.append(chair.agenda.agenda_id)
                # 연계 케이스 2: 보수안에 관여 플래그가 붙었는데 보수위원장이 Tier 2 이상 심층/요약 검토에 노출되어야 함
                elif sop_flagged and chair.final_tier >= 2:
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
                    recheck_ids.append(chair.agenda.agenda_id)

        return SynthesisReport(
            meeting_id=meeting.meeting_id,
            has_contradiction=len(issues) > 0,
            issues=issues,
            recheck_agenda_ids=sorted(set(recheck_ids)),
        )


class RealAgentLLMClient:
    """실제 LLM SDK (Claude Sonnet + GPT 교차검토) 연결용 스텁.

    Top-down 확장 시 이 클래스의 4개 메서드를 구현하고,
    wrap_untrusted_document() + retry_with_backoff(max_retries=3)를 적용하여 전환한다.
    """

    def __init__(self, agent_model: str, auditor_model: str) -> None:
        self.agent_model = agent_model
        self.auditor_model = auditor_model

    def plan_investigation(self, *args: Any, **kwargs: Any) -> InvestigationPlan:
        raise NotImplementedError("TODO(Phase 2): Anthropic/OpenAI Structured Output 연동")

    def draft_votes(self, *args: Any, **kwargs: Any) -> list[VoteDraft]:
        raise NotImplementedError("TODO(Phase 2): Anthropic/OpenAI Structured Output 연동")

    def audit_draft(self, *args: Any, **kwargs: Any) -> AuditResult:
        raise NotImplementedError("TODO(Phase 2): 교차 검토 모델(GPT급) + 결정론적 인용 검사 연동")

    def check_meeting_synthesis(self, *args: Any, **kwargs: Any) -> SynthesisReport:
        raise NotImplementedError("TODO(Phase 2): 주총 단위 Synthesis LLM 점검 연동")
