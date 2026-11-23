"""Block 5 (사전 분류) & Block 10 (Tier 확정) — 결정론적 규칙·위험 판정 엔진.

핵심 불변식(Invariant):
- Agent/코드는 Tier를 '상향(더 위험, 숫자가 작아짐)'만 할 수 있다.
- Tier 하향(예: Tier 1 -> Tier 2)은 오직 Block 12 담당자 승인에서만 허용된다.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    AuditFailureType,
    AuditResult,
    MeetingBundle,
    Precedent,
    PreTierResult,
    QualityGateResult,
    SearchBudget,
    Tier,
    VoteChoice,
    VoteDraft,
)

DEFAULT_RULES_PATH = Path(__file__).resolve().parents[3] / "config" / "rules.yaml"


def escalate_tier(current: Tier, candidate: Tier) -> Tier:
    """단조 상향(Monotonic Escalation) 전용 함수.

    Tier 값이 작을수록 고위험(1 < 2 < 3)이므로 min()만 허용하여 코드 레벨에서 하향을 원천 차단한다.
    """
    return Tier(min(int(current), int(candidate)))


class RuleEngine:
    """YAML 규칙집(L1 -> L2 -> L3) 기반 결정론적 규칙·Tier 판정 엔진."""

    def __init__(self, rules_path: Path | None = None) -> None:
        self.rules_path = rules_path or DEFAULT_RULES_PATH
        with self.rules_path.open("r", encoding="utf-8") as f:
            self.config: dict[str, Any] = yaml.safe_load(f)

        self._red_flags = {
            rf["flag_id"]: rf for rf in self.config.get("compensation_red_flags", [])
        }
        self._rules_by_id = {
            r["rule_id"]: r for r in self.config.get("rules", [])
        }

    def get_valid_rule_ids(self) -> set[str]:
        """규칙집에 정의된 모든 유효 조항/플래그 ID 집합 (환각 검사용)."""
        ids = set(self._rules_by_id.keys()) | set(self._red_flags.keys())
        for item in self.config.get("unconditional_tier1", []):
            ids.add(item["rule_id"])
        pre_policy = self.config.get("pre_tier_policy", {}).get("prior_support_tier2_range", {})
        if "rule_id" in pre_policy:
            ids.add(pre_policy["rule_id"])
        return ids

    def map_rules_for_agenda(self, agenda_type: AgendaType) -> list[dict[str, Any]]:
        """검색 없이 안건 유형 -> 조항 직접 매핑 (L1 -> L2 -> L3 순 정렬, 기획서 p.6)."""
        level_order = {"L1": 1, "L2": 2, "L3": 3}
        matched = [
            r for r in self.config.get("rules", []) if r.get("agenda_type") == agenda_type.value
        ]
        matched.sort(key=lambda r: level_order.get(r.get("level", "L3"), 99))
        return matched

    def get_search_budget(self, tier: Tier) -> SearchBudget:
        """사전 Tier별 Planner 탐색·초안 예산 반환 (기획서 p.5)."""
        raw = self.config.get("search_budget_by_tier", {}).get(int(tier))
        if not raw:
            return SearchBudget(max_search_turns=2, draft_samples=3, skip_investigation=False)
        return SearchBudget(**raw)

    def evaluate_pre_tier(
        self,
        meeting: MeetingBundle,
        agenda: AgendaItem,
        quality_gate: QualityGateResult,
    ) -> PreTierResult:
        """Block 5: 조사 전 사전 Tier 판정 (OR 구조, 근거 조항 ID 기록)."""
        tier = Tier.TIER_3
        rule_ids: list[str] = []
        red_flags: list[str] = []
        reasons: list[str] = []

        # 1. 무조건 Tier 1 조건 (품질 게이트 실패 / 위임장 경쟁 / 전년 보수 지지율 70% 미만)
        if agenda.agenda_id in quality_gate.forced_tier1_agenda_ids:
            tier = escalate_tier(tier, Tier.TIER_1)
            rule_ids.append("GATE-001")
            reasons.append("품질 게이트 실패로 무조건 Tier 1 배정")

        if meeting.is_proxy_contest:
            tier = escalate_tier(tier, Tier.TIER_1)
            rule_ids.append("RISK-001")
            reasons.append("위임장 경쟁(Proxy Contest) 주총으로 무조건 Tier 1 배정")

        if (
            agenda.agenda_type == AgendaType.SAY_ON_PAY
            and agenda.prior_year_support_pct is not None
        ):
            if agenda.prior_year_support_pct < 70.0:
                tier = escalate_tier(tier, Tier.TIER_1)
                rule_ids.append("RISK-002")
                reasons.append(
                    f"전년 보수 지지율 {agenda.prior_year_support_pct:.1f}% (< 70%) -> 무조건 Tier 1"
                )
            elif agenda.prior_year_support_pct <= 80.0:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.append("RISK-003")
                reasons.append(
                    f"전년 보수 지지율 {agenda.prior_year_support_pct:.1f}% (70~80%) -> 최소 Tier 2"
                )

        # 2. 범위 밖 안건(주주제안·정관 변경)은 분류만 하되 최소 Tier 2 (기획서 p.8)
        if agenda.agenda_type in (
            AgendaType.SHAREHOLDER_PROPOSAL,
            AgendaType.CHARTER_AMENDMENT,
        ):
            tier = escalate_tier(tier, Tier.TIER_2)
            rule_ids.append("L1-GOV-01")
            reasons.append("주주제안/정관 변경 안건 — MVP 분류 대상(최소 Tier 2)")

        # 3. 보수 안건 레드 플래그 6종 및 L2 임계값 체크
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            for rf_id in agenda.detected_red_flags:
                rf = self._red_flags.get(rf_id)
                if rf:
                    red_flags.append(rf_id)
                    tier = escalate_tier(tier, Tier(rf["min_tier"]))
                    rule_ids.append(rf_id)
                    reasons.append(f"보수 레드 플래그 탐지: {rf['name']} ({rf_id})")

            yoy = agenda.extracted_facts.get("ceo_pay_yoy_pct")
            tsr = agenda.extracted_facts.get("company_tsr_pct")
            peer_tsr = agenda.extracted_facts.get("peer_median_tsr_pct")
            if (
                yoy is not None
                and tsr is not None
                and peer_tsr is not None
                and yoy >= 30.0
                and tsr < peer_tsr
            ):
                tier = escalate_tier(tier, Tier.TIER_1)
                rule_ids.append("L2-COMP-01")
                reasons.append(
                    f"CEO 보수 YoY +{yoy:.1f}% 급증 & TSR({tsr:.1f}%) < 피어 중앙값({peer_tsr:.1f}%) -> Tier 1"
                )

        # 4. 이사 선임 규칙 판정 (겸직·출석률, L1+L3)
        if agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            facts = agenda.extracted_facts
            attendance = facts.get("attendance_pct")
            boards = facts.get("outside_boards")
            is_ceo = bool(facts.get("is_active_ceo", False))

            if attendance is not None and attendance < 75.0:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.extend(["L1-DIR-03", "L3-DIR-01"])
                reasons.append(
                    f"이사회 참석률 {attendance:.1f}% (< 75%) -> 최소 Tier 2 (예외 각주 확인 필요)"
                )

            max_boards = 2 if is_ceo else 4
            if boards is not None and boards > max_boards:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.extend(["L1-DIR-02", "L3-DIR-02"])
                reasons.append(
                    f"상장사 겸직 {boards}곳 (기준 {max_boards}곳 초과) -> 최소 Tier 2"
                )

        # 5. 외부감사인 선임 (비감사 보수 비율 <= 50%면 Tier 3 유지)
        if agenda.agenda_type == AgendaType.AUDITOR_RATIFICATION:
            ratio = agenda.extracted_facts.get("non_audit_fee_ratio", 0.0)
            if ratio > 0.50:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.append("L3-AUD-01")
                reasons.append(f"비감사 보수 비율 {ratio * 100:.1f}% (> 50%) -> Tier 2")
            else:
                rule_ids.append("L3-AUD-01")
                reasons.append("외부감사인 선임 기본 정책 충족 -> Tier 3 (탐색 생략)")

        # 6. 고비중 보유 종목(13F 45일 시차 경계 상향) 참고 기록
        high_bps = self.config.get("pre_tier_policy", {}).get("high_exposure_weight_bps", 15.0)
        if meeting.kic_holding_weight_bps >= high_bps and tier == Tier.TIER_2:
            reasons.append(
                f"고비중 보유({meeting.kic_holding_weight_bps:.1f}bps >= {high_bps}bps) 모니터링 대상"
            )

        return PreTierResult(
            agenda_id=agenda.agenda_id,
            pre_tier=tier,
            triggered_rule_ids=sorted(set(rule_ids)),
            triggered_red_flags=sorted(set(red_flags)),
            reasons=reasons or ["특이 위험 신호 없음 -> Tier 3"],
        )

    def finalize_tier(
        self,
        pre_tier: PreTierResult,
        draft_samples: list[VoteDraft],
        audit: AuditResult,
        replan_count: int,
        max_replan: int,
        prior_precedents: list[Precedent],
    ) -> tuple[Tier, list[str]]:
        """Block 10: 조사 후 Tier 확정 (코드 · 상향만 허용, 기획서 p.5~6)."""
        final_tier = pre_tier.pre_tier
        reasons: list[str] = []

        # 1. 초안 3회 중 1회라도 반대 -> 최소 Tier 2
        if any(d.recommended_vote == VoteChoice.AGAINST for d in draft_samples):
            new_tier = escalate_tier(final_tier, Tier.TIER_2)
            if new_tier != final_tier:
                reasons.append("초안 샘플 중 반대(AGAINST) 의견 존재 -> 최소 Tier 2 상향")
            final_tier = new_tier

        # 2. 초안 간 의견 불일치(찬반 혼재) -> Tier 1
        distinct_votes = {d.recommended_vote for d in draft_samples}
        if len(distinct_votes) > 1:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append("초안 샘플 간 찬반 불일치 -> Tier 1 상향")

        # 3. 선례 상충 (작년 KIC 반대였는데 올해 찬성 초안 등) -> 최소 Tier 1/2 상향
        selected = draft_samples[0] if draft_samples else None
        if selected and prior_precedents:
            if any(p.vote != selected.recommended_vote for p in prior_precedents):
                final_tier = escalate_tier(final_tier, Tier.TIER_1)
                reasons.append(
                    "작년 KIC 투표 선례와 초안 방향 상충 -> Tier 1 상향 (담당자 원문 확인)"
                )

        # 4. Auditor 실패/규칙 충돌/확신도 낮음/되돌림 초과 -> Tier 1
        if audit.failure_type in (
            AuditFailureType.RULE_CONFLICT,
            AuditFailureType.LOW_CONFIDENCE,
            AuditFailureType.MISSING_EVIDENCE,
            AuditFailureType.INVALID_CITATION,
        ) and not audit.passed:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append(f"Auditor 미해결 실패({audit.failure_type.value}) -> Tier 1 상향")

        if audit.confidence < 0.70:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append(f"Auditor 확신도 낮음({audit.confidence:.2f} < 0.70) -> Tier 1 상향")

        if replan_count >= max_replan and not audit.passed:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append(f"재탐색 상한({max_replan}회) 초과 -> Tier 1 상향")

        return final_tier, reasons
