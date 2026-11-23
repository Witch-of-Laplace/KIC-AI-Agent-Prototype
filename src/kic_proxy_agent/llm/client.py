"""LLM 역할 추상화 (Planner / Drafter / Auditor / Synthesis).

기획서 p.6 모델 분리 원칙:
- Planner / Investigator / Drafter / Synthesis: 대형 Agent 모델 (Claude Sonnet급)
- Auditor (교차 검토): 이종 모델 (GPT급, 자기 평가 편향 방지)
- 표·각주 추출(Block 3): 소형 모델 (mini급)

Top-down 설계:
- MockAgentLLMClient로 API 키 없이 전체 LangGraph 루프와 데모 시나리오 1~5를 즉시 검증.
- 이후 RealAgentLLMClient의 각 메서드만 Anthropic/OpenAI SDK + Pydantic Structured Output으로 구현.
"""

from __future__ import annotations

from typing import Any, Protocol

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
        missing_queries: list[str] | None = None,
    ) -> InvestigationPlan: ...

    def draft_votes(
        self,
        agenda: AgendaItem,
        plan: InvestigationPlan,
        evidences: list[EvidenceItem],
        precedents: list[Precedent],
        mapped_rules: list[dict[str, Any]],
        human_instruction: str | None = None,
    ) -> list[VoteDraft]: ...

    def audit_draft(
        self,
        agenda: AgendaItem,
        draft: VoteDraft,
        evidences: list[EvidenceItem],
        valid_doc_ids: set[str],
        valid_rule_ids: set[str],
        replan_count: int,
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
    """기획서 데모 시나리오 1~5를 정확히 재현하는 결정론적 Mock LLM 클라이언트."""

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
        missing_queries: list[str] | None = None,
    ) -> InvestigationPlan:
        mapped_rule_ids = [r["rule_id"] for r in mapped_rules]
        lesson_ids = [l.lesson_id for l in lessons]

        # 재계획(담당자 지시 / Auditor 근거 부족) 분기
        if human_instruction:
            queries = ["Shareholder Engagement 2025 Say-on-Pay Response excise tax gross-up"]
            if missing_queries:
                queries.extend(missing_queries)
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=f"담당자 지시('{human_instruction}')에 따라 작년 반대 사유 해소 여부를 원문에서 검증한다.",
                required_evidence=["전년 주주 관여 및 제도 개선 공시 원문", "작년 KIC N-PX 반대 사유 대조"],
                planned_queries=queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                replan_reason=f"담당자 지시: {human_instruction}",
            )

        if replan_reason and missing_queries:
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis="1차 조사에서 누락된 각주/예외 사정 원문을 추가 탐색하여 판단을 보정한다.",
                required_evidence=["Summary Compensation Table 각주 원문", "예외 보상 성과연동 조건"],
                planned_queries=missing_queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
                replan_reason=replan_reason,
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
            )

        # 초기 계획 (안건 유형별)
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            queries = ["Summary Compensation Table CEO Total Compensation"]
            # 교훈 메모리가 이미 축적되어 있으면 1차부터 각주 쿼리를 자동 반영 (학습 루프 데모)
            for lesson in lessons:
                if lesson.recommended_query and lesson.recommended_query not in queries:
                    queries.append(lesson.recommended_query)
            return InvestigationPlan(
                agenda_id=agenda.agenda_id,
                hypothesis=(
                    "CEO 보수 급증(+50.3% YoY) 및 작년 KIC 반대 선례가 존재하므로 "
                    "성과-보수 연계성과 예외 보상 사유를 확인해야 한다."
                ),
                required_evidence=[
                    "Summary Compensation Table 보수 구성",
                    "작년 KIC N-PX 투표 선례 대조",
                ],
                planned_queries=queries,
                mapped_rule_ids=mapped_rule_ids,
                budget=budget,
                applied_lesson_ids=lesson_ids,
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
            )

        return InvestigationPlan(
            agenda_id=agenda.agenda_id,
            hypothesis="안건 핵심 표와 KIC 규칙 조항을 대조한다.",
            required_evidence=["안건 원문 표"],
            planned_queries=[agenda.title],
            mapped_rule_ids=mapped_rule_ids,
            budget=budget,
            applied_lesson_ids=lesson_ids,
        )

    def draft_votes(
        self,
        agenda: AgendaItem,
        plan: InvestigationPlan,
        evidences: list[EvidenceItem],
        precedents: list[Precedent],
        mapped_rules: list[dict[str, Any]],
        human_instruction: str | None = None,
    ) -> list[VoteDraft]:
        doc_ids = {e.doc_id for e in evidences}
        prec_ids = [p.precedent_id for p in precedents]
        num_samples = max(1, plan.budget.draft_samples)

        # 1. 보수 안건 (기획서 p.3 & p.8 시나리오 1, 2, 3 핵심)
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            has_footnote = "FN-COMP-4" in doc_ids
            has_response = "SEC-COMP-RESP-1" in doc_ids

            if has_footnote and has_response:
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=True,
                    confidence=0.86,
                    summary=(
                        "작년 KIC 반대 사유(세금 대납)가 폐지되었고 성과주 비중이 65%로 상향되었으며, "
                        "CEO 보수 급증분은 인수 연동 100% 성과조건부 일회성 보상임이 각주에서 확인되어 "
                        "'찬성 + 관여 플래그' 초안을 제시합니다."
                    ),
                    claims=[
                        Claim(
                            statement="전년 반대 사유였던 세금 대납(Gross-up)을 2026년 1월 폐지하고 성과주 비중을 50%→65%로 상향함.",
                            evidence_ids=["SEC-COMP-RESP-1"],
                            rule_ids=["L1-COMP-01", "RF-COMP-02"],
                        ),
                        Claim(
                            statement="CEO 보수 +50.3% 급증은 $7.5M 일회성 특별 보상 때문이며 100% 3년 성과연동 조건부로 제외 시 +4.8% 증가.",
                            evidence_ids=["SEC-COMP-TABLE-1", "FN-COMP-4"],
                            rule_ids=["L1-COMP-01", "RF-COMP-03"],
                        ),
                    ],
                    counter_argument=(
                        "반대 논거: TSR(8.4%)이 피어 중앙값(14.2%)을 하회하는 상황에서 "
                        "$7.5M 규모 일회성 특별 보상 부여는 여전히 과도한 재량 보상으로 해석될 여지가 있음."
                    ),
                    cited_precedent_ids=prec_ids,
                )
            elif has_footnote:
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.FOR,
                    engagement_flag=True,
                    confidence=0.81,
                    summary=(
                        "각주(Footnote 4) 재탐색 결과 보수 급증은 100% 성과연동 일회성 특별 보상에 기인하여 "
                        "'찬성 + 관여 플래그'로 판정을 보정했습니다(작년 KIC 반대 선례와 상충하여 Tier 1 원문 확인 필요)."
                    ),
                    claims=[
                        Claim(
                            statement="CEO 총보수는 $24.8M(+50.3% YoY)이나 각주 4에 따라 $7.5M 일회성 성과연동 보상 제외 시 경상 보수는 +4.8% 증가.",
                            evidence_ids=["SEC-COMP-TABLE-1", "FN-COMP-4"],
                            rule_ids=["L1-COMP-01", "RF-COMP-03"],
                        )
                    ],
                    counter_argument=(
                        "반대 논거: 2025년 KIC 반대 이력 및 피어 대비 낮은 TSR(8.4% vs 14.2%)을 감안하면 "
                        "일회성 보상에 대한 엄격한 반대 입장 유지도 타당함."
                    ),
                    cited_precedent_ids=prec_ids,
                )
            else:
                # 1차 시도: 각주 미발견 상태 -> 반대 초안(이후 Auditor가 각주 누락 지적하여 재탐색 트리거)
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.68,
                    summary="CEO 보수 +50.3% 급증 대비 TSR 부진으로 반대 초안(단, Stock Awards 각주 4 미확인).",
                    claims=[
                        Claim(
                            statement="CEO 총보수가 $16.5M에서 $24.8M(+50.3% YoY)로 급증했으나 TSR(8.4%)은 피어 중앙값(14.2%) 미만임.",
                            evidence_ids=["SEC-COMP-TABLE-1"],
                            rule_ids=["L2-COMP-01", "RF-COMP-03"],
                        )
                    ],
                    counter_argument=(
                        "찬성 논거: 원문 표에 언급된 Footnote 4에 일회성 인수 보상 등 예외 사유가 존재할 수 있어 추가 확인 필요."
                    ),
                    cited_precedent_ids=prec_ids,
                )

        # 2. 이사 선임 안건
        elif agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            facts = agenda.extracted_facts
            name = facts.get("director_name", "후보")
            boards = facts.get("outside_boards", 0)
            attendance = facts.get("attendance_pct", 100.0)

            if boards > 4:
                ev_ids = [d for d in ["SEC-DIR-02", "FN-DIR-02"] if d in doc_ids] or agenda.source_doc_ids
                base = VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    engagement_flag=False,
                    confidence=0.91,
                    summary=f"{name}: 출석률 미달(67%)은 수술 사유 각주로 소명되나, 상장사 {boards}곳 과다 겸직(기준 4곳 초과)으로 반대.",
                    claims=[
                        Claim(
                            statement=f"이사회 참석률 {attendance:.0f}% 미달은 예정된 수술 사유로 각주에 소명됨.",
                            evidence_ids=[d for d in ["FN-DIR-02"] if d in doc_ids] or ev_ids,
                            rule_ids=["L1-DIR-03", "L3-DIR-01"],
                        ),
                        Claim(
                            statement=f"상장사 사외이사 {boards}곳 겸직으로 KIC 과다 겸직 기준(4곳)을 초과함.",
                            evidence_ids=ev_ids,
                            rule_ids=["L1-DIR-02", "L3-DIR-02"],
                        ),
                    ],
                    counter_argument="찬성 논거: 감사위원회 핵심 전문성 및 수술로 인한 일시적 참석률 저하를 참작할 수 있음.",
                    cited_precedent_ids=prec_ids,
                )
            else:
                ev_ids = [d for d in ["SEC-DIR-01"] if d in doc_ids] or agenda.source_doc_ids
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
                    counter_argument="반대 논거: 보수위원회 위원장으로서 보수 안건(AG-03)에 대한 책임 연계 검토가 필요함.",
                    cited_precedent_ids=prec_ids,
                )

        # 3. 외부감사인 선임 (Tier 3 기본 정책)
        else:
            ev_ids = agenda.source_doc_ids
            base = VoteDraft(
                agenda_id=agenda.agenda_id,
                recommended_vote=VoteChoice.FOR,
                engagement_flag=False,
                confidence=0.95,
                summary="비감사 보수 비율 10.9%(<=50%)로 기존 정책 충족 -> 찬성(Tier 3).",
                claims=[
                    Claim(
                        statement="Deloitte & Touche LLP 비감사 보수 비율 10.9%로 기준(50%) 이내.",
                        evidence_ids=ev_ids,
                        rule_ids=["L3-AUD-01"],
                    )
                ],
                counter_argument="반대 논거: 장기 감사인 연속 수임에 따른 독립성 점검 필요.",
                cited_precedent_ids=prec_ids,
            )

        return [
            base.model_copy(update={"sample_index": i + 1}) for i in range(num_samples)
        ]

    def audit_draft(
        self,
        agenda: AgendaItem,
        draft: VoteDraft,
        evidences: list[EvidenceItem],
        valid_doc_ids: set[str],
        valid_rule_ids: set[str],
        replan_count: int,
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

        # 2. 데모 시나리오 2: 보수 표에 'Footnote 4'가 언급되었는데 각주 미확보 시 재탐색 지시
        evidence_ids = {e.doc_id for e in evidences}
        mentions_fn4 = any("footnote 4" in e.snippet.lower() for e in evidences)
        if (
            agenda.agenda_type == AgendaType.SAY_ON_PAY
            and mentions_fn4
            and "FN-COMP-4" not in evidence_ids
        ):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.MISSING_EVIDENCE,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.55,
                notes="Summary Compensation Table에 'Footnote 4' 참조가 있으나 각주 원문이 탐색되지 않아 재탐색 필요.",
                missing_queries=["Footnote 4 one-time special retention award"],
            )

        # 3. 정상 통과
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
                # 모순 케이스 1: 보수안 반대인데 보수위원장 찬성
                if sop_vote == VoteChoice.AGAINST and chair_vote == VoteChoice.FOR:
                    issues.append(
                        SynthesisIssue(
                            issue_id="SYN-COMP-CHAIR-01",
                            related_agenda_ids=[sop.agenda.agenda_id, chair.agenda.agenda_id],
                            description=(
                                f"보수 안건({sop.agenda.agenda_id})은 반대(AGAINST)이나 "
                                f"보수위원장 선임({chair.agenda.agenda_id})은 찬성(FOR)으로 정책 일관성 점검 필요."
                            ),
                            suggested_action="보수위원장 선임 안건 재검증 및 Tier 상향",
                        )
                    )
                    recheck_ids.append(chair.agenda.agenda_id)
                # 주의 케이스 2: 보수안에 관여 플래그가 붙었는데 보수위원장이 Tier 3로 묻힌 경우
                elif sop_flagged and chair.final_tier > 2:
                    issues.append(
                        SynthesisIssue(
                            issue_id="SYN-COMP-CHAIR-02",
                            related_agenda_ids=[sop.agenda.agenda_id, chair.agenda.agenda_id],
                            description=(
                                f"보수 안건({sop.agenda.agenda_id})에 관여 플래그가 부여되어 "
                                f"보수위원장({chair.agenda.agenda_id}) 선임과 연계 검토(최소 Tier 2) 권장."
                            ),
                            suggested_action="보수위원장 안건 최소 Tier 2 상향 및 검토 카드 노출",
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
    LLM_MODE=real 환경변수로 전환하면 그래프/엔진 코드는 한 줄도 수정하지 않고 교체된다.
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
