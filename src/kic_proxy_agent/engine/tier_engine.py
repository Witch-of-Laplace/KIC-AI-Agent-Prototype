"""Block 5 (사전 분류) & Block 10 (Tier 확정) — 결정론적 규칙·위험 판정 엔진.

핵심 규칙:
- 사전 Tier(Block 5)는 탐색 예산을 정하고, 최종 Tier(Block 10)는 조사 결과로 다시 정한다 (#150).
  조사 신호가 없으면 사전 Tier보다 낮아질 수 있고, 사전 단계의 하한(final_tier_floor) 아래로는 가지 않는다.
- 대행사 권고(가상)와 초안 불일치 시 2차 검증 차이를 기록하고 최소 Tier 2 상향한다.
- 확신도 낮음 또는 미해결 실패 시 판단 보류(judgment_deferred=True) 및 Tier 1 상향한다.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from kic_proxy_agent.engine.rule_scope import rule_fits_topic
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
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


# MVP 범위 밖(전용 규칙 없음) 안건: 최종 Tier 하한 2
_OUT_OF_SCOPE_TYPES = frozenset(
    {AgendaType.SHAREHOLDER_PROPOSAL, AgendaType.CHARTER_AMENDMENT, AgendaType.OTHER}
)
_DOWNGRADE_NOTE = "조사 결과 상향 신호 없음 -> 사전 Tier"


def tier_change_note(pre_tier: Tier, final_tier: Tier) -> str | None:
    """최종 Tier가 사전 Tier보다 낮아졌을 때 남길 사유 (아니면 None)."""
    if int(final_tier) <= int(pre_tier):
        return None
    return f"{_DOWNGRADE_NOTE} {int(pre_tier)}에서 Tier {int(final_tier)}로 하향"


def retag_tier_change(reasons: list[str], pre_tier: Tier, final_tier: Tier) -> list[str]:
    """하향 사유를 최종 Tier 기준으로 다시 붙인다 (후처리·종합으로 Tier가 다시 오른 경우 대비)."""
    out = [r for r in reasons if not r.startswith(_DOWNGRADE_NOTE)]
    note = tier_change_note(pre_tier, final_tier)
    return [*out, note] if note else out


def escalate_tier(current: Tier, candidate: Tier) -> Tier:
    """두 Tier 중 더 위험한 쪽 (Tier 값이 작을수록 고위험이므로 min).

    한 단계 안에서 여러 신호를 합칠 때 쓴다. 사전 Tier → 최종 Tier 사이에는 쓰지 않는다:
    최종 Tier는 조사 결과로 다시 정하므로 사전 Tier보다 낮아질 수 있다 (#150).
    """
    return Tier(min(int(current), int(candidate)))


@dataclass(frozen=True)
class RuleThresholds:
    """사전 Tier 수치 임계값. rules.yaml에 키가 없으면 아래 기본값(기존 하드코딩 값)을 쓴다."""

    say_on_pay_tier1_below_pct: float = 70.0  # unconditional_tier1 RISK-002 threshold_pct
    say_on_pay_tier2_max_pct: float = 80.0  # pre_tier_policy.prior_support_tier2_range.max_pct
    ceo_pay_yoy_pct: float = 30.0  # L2-COMP-01 thresholds.ceo_pay_yoy_pct
    min_attendance_pct: float = 75.0  # L3-DIR-01 thresholds.min_attendance_pct
    max_boards_active_ceo: int = 2  # L3-DIR-02 thresholds.max_boards_active_ceo
    max_boards_non_ceo: int = 4  # L3-DIR-02 thresholds.max_boards_non_ceo
    max_non_audit_fee_ratio: float = 0.50  # L3-AUD-01 thresholds.max_non_audit_fee_ratio

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> RuleThresholds:
        d = cls()
        rules = {r.get("rule_id"): r.get("thresholds") or {} for r in config.get("rules", [])}
        risk002 = next(
            (i for i in config.get("unconditional_tier1", []) if i.get("rule_id") == "RISK-002"),
            {},
        )
        support = config.get("pre_tier_policy", {}).get("prior_support_tier2_range", {})
        dir02 = rules.get("L3-DIR-02", {})
        return cls(
            say_on_pay_tier1_below_pct=float(
                risk002.get("threshold_pct", d.say_on_pay_tier1_below_pct)
            ),
            say_on_pay_tier2_max_pct=float(support.get("max_pct", d.say_on_pay_tier2_max_pct)),
            ceo_pay_yoy_pct=float(
                rules.get("L2-COMP-01", {}).get("ceo_pay_yoy_pct", d.ceo_pay_yoy_pct)
            ),
            min_attendance_pct=float(
                rules.get("L3-DIR-01", {}).get("min_attendance_pct", d.min_attendance_pct)
            ),
            max_boards_active_ceo=int(dir02.get("max_boards_active_ceo", d.max_boards_active_ceo)),
            max_boards_non_ceo=int(dir02.get("max_boards_non_ceo", d.max_boards_non_ceo)),
            max_non_audit_fee_ratio=float(
                rules.get("L3-AUD-01", {}).get("max_non_audit_fee_ratio", d.max_non_audit_fee_ratio)
            ),
        )


@dataclass
class FinalizeTierOutput:
    """Block 10 Tier 확정 코드 엔진 출력."""

    final_tier: Tier
    escalation_reasons: list[str] = field(default_factory=list)
    judgment_deferred: bool = False
    differs_from_agency: bool = False
    agency_rec_diff: str | None = None
    tier3_audit_sampled: bool = False


class RuleEngine:
    """YAML 규칙집(L1 -> L2 -> L3) 기반 결정론적 규칙·Tier 판정 엔진."""

    def __init__(self, rules_path: Path | None = None) -> None:
        self.rules_path = rules_path or DEFAULT_RULES_PATH
        with self.rules_path.open("r", encoding="utf-8") as f:
            self.config: dict[str, Any] = yaml.safe_load(f)

        self.rules_version: str = str(self.config.get("version", "0.2.0-mvp"))
        self.thresholds = RuleThresholds.from_config(self.config)
        self._red_flags = {
            rf["flag_id"]: rf for rf in self.config.get("compensation_red_flags", [])
        }
        self._rules_by_id = {r["rule_id"]: r for r in self.config.get("rules", [])}
        self._source_by_rule_id: dict[str, str] = {}
        for r in self.config.get("rules", []):
            self._source_by_rule_id[r["rule_id"]] = r.get("source_id", "")
        for rf in self.config.get("compensation_red_flags", []):
            self._source_by_rule_id[rf["flag_id"]] = rf.get("source_id", "")
        for item in self.config.get("unconditional_tier1", []):
            self._source_by_rule_id[item["rule_id"]] = item.get("source_id", "")
        pre_policy = self.config.get("pre_tier_policy", {})
        support_range = pre_policy.get("prior_support_tier2_range", {})
        if "rule_id" in support_range:
            self._source_by_rule_id[support_range["rule_id"]] = support_range.get("source_id", "")
        if "exposure_rule_id" in pre_policy:
            self._source_by_rule_id[pre_policy["exposure_rule_id"]] = pre_policy.get(
                "exposure_source_id", ""
            )

    def get_valid_rule_ids(self) -> set[str]:
        """규칙집에 정의된 모든 유효 조항/플래그 ID 집합 (환각 검사용)."""
        return set(self._source_by_rule_id.keys())

    def get_source_ids(self, rule_ids: list[str]) -> list[str]:
        """규칙 ID 목록에 대응하는 출처 ID 목록 반환."""
        return sorted(
            {self._source_by_rule_id[rid] for rid in rule_ids if self._source_by_rule_id.get(rid)}
        )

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

    def investigation_tier(self, pre_tier: PreTierResult) -> Tier:
        """조사·초안 예산을 정할 Tier. 레드 플래그가 켜진 안건은 Tier 3여도 Tier 2만큼 조사한다 (#150)."""
        if pre_tier.triggered_red_flags:
            return escalate_tier(pre_tier.pre_tier, Tier.TIER_2)
        return pre_tier.pre_tier

    def should_sample_tier3(
        self,
        meeting_id: str,
        agenda_id: str,
        *,
        sample_rate: float | None = None,
    ) -> bool:
        """Tier 3 무작위 표본 검사(5~10%, 결정론적 해시 시드 기반, 기획서 p.8~9)."""
        rate = (
            sample_rate
            if sample_rate is not None
            else float(self.config.get("pre_tier_policy", {}).get("tier3_random_sample_rate", 0.10))
        )
        if rate <= 0.0:
            return False
        if rate >= 1.0:
            return True
        digest = hashlib.sha256(f"{meeting_id}:{agenda_id}".encode()).hexdigest()
        bucket = int(digest[:8], 16) / 0xFFFFFFFF
        return bucket < rate

    @staticmethod
    def non_audit_fee_ratio(agenda: AgendaItem) -> float | None:
        """추출된 비감사 보수 비율을 숫자로 돌려준다. 없거나 숫자가 아니면('45%'·'') None."""
        ratio = agenda.extracted_facts.get("non_audit_fee_ratio")
        if ratio is None or isinstance(ratio, bool):
            return None
        try:
            return float(ratio)
        except (TypeError, ValueError):
            return None

    def non_audit_fee_exceeded(self, agenda: AgendaItem) -> bool:
        """감사인 안건의 비감사 보수 비율이 L3-AUD-01 임계값을 넘는가. 값이 없거나 숫자가 아니면 False."""
        if agenda.agenda_type != AgendaType.AUDITOR_RATIFICATION:
            return False
        ratio = self.non_audit_fee_ratio(agenda)
        return ratio is not None and ratio > self.thresholds.max_non_audit_fee_ratio

    def evaluate_pre_tier(
        self,
        meeting: MeetingBundle,
        agenda: AgendaItem,
        quality_gate: QualityGateResult,
        *,
        escalated_agenda_types: set[AgendaType] | None = None,
    ) -> PreTierResult:
        """Block 5: 조사 전 사전 Tier 판정 (OR 구조, 근거 조항 ID 및 출처 ID 기록)."""
        th = self.thresholds
        tier = Tier.TIER_3
        floor = Tier.TIER_3  # 조사로 풀 수 없는 하한 (최종 Tier가 이 아래로 가지 않음)
        rule_ids: list[str] = []
        red_flags: list[str] = []
        reasons: list[str] = []

        # 0. 과거 Tier 3 무작위 표본에서 조용한 오류가 발견된 안건 유형은 최소 Tier 2 격상 (기획서 p.8)
        if escalated_agenda_types and agenda.agenda_type in escalated_agenda_types:
            tier = escalate_tier(tier, Tier.TIER_2)
            floor = escalate_tier(floor, Tier.TIER_2)
            reasons.append(
                f"과거 Tier 3 표본 검사 오류 이력 유형({agenda.agenda_type.value}) -> 최소 Tier 2 상향"
            )

        # 1. 무조건 Tier 1 조건 (품질 게이트 실패 / 위임장 경쟁 / 전년 보수 지지율 70% 미만)
        if agenda.agenda_id in quality_gate.forced_tier1_agenda_ids:
            tier = escalate_tier(tier, Tier.TIER_1)
            floor = Tier.TIER_1
            rule_ids.append("GATE-001")
            reasons.append("품질 게이트 실패로 무조건 Tier 1 배정")

        if meeting.is_proxy_contest:
            tier = escalate_tier(tier, Tier.TIER_1)
            floor = Tier.TIER_1
            rule_ids.extend(["RISK-001", "L1-CONTEST-01"])
            reasons.append("위임장 경쟁(Proxy Contest) 주총으로 무조건 Tier 1 배정")

        if (
            agenda.agenda_type == AgendaType.SAY_ON_PAY
            and agenda.prior_year_support_pct is not None
        ):
            low, high = th.say_on_pay_tier1_below_pct, th.say_on_pay_tier2_max_pct
            if agenda.prior_year_support_pct < low:
                tier = escalate_tier(tier, Tier.TIER_1)
                rule_ids.append("RISK-002")
                reasons.append(
                    f"전년 보수 지지율 {agenda.prior_year_support_pct:.1f}% (< {low:g}%) -> 무조건 Tier 1"
                )
            elif agenda.prior_year_support_pct <= high:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.append("RISK-003")
                reasons.append(
                    f"전년 보수 지지율 {agenda.prior_year_support_pct:.1f}% ({low:g}~{high:g}%) -> 최소 Tier 2"
                )

        # 2. 범위 밖 안건(주주제안·정관 변경·기타)은 분류만 하되 최소 Tier 2 (기획서 p.8)
        if agenda.agenda_type in _OUT_OF_SCOPE_TYPES:  # 전용 규칙이 없어 조사만으로 낮추지 않는다
            floor = escalate_tier(floor, Tier.TIER_2)
        if agenda.agenda_type == AgendaType.SHAREHOLDER_PROPOSAL:
            tier = escalate_tier(tier, Tier.TIER_2)
            if rule_fits_topic("L1-GOV-01", agenda.title):  # 시차임기제 안건에만 (#35)
                rule_ids.append("L1-GOV-01")
            reasons.append("주주제안 안건 — MVP 분류 대상(최소 Tier 2)")
        elif agenda.agenda_type == AgendaType.CHARTER_AMENDMENT:
            tier = escalate_tier(tier, Tier.TIER_2)
            if rule_fits_topic("L1-GOV-02", agenda.title):
                rule_ids.append("L1-GOV-02")
            reasons.append("정관 변경 안건 — MVP 분류 대상(최소 Tier 2)")
        elif agenda.agenda_type == AgendaType.OTHER:
            # 주식보상안·CEO 성과보상안·분류 실패 안건이 조사 없이 Tier 3로 지나가지 않게 (#150)
            tier = escalate_tier(tier, Tier.TIER_2)
            reasons.append("기타·미분류 안건 — 전용 규칙 없음(최소 Tier 2)")

        # 3. 보수 안건 레드 플래그 6종 및 L2 임계값 체크
        if agenda.agenda_type == AgendaType.SAY_ON_PAY:
            for rf_id in agenda.detected_red_flags:
                rf = self._red_flags.get(rf_id)
                if rf:
                    red_flags.append(rf_id)
                    tier = escalate_tier(tier, Tier(rf["min_tier"]))
                    rule_ids.append(rf_id)
                    hint = " — Tier 상향 없이 조사 힌트" if int(rf["min_tier"]) == 3 else ""
                    reasons.append(f"보수 레드 플래그 탐지: {rf['name']} ({rf_id}){hint}")

            yoy = agenda.extracted_facts.get("ceo_pay_yoy_pct")
            tsr = agenda.extracted_facts.get("company_tsr_pct")
            peer_tsr = agenda.extracted_facts.get("peer_median_tsr_pct")
            if (
                yoy is not None
                and tsr is not None
                and peer_tsr is not None
                and yoy >= th.ceo_pay_yoy_pct
                and tsr < peer_tsr
            ):
                # min_tier는 규칙집에서 (2024~25 반대·찬성 발동률이 해마다 뒤집혀 조사 힌트로, #150)
                l2_tier = Tier(int(self._rules_by_id.get("L2-COMP-01", {}).get("min_tier", 1)))
                tier = escalate_tier(tier, l2_tier)
                rule_ids.append("L2-COMP-01")
                red_flags.append("L2-COMP-01")  # 힌트여도 조사 예산은 Tier 2 수준으로
                hint = " — Tier 상향 없이 조사 힌트" if l2_tier == Tier.TIER_3 else ""
                reasons.append(
                    f"CEO 보수 YoY +{yoy:.1f}% 급증 & TSR({tsr:.1f}%) < 피어 중앙값({peer_tsr:.1f}%)"
                    f" -> Tier {int(l2_tier)}{hint}"
                )

        # 4. 이사 선임 규칙 판정 (L1 5대 사유 + L3 겸직·출석률)
        if agenda.agenda_type == AgendaType.DIRECTOR_ELECTION:
            facts = agenda.extracted_facts
            attendance = facts.get("attendance_pct")
            boards = facts.get("outside_boards")
            is_ceo = bool(facts.get("is_active_ceo", False))

            min_att = th.min_attendance_pct
            # 수치 없이 "fewer than 75%"만 있는 원문은 attendance_below_75 플래그로 들어온다 (#14)
            below_flag = attendance is None and facts.get("attendance_below_75") is True
            if (attendance is not None and attendance < min_att) or below_flag:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.extend(["L1-DIR-03", "L3-DIR-01"])
                shown = (
                    f"{min_att:g}% 미만(수치 미기재)"
                    if below_flag
                    else f"{attendance:.1f}% (< {min_att:g}%)"
                )
                reasons.append(f"이사회 참석률 {shown} -> 최소 Tier 2 (예외 각주 확인 필요)")

            max_boards = th.max_boards_active_ceo if is_ceo else th.max_boards_non_ceo
            if boards is not None and boards > max_boards:
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.extend(["L1-DIR-02", "L3-DIR-02"])
                reasons.append(f"상장사 겸직 {boards}곳 (기준 {max_boards}곳 초과) -> 최소 Tier 2")

            if facts.get("shareholder_rights_issue"):
                tier = escalate_tier(tier, Tier.TIER_1)
                rule_ids.append("L1-DIR-04")
                reasons.append("주주권리 보호 미흡 사유 탐지(L1-DIR-04) -> Tier 1")

            if facts.get("inefficient_capital_allocation"):
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.append("L1-DIR-05")
                reasons.append("비효율 자본 배분 사유 탐지(L1-DIR-05) -> 최소 Tier 2")

        # 5. 외부감사인 선임 (비감사 보수 비율 <= 임계값이면 Tier 3 유지, 값이 없으면 판단 안 함)
        if agenda.agenda_type == AgendaType.AUDITOR_RATIFICATION:
            ratio = self.non_audit_fee_ratio(agenda)
            if self.non_audit_fee_exceeded(agenda):
                limit = th.max_non_audit_fee_ratio
                tier = escalate_tier(tier, Tier.TIER_2)
                rule_ids.append("L3-AUD-01")
                reasons.append(
                    f"비감사 보수 비율 {ratio * 100:.1f}% (> {limit * 100:g}%) -> Tier 2"
                )
            elif ratio is None:  # 미추출이거나 숫자로 읽을 수 없는 값('45%'·'')
                rule_ids.append("L3-AUD-01")
                reasons.append(
                    "비감사 보수 비율 미추출 -> 임계값 판단 불가, Tier 3 유지 (원문 확인)"
                )
            else:
                rule_ids.append("L3-AUD-01")
                reasons.append("외부감사인 선임 기본 정책 충족 -> Tier 3 (탐색 생략)")

        # 6. 유형 x 보유 비중 + 13F 45일 시차 경계 종목 실제 Tier 상향 (기획서 p.6~7)
        pre_policy = self.config.get("pre_tier_policy", {})
        high_bps = float(pre_policy.get("high_exposure_weight_bps", 15.0))
        borderline_bps = float(pre_policy.get("borderline_exposure_weight_bps", 12.0))
        exposure_rule_id = str(pre_policy.get("exposure_rule_id", "RISK-004"))
        matrix = pre_policy.get("exposure_type_matrix", {}).get(agenda.agenda_type.value, {})

        is_exposure_sensitive = agenda.agenda_type == AgendaType.SAY_ON_PAY or (
            agenda.agenda_type == AgendaType.DIRECTOR_ELECTION
            and bool(agenda.extracted_facts.get("is_comp_committee_chair"))
        )
        if is_exposure_sensitive and matrix:
            if meeting.kic_holding_weight_bps >= high_bps:
                target_tier = Tier(int(matrix.get("high_min_tier", 3)))
                new_tier = escalate_tier(tier, target_tier)
                if new_tier != tier:
                    rule_ids.append(exposure_rule_id)
                    reasons.append(
                        f"유형x고비중 보유({meeting.kic_holding_weight_bps:.1f}bps >= {high_bps}bps) -> 최소 Tier {int(new_tier)} 상향"
                    )
                tier = new_tier
            elif meeting.kic_holding_weight_bps >= borderline_bps:
                target_tier = Tier(int(matrix.get("borderline_min_tier", 3)))
                new_tier = escalate_tier(tier, target_tier)
                if new_tier != tier:
                    rule_ids.append(exposure_rule_id)
                    reasons.append(
                        f"13F 45일 시차 경계 비중({meeting.kic_holding_weight_bps:.1f}bps >= {borderline_bps}bps) -> 최소 Tier {int(new_tier)} 상향"
                    )
                tier = new_tier

        dedup_rules = sorted(set(rule_ids))
        return PreTierResult(
            agenda_id=agenda.agenda_id,
            pre_tier=tier,
            rules_version=self.rules_version,
            triggered_rule_ids=dedup_rules,
            triggered_rule_source_ids=self.get_source_ids(dedup_rules),
            triggered_red_flags=sorted(set(red_flags)),
            reasons=reasons or ["특이 위험 신호 없음 -> Tier 3"],
            final_tier_floor=floor,
        )

    def finalize_tier(
        self,
        *,
        meeting_id: str,
        agenda: AgendaItem,
        pre_tier: PreTierResult,
        draft_samples: list[VoteDraft],
        audit: AuditResult,
        replan_count: int,
        max_replan: int,
        prior_precedents: list[Precedent],
    ) -> FinalizeTierOutput:
        """Block 10: 조사 후 Tier 확정 (코드).

        사전 Tier를 물려받지 않고 조사 결과(초안·감사·선례)로 다시 정한다 (단조 상향 제거, #150).
        조사로 위험 신호가 나오지 않으면 사전 Tier보다 낮아질 수 있다. 단, 품질 게이트 실패(GATE-001)와
        위임장 경쟁(RISK-001)은 조사로 풀 수 없는 조건이라 Tier 1을 유지한다.
        """
        final_tier = pre_tier.final_tier_floor
        reasons: list[str] = []
        judgment_deferred = False
        if final_tier != Tier.TIER_3:
            reasons.append(f"조사로 해소할 수 없는 사전 조건 -> 최소 Tier {int(final_tier)} 유지")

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

        selected = draft_samples[0] if draft_samples else None

        # 3. 대행사 권고(가상) 2차 검증 및 차이 분석 (기획서 p.2, p.4, p.7)
        differs_from_agency = False
        agency_rec_diff: str | None = None
        if selected and agenda.mock_agency_rec is not None:
            if selected.recommended_vote != agenda.mock_agency_rec:
                differs_from_agency = True
                agency_rec_diff = (
                    f"대행사(가상) 권고={agenda.mock_agency_rec.value.upper()} vs "
                    f"KIC Agent 초안={selected.recommended_vote.value.upper()} "
                    f"(관여플래그={selected.engagement_flag})"
                )
                new_tier = escalate_tier(final_tier, Tier.TIER_2)
                reasons.append(
                    f"대행사 권고와 초안 상이({agency_rec_diff}) -> 2차 검증 최소 Tier 2"
                )
                final_tier = new_tier
            else:
                agency_rec_diff = (
                    f"대행사(가상) 권고와 일치({agenda.mock_agency_rec.value.upper()})"
                )

        # 4. 선례 상충 (작년 KIC 반대였는데 올해 찬성 초안 등) -> Tier 1 상향
        if (
            selected
            and prior_precedents
            and any(p.vote != selected.recommended_vote for p in prior_precedents)
        ):
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            reasons.append("작년 KIC 투표 선례와 초안 방향 상충 -> Tier 1 상향 (담당자 원문 확인)")

        # 5. Auditor 실패 / 규칙 충돌 / 확신도 낮음 / 되돌림 초과 -> 판단 보류 & Tier 1
        # 실패 유형이 비어 있어도(NONE + ESCALATE_TIER1) 미통과면 보류: 사전 Tier가 더는 하한이 아니므로
        if not audit.passed:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            judgment_deferred = True
            reasons.append(
                f"Auditor 미해결 실패({audit.failure_type.value}) -> 판단 보류 및 Tier 1 상향"
            )

        if audit.confidence < 0.70:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            judgment_deferred = True
            reasons.append(
                f"Auditor 확신도 낮음({audit.confidence:.2f} < 0.70) -> 판단 보류 및 Tier 1 상향"
            )

        if replan_count >= max_replan and not audit.passed:
            final_tier = escalate_tier(final_tier, Tier.TIER_1)
            judgment_deferred = True
            reasons.append(f"재탐색 상한({max_replan}회) 초과 -> 판단 보류 및 Tier 1 상향")

        # 6. Tier 3 무작위 표본 검사 마킹 (조용한 오류 대응, 기획서 p.8~9)
        tier3_sampled = False
        if final_tier == Tier.TIER_3:
            tier3_sampled = self.should_sample_tier3(meeting_id, agenda.agenda_id)
            if tier3_sampled:
                reasons.append("Tier 3 무작위 표본 검사(10%) 대상으로 선정")

        return FinalizeTierOutput(
            final_tier=final_tier,
            escalation_reasons=reasons,
            judgment_deferred=judgment_deferred,
            differs_from_agency=differs_from_agency,
            agency_rec_diff=agency_rec_diff,
            tier3_audit_sampled=tier3_sampled,
        )
