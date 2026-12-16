"""도메인 스키마 및 불변 계약(Contract) 정의.

기획서 핵심 원칙을 타입/필드 레벨에서 명시:
1. 최종 Tier는 조사 결과로 코드가 정하고(사전 Tier보다 낮아질 수 있음), 최종 결정은 사람만 수행.
2. 모든 주장은 원문 근거 ID(evidence_ids)와 규칙 조항 ID(rule_ids)를 참조.
3. 대행사 권고(가상) 2차 검증 및 차이 분석, 확신도 낮음 시 판단 보류 -> Tier 1.
4. 투표 제출은 금지 — 산출물은 결재 요약 및 투표 지시 파일까지만 생성.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import IntEnum, StrEnum
from typing import Any

from pydantic import BaseModel, Field, model_validator


class Tier(IntEnum):
    """사람 검토 깊이 (숫자가 작을수록 고위험)."""

    TIER_1 = 1  # 심층 검토 (원문 직접 확인 필수)
    TIER_2 = 2  # 요약 카드 (30초 검토)
    TIER_3 = 3  # 기존 정책 (탐색 생략, 무작위 표본 검사 대상)


class VoteChoice(StrEnum):
    """의결권 행사 선택지 (기획서 p.4)."""

    FOR = "for"
    AGAINST = "against"
    ABSTAIN = "abstain"


class AgendaType(StrEnum):
    """안건 분류."""

    SAY_ON_PAY = "say_on_pay"
    DIRECTOR_ELECTION = "director_election"
    AUDITOR_RATIFICATION = "auditor_ratification"
    SHAREHOLDER_PROPOSAL = "shareholder_proposal"
    CHARTER_AMENDMENT = "charter_amendment"
    OTHER = "other"


class DocumentChunk(BaseModel):
    """위임장 설명서 원문 조각 (표·각주·섹션)."""

    doc_id: str
    section: str
    page: int
    kind: str  # "table" | "footnote" | "section"
    text: str


class PeoReconciliation(BaseModel):
    """PEO 한 명의 SCT Total ↔ XBRL ecd:PeoTotalCompAmt 대조 (같은 해 PEO가 여럿인 회사, #85)."""

    name: str | None = None  # SCT 이름 칸
    member: str | None = None  # ecd:IndividualAxis 멤버 (차원 없는 사실이면 None)
    year: int | None = None
    sct_usd: float | None = None
    xbrl_usd: float | None = None
    cap_xbrl_usd: float | None = None
    status: str = "missing"  # "matched" | "mismatch" | "missing"
    missing_reason: str | None = None
    # 대조 허용치: 기본 $1,000, XBRL이 반올림 정밀도(decimals=-5 등)를 밝히면 그 반 단위까지 (#150)
    tolerance_usd: float | None = None


class XBRLReconciliation(BaseModel):
    """Inline XBRL 숫자 대조 결과 (Block 2~4)."""

    ceo_total_comp_sct_usd: float | None = None
    ceo_total_comp_xbrl_usd: float | None = None
    ceo_cap_xbrl_usd: float | None = None
    company_tsr_pct: float | None = None
    peer_median_tsr_pct: float | None = None
    status: str = "matched"  # "matched" | "mismatch" | "missing"
    missing_reason: str | None = None  # status=missing일 때 원인 (SCT 쪽 / XBRL 쪽)
    # PEO별 대조 (#85). PEO가 여럿이면 위 ceo_* 값은 None이고 PEO마다 여기에 둔다.
    peo_reconciliations: list[PeoReconciliation] = Field(default_factory=list)


class AgendaItem(BaseModel):
    """주총 내 개별 안건 (Block 2~3 추출 결과)."""

    agenda_id: str
    proposal_number: str
    title: str
    agenda_type: AgendaType
    management_rec: VoteChoice | None = None  # 이사회 권고 없음이면 None — FOR로 보지 않는다 (#53)
    mock_agency_rec: VoteChoice | None = None
    extracted_facts: dict[str, Any] = Field(default_factory=dict)
    prior_year_support_pct: float | None = None
    detected_red_flags: list[str] = Field(default_factory=list)
    source_doc_ids: list[str] = Field(default_factory=list)


class PrecedentStatus(StrEnum):
    """선례 생애주기 (기획서 p.5~6: 후보 -> 확정 -> 제외)."""

    CANDIDATE = "candidate"
    CONFIRMED = "confirmed"
    EXCLUDED = "excluded"


class Precedent(BaseModel):
    """선례 메모리 레코드 (작년 KIC N-PX 투표 + 승인된 판단 이력)."""

    precedent_id: str
    company_cik: str
    company_name: str
    year: int
    agenda_type: AgendaType
    vote: VoteChoice
    status: PrecedentStatus = PrecedentStatus.CANDIDATE
    rationale: str
    rule_ids: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class AdditionalFilingEvent(BaseModel):
    """Block 1 추가 공시(DEFA14A · 8-K) 감지 재계획 신호 (기획서 p.5~6)."""

    filing_type: str  # "DEFA14A" | "8-K"
    filing_date: str
    affected_agenda_ids: list[str] = Field(default_factory=list)
    new_documents: list[DocumentChunk] = Field(default_factory=list)
    summary: str = ""


class MeetingBundle(BaseModel):
    """주총 1건의 수집·파싱 완료 데이터 (Block 1~3 출력)."""

    meeting_id: str
    cik: str
    company_name: str
    ticker: str
    meeting_date: str
    filing_type: str = "DEF 14A"
    filing_url: str
    filing_hash: str
    collected_at: str
    kic_holding_weight_bps: float = 0.0
    is_proxy_contest: bool = False
    xbrl_reconciliation: XBRLReconciliation = Field(default_factory=XBRLReconciliation)
    documents: list[DocumentChunk] = Field(default_factory=list)
    agendas: list[AgendaItem] = Field(default_factory=list)
    prior_kic_votes: list[Precedent] = Field(default_factory=list)
    # 데모·검증용: 당해 연도 실제 KIC N-PX 투표(사후 비교용, 판단 입력에는 사용 금지)
    ground_truth_npx_votes: dict[str, VoteChoice] = Field(default_factory=dict)


class QualityGateResult(BaseModel):
    """Block 4: 품질 게이트 검사 결과 (실패 시 무조건 Tier 1)."""

    passed: bool
    reasons: list[str] = Field(default_factory=list)
    forced_tier1_agenda_ids: list[str] = Field(default_factory=list)


class PreTierResult(BaseModel):
    """Block 5: 조사 전 사전 분류 및 레드 플래그 결과."""

    agenda_id: str
    pre_tier: Tier
    rules_version: str = "0.2.0-mvp"
    triggered_rule_ids: list[str] = Field(default_factory=list)
    triggered_rule_source_ids: list[str] = Field(default_factory=list)
    triggered_red_flags: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    # 조사로 풀 수 없는 하한: 최종 Tier가 이보다 낮아지지 않는다 (게이트 실패·위임장 경쟁 1, 범위 밖·표본 오류 유형 2)
    final_tier_floor: Tier = Tier.TIER_3


class SearchBudget(BaseModel):
    """Block 6 Planner: Tier별 탐색·초안 예산."""

    max_search_turns: int
    draft_samples: int
    skip_investigation: bool


class InvestigationPlan(BaseModel):
    """Block 6 Planner: 안건별 가설·필수 근거·탐색 계획."""

    agenda_id: str
    hypothesis: str
    required_evidence: list[str] = Field(default_factory=list)
    planned_queries: list[str] = Field(default_factory=list)
    mapped_rule_ids: list[str] = Field(default_factory=list)
    budget: SearchBudget
    applied_lesson_ids: list[str] = Field(default_factory=list)
    replan_reason: str | None = None
    # 공개 자료만으로 판단 불가 시 담당자에게 보낼 질문 (기획서 p.5~6)
    question_for_human: str | None = None


class EvidenceItem(BaseModel):
    """Block 7 Investigator: 원문에서 확보한 근거."""

    doc_id: str
    section: str
    page: int
    kind: str
    snippet: str


class Claim(BaseModel):
    """인용이 강제되는 단일 판단 주장 (기획서 p.4, p.6)."""

    statement: str
    evidence_ids: list[str] = Field(default_factory=list)
    rule_ids: list[str] = Field(default_factory=list)


class VoteDraft(BaseModel):
    """Block 8 Drafter: KIC 기준 찬반 초안 + 반대 논거."""

    agenda_id: str
    sample_index: int = 1
    recommended_vote: VoteChoice
    engagement_flag: bool = False  # 찬성하되 다음 기업 관여 대상으로 표시
    confidence: float = Field(ge=0.0, le=1.0)
    summary: str
    # 안건이 무엇을 묻는지 한국어 100자 안팎 (의견 없이, #260). 예전 결과·Mock은 None → 화면이 규칙 문장으로 만든다
    abstract_ko: str | None = None
    claims: list[Claim] = Field(default_factory=list)
    counter_argument: str  # 반대 논거(또는 찬성 논거) 필수 병기
    cited_precedent_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_engagement_flag(self) -> VoteDraft:
        # 기획서 p.4: 관여 플래그 = 찬성하되 다음 기업 관여 대상으로 표시
        if self.engagement_flag and self.recommended_vote != VoteChoice.FOR:
            self.engagement_flag = False
        return self


class AuditFailureType(StrEnum):
    """Block 9 Auditor: 검증 실패 유형 (기획서 p.6)."""

    NONE = "none"
    MISSING_EVIDENCE = "missing_evidence"
    INVALID_CITATION = "invalid_citation"
    NUMERIC_ERROR = "numeric_error"
    CONTRADICTION = "contradiction"
    RULE_CONFLICT = "rule_conflict"
    LOW_CONFIDENCE = "low_confidence"


class RepairAction(StrEnum):
    """Block 9 Auditor: 실패 유형별 자기 수리 행동."""

    ACCEPT = "accept"
    REPLAN_SEARCH = "replan_search"  # -> Block 6 -> Block 7 (최대 2회)
    RECALCULATE = "recalculate"  # 코드 수치 재계산 -> Block 8 재작성
    REDRAFT = "redraft"  # -> Block 8 재작성
    ESCALATE_TIER1 = "escalate_tier1"  # 즉시 Tier 1 상향


class AuditResult(BaseModel):
    """Block 9 Auditor: 교차 검증·자기 수리 판정 결과."""

    passed: bool
    failure_type: AuditFailureType = AuditFailureType.NONE
    repair_action: RepairAction = RepairAction.ACCEPT
    confidence: float = Field(default=0.8, ge=0.0, le=1.0)
    notes: str = ""
    missing_queries: list[str] = Field(default_factory=list)
    invalid_ids: list[str] = Field(default_factory=list)


class AgendaAnalysisResult(BaseModel):
    """안건 1건의 Block 5~10 최종 분석 결과."""

    agenda: AgendaItem
    pre_tier: PreTierResult
    plan: InvestigationPlan
    evidences: list[EvidenceItem] = Field(default_factory=list)
    draft_samples: list[VoteDraft] = Field(default_factory=list)
    selected_draft: VoteDraft
    audit: AuditResult
    final_tier: Tier
    tier_escalation_reasons: list[str] = Field(default_factory=list)
    replan_count: int = 0
    recalculated_metrics: dict[str, float] = Field(default_factory=dict)
    # 확신도 낮음 / 미해결 실패 시 판단 보류 -> Tier 1 (기획서 p.5)
    judgment_deferred: bool = False
    # 대행사 권고(가상) 2차 검증 및 차이 분석 (기획서 p.2, p.4, p.7)
    differs_from_agency: bool = False
    agency_rec_diff: str | None = None
    # Tier 3 무작위 표본 검사(5~10%) 마킹 (기획서 p.4, p.8, p.9)
    tier3_audit_sampled: bool = False
    # Block 6·7 담당자 질문 및 수신된 답변 (기획서 p.5~6)
    needs_human_question: str | None = None
    human_question_answer: str | None = None
    # 이전 초안 패스 단조 상향 신호 (종합 재검증·재조사 재진입 시 전달, #226)
    min_sample_agreement: float = 1.0
    had_sample_disagreement: bool = False
    had_against_sample: bool = False


class SynthesisIssue(BaseModel):
    """Block 11 Synthesis: 주총 내 안건 간 모순 탐지 결과."""

    issue_id: str
    related_agenda_ids: list[str]
    description: str
    suggested_action: str


class SynthesisReport(BaseModel):
    """Block 11 Synthesis: 주총 단위 일관성 점검 보고서."""

    meeting_id: str
    has_contradiction: bool = False
    issues: list[SynthesisIssue] = Field(default_factory=list)
    recheck_agenda_ids: list[str] = Field(default_factory=list)


class HumanAction(StrEnum):
    """Block 12 담당자 행동."""

    APPROVE = "approve"
    OVERRIDE = "override"  # 최종 찬반 변경 및/또는 Tier 하향
    REQUEST_REINVESTIGATION = "request_reinvestigation"  # 해당 안건만 Block 6 재계획


class HumanDecision(BaseModel):
    """Block 12 담당자 승인/수정/재조사 지시 기록."""

    agenda_id: str
    reviewer: str
    action: HumanAction
    final_vote: VoteChoice | None = None
    final_tier: Tier | None = None  # 담당자 수정(OVERRIDE) 등급
    engagement_flag: bool | None = None  # None이면 선택 초안의 관여 플래그 승계 (#53)
    rationale: str = ""  # 이유를 쓴 승인만 선례로 확정
    follow_up_instruction: str | None = None
    # 선례 생애주기 제어 및 교훈 확정 / Tier 3 표본 오류 신고 (기획서 p.5, p.8)
    exclude_from_precedent: bool = False
    confirm_lessons: bool = False
    tier3_sample_error_found: bool = False
    decided_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    # 2인 결재 (#190): Tier 1 승인·수정은 작성자(reviewer)와 다른 사람이 한 번 더 승인
    second_reviewer: str | None = None


class LessonMemory(BaseModel):
    """교훈 메모리 (Auditor 실패 / 담당자 수정을 다음 Planner 계획에 반영)."""

    lesson_id: str
    agenda_type: AgendaType
    trigger: str  # "auditor_failure" | "human_override"
    lesson_text: str
    recommended_query: str | None = None
    confirmed_by_human: bool = False
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class AuditLogEntry(BaseModel):
    """감사 로그 (모든 주요 노드 상태 전이 기록)."""

    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    meeting_id: str
    agenda_id: str | None = None
    block: str
    event: str
    detail: dict[str, Any] = Field(default_factory=dict)
    # 해시 체인 (#190): 저장소가 추가할 때 채운다. 체인 도입 전 항목은 None
    prev_hash: str | None = None
    entry_hash: str | None = None


class VotingInstructionRow(BaseModel):
    """Block 13: 기존 대행사 플랫폼 업로드용 투표 지시 행 (제출 금지, 파일 출력만)."""

    meeting_id: str
    company_name: str
    ticker: str
    meeting_date: str
    proposal_number: str
    agenda_title: str
    mock_agency_rec: VoteChoice | None = None
    differs_from_agency: bool = False
    final_vote: VoteChoice
    engagement_flag: bool
    final_tier: int
    reviewer: str
    rationale: str
    evidence_ids: list[str]
    rule_ids: list[str]
    rules_version: str = "0.2.0-mvp"
    # 이슈 #25: CSV 끝에 덧붙이는 안건 식별 컬럼 (기존 컬럼 순서·이름 유지)
    agenda_id: str | None = None
    agenda_type: AgendaType | None = None
    # 이슈 #187: 결정 시각(HumanDecision.decided_at)과 담당자가 직접 넣는 내부 처리 기한 (없으면 빈 칸)
    decided_at: str | None = None
    internal_deadline: str | None = None
    second_reviewer: str | None = None  # 2인 결재 2차 승인자 (#190, 없으면 빈 칸)


class FinalDeliverable(BaseModel):
    """Block 13 최종 산출물 패키지."""

    meeting_id: str
    company_name: str
    executive_summary_md: str
    voting_instructions: list[VotingInstructionRow] = Field(default_factory=list)
    saved_precedent_ids: list[str] = Field(default_factory=list)
    candidate_precedent_ids: list[str] = Field(default_factory=list)
    excluded_precedent_ids: list[str] = Field(default_factory=list)
    confirmed_lesson_ids: list[str] = Field(default_factory=list)
    generated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


# ---------------------------------------------------------------------------
# 실데이터 수집 모델 (Phase 1 · 이슈 #4)
# SEC EDGAR 13F-HR · N-PX · DEF 14A · DEFA14A · 8-K(Item 5.07)를 표현한다.
# 기존 모델은 바꾸지 않고 새 모델만 추가한다 (기존 Mock 경로·테스트 호환).
# ---------------------------------------------------------------------------

_CIK_DIGITS = 10
_CUSIP_LEN = 9
_SHA256_HEX_LEN = 64


def normalize_cik(value: str) -> str:
    """CIK를 SEC 표준 10자리(앞자리 0 채움) 문자열로 정규화한다."""
    digits = value.strip().removeprefix("CIK").strip()
    if not digits.isdigit() or len(digits) > _CIK_DIGITS:
        raise ValueError(f"CIK는 최대 10자리 숫자여야 합니다: {value!r}")
    return digits.zfill(_CIK_DIGITS)


def _check_cusip(value: str) -> str:
    cusip = value.strip().upper()
    if len(cusip) != _CUSIP_LEN or not cusip.isalnum():
        raise ValueError(f"CUSIP은 영문·숫자 9자리여야 합니다: {value!r}")
    return cusip


def _check_iso_date(value: str) -> str:
    datetime.strptime(value, "%Y-%m-%d")  # 형식이 틀리면 ValueError
    return value


class FormType(StrEnum):
    """수집 대상 SEC 공시 서식."""

    DEF_14A = "DEF 14A"
    DEFA14A = "DEFA14A"
    FORM_8K = "8-K"
    FORM_13F_HR = "13F-HR"
    N_PX = "N-PX"


class FilingMetadata(BaseModel):
    """SEC EDGAR 개별 공시 메타데이터 + 원문 해시 (Block 1)."""

    cik: str
    accession_number: str  # 예: "0001193125-26-012345"
    form_type: FormType
    filing_date: str  # YYYY-MM-DD
    primary_document: str
    source_url: str
    sha256_hash: str | None = None  # 원문 바이트의 sha256 (재요청 방지·출처 고정)

    @model_validator(mode="after")
    def _validate(self) -> FilingMetadata:
        self.cik = normalize_cik(self.cik)
        _check_iso_date(self.filing_date)
        parts = self.accession_number.split("-")
        if [len(p) for p in parts] != [10, 2, 6] or not all(p.isdigit() for p in parts):
            raise ValueError(f"accession number 형식 오류: {self.accession_number!r}")
        if not self.source_url.startswith("https://www.sec.gov/"):
            raise ValueError(f"source_url은 sec.gov 원문이어야 합니다: {self.source_url!r}")
        if self.sha256_hash is not None:
            h = self.sha256_hash.lower()
            if len(h) != _SHA256_HEX_LEN or any(c not in "0123456789abcdef" for c in h):
                raise ValueError("sha256_hash는 16진수 64자여야 합니다")
            self.sha256_hash = h
        return self


class HoldingRecord(BaseModel):
    """KIC 13F-HR 보유 종목 레코드 (Block 5 `유형 × 보유 비중` 입력)."""

    cusip: str
    issuer_name: str
    ticker: str | None = None
    cik: str | None = None  # CUSIP → OpenFIGI → CIK 매핑 결과
    value_usd_thousands: float = Field(ge=0)
    weight_bps: float = Field(ge=0, le=10_000)  # 포트폴리오 내 비중 (1bp = 0.01%)
    report_period: str  # 13F 기준일 YYYY-MM-DD (공시는 45일 시차)
    source_accession_number: str | None = None  # 출처 공시 (원문 위치와 함께)
    source_section: str | None = None  # 원문 안 위치 (예: "infoTable[3]")

    @model_validator(mode="after")
    def _validate(self) -> HoldingRecord:
        self.cusip = _check_cusip(self.cusip)
        if self.cik is not None:
            self.cik = normalize_cik(self.cik)
        _check_iso_date(self.report_period)
        return self


class NpxVoteRecord(BaseModel):
    """KIC N-PX 실제 의결권 행사 기록 (선례 조회·L2 보정·평가 정답)."""

    issuer_name: str
    cusip: str | None = None
    cik: str | None = None
    meeting_date: str  # YYYY-MM-DD
    proposal_desc: str
    agenda_type: AgendaType
    management_rec: VoteChoice | None = None
    kic_vote: VoteChoice
    filing_year: int = Field(ge=2000, le=2100)
    source_accession_number: str | None = None  # 출처 공시 (원문 위치와 함께)
    source_section: str | None = None  # 원문 안 위치 (예: "infoTable[3]")

    @model_validator(mode="after")
    def _validate(self) -> NpxVoteRecord:
        if self.cusip is not None:
            self.cusip = _check_cusip(self.cusip)
        if self.cik is not None:
            self.cik = normalize_cik(self.cik)
        _check_iso_date(self.meeting_date)
        return self

    @property
    def against_management(self) -> bool:
        """경영진 권고와 다르게 투표했는지 (평가 표본: KIC 반대 전수 추출에 사용)."""
        return self.management_rec is not None and self.kic_vote != self.management_rec


class MeetingVoteResult(BaseModel):
    """8-K Item 5.07 주총 결과 — 안건별 찬성률 (전년 Say-on-Pay 지지율 등)."""

    cik: str
    meeting_date: str  # YYYY-MM-DD
    agenda_type: AgendaType
    proposal_desc: str
    votes_for: int = Field(ge=0)
    votes_against: int = Field(ge=0)
    abstentions: int = Field(default=0, ge=0)
    broker_non_votes: int = Field(default=0, ge=0)
    source_accession_number: str | None = None
    source_section: str | None = None  # 원문 안 위치 (예: "Item 5.07 table[1]")

    @model_validator(mode="after")
    def _validate(self) -> MeetingVoteResult:
        self.cik = normalize_cik(self.cik)
        _check_iso_date(self.meeting_date)
        return self

    def support_pct(self, *, include_abstentions: bool = False) -> float | None:
        """찬성률(%). 기본은 찬성 / (찬성 + 반대), 브로커 미투표는 항상 제외.

        기권을 분모에 넣을지는 규칙 출처(L1 70% 기준)의 정의에 맞춰 호출부에서 정한다
        (docs/decisions.md 참고).
        """
        cast = self.votes_for + self.votes_against
        if include_abstentions:
            cast += self.abstentions
        if cast == 0:
            return None
        return round(self.votes_for / cast * 100.0, 2)
