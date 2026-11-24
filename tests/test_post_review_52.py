"""이슈 #52: PR #41~#46 사후 리뷰 지적 회귀 테스트.

안건·수치는 모두 테스트용 합성 값이다 (실제 기업 수치 아님).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kic_proxy_agent.db import close_checkpointer, open_checkpointer
from kic_proxy_agent.engine.baselines import predict_b1
from kic_proxy_agent.engine.tier_engine import DEFAULT_RULES_PATH, RuleEngine
from kic_proxy_agent.ingest.additional_filings import match_affected_agendas
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    QualityGateResult,
    Tier,
    VoteChoice,
)
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

GATE_OK = QualityGateResult(passed=True)


def _agenda(aid: str, pn: str, agenda_type: AgendaType, **kw) -> AgendaItem:
    return AgendaItem(
        agenda_id=aid, proposal_number=pn, title="Synthetic", agenda_type=agenda_type, **kw
    )


# 1) 문자 전용 proposal_number 오탐
def test_letter_only_proposal_numbers_not_matched_by_numeric_mention() -> None:
    agendas = [
        _agenda("X-1", "1", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("X-A", "A", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("X-B", "B", AgendaType.SHAREHOLDER_PROPOSAL),
    ]
    ids, _ = match_affected_agendas("Proxy supplement: Proposal 1 is amended.", agendas)
    assert ids == ["X-1"]


def test_numeric_prefix_with_letter_still_matched() -> None:
    agendas = [
        _agenda("Y-1A", "1A", AgendaType.SHAREHOLDER_PROPOSAL),
        _agenda("Y-2", "2", AgendaType.SHAREHOLDER_PROPOSAL),
    ]
    ids, _ = match_affected_agendas("Proxy supplement: Proposal 1 is amended.", agendas)
    assert ids == ["Y-1A"]


# 2) non_audit_fee_ratio=None
MEETING = SampleSecProvider().fetch_meeting("acorp")


def test_auditor_none_ratio_does_not_raise() -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": None}
    )
    pre = RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK)
    assert pre.pre_tier == Tier.TIER_3
    assert "L3-AUD-01" in pre.triggered_rule_ids


def test_auditor_ratio_above_threshold_escalates() -> None:
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": 0.6}
    )
    assert RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK).pre_tier == Tier.TIER_2


# 3) 임계값은 rules.yaml에서 읽는다
def _engine_with(tmp_path: Path, mutate) -> RuleEngine:
    cfg = yaml.safe_load(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    mutate(cfg)
    path = tmp_path / "rules.yaml"
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True), encoding="utf-8")
    return RuleEngine(rules_path=path)


def _rule(cfg: dict, rule_id: str) -> dict:
    return next(r for r in cfg["rules"] if r["rule_id"] == rule_id)


def test_default_thresholds_match_previous_hardcoded_values() -> None:
    t = RuleEngine().thresholds
    assert (t.say_on_pay_tier1_below_pct, t.say_on_pay_tier2_max_pct) == (70.0, 80.0)
    assert t.ceo_pay_yoy_pct == 30.0 and t.min_attendance_pct == 75.0
    assert (t.max_boards_active_ceo, t.max_boards_non_ceo) == (2, 4)
    assert t.max_non_audit_fee_ratio == 0.50


def test_missing_threshold_keys_fall_back_to_defaults(tmp_path: Path) -> None:
    def strip(cfg: dict) -> None:
        for r in cfg["rules"]:
            r.pop("thresholds", None)
        cfg["pre_tier_policy"].pop("prior_support_tier2_range")
        for item in cfg["unconditional_tier1"]:
            item.pop("threshold_pct", None)

    assert _engine_with(tmp_path, strip).thresholds == RuleEngine().thresholds


def test_attendance_threshold_from_yaml(tmp_path: Path) -> None:
    eng = _engine_with(
        tmp_path, lambda c: _rule(c, "L3-DIR-01")["thresholds"].update(min_attendance_pct=80.0)
    )
    a = _agenda("D", "1", AgendaType.DIRECTOR_ELECTION, extracted_facts={"attendance_pct": 78.0})
    assert "L3-DIR-01" in eng.evaluate_pre_tier(MEETING, a, GATE_OK).triggered_rule_ids
    assert "L3-DIR-01" not in RuleEngine().evaluate_pre_tier(MEETING, a, GATE_OK).triggered_rule_ids


def test_say_on_pay_support_threshold_from_yaml(tmp_path: Path) -> None:
    def mutate(cfg: dict) -> None:
        next(i for i in cfg["unconditional_tier1"] if i["rule_id"] == "RISK-002")[
            "threshold_pct"
        ] = 60.0

    a = _agenda("P", "2", AgendaType.SAY_ON_PAY, prior_year_support_pct=65.0)
    pre = _engine_with(tmp_path, mutate).evaluate_pre_tier(MEETING, a, GATE_OK)
    assert "RISK-003" in pre.triggered_rule_ids and "RISK-002" not in pre.triggered_rule_ids


def test_auditor_threshold_from_yaml(tmp_path: Path) -> None:
    eng = _engine_with(
        tmp_path,
        lambda c: _rule(c, "L3-AUD-01")["thresholds"].update(max_non_audit_fee_ratio=0.30),
    )
    a = _agenda(
        "AUD", "9", AgendaType.AUDITOR_RATIFICATION, extracted_facts={"non_audit_fee_ratio": 0.4}
    )
    assert eng.evaluate_pre_tier(MEETING, a, GATE_OK).pre_tier == Tier.TIER_2


# 4) B1: 비감사 보수 임계 초과 감사인은 AGAINST
def test_b1_auditor_over_threshold_is_against() -> None:
    raw = MEETING.model_dump(mode="json")
    aud = next(a for a in raw["agendas"] if a["agenda_type"] == "auditor_ratification")
    aud["extracted_facts"]["non_audit_fee_ratio"] = 0.6
    from kic_proxy_agent.schemas import MeetingBundle

    preds = {p.agenda_id: p for p in predict_b1([MeetingBundle.model_validate(raw)])}
    p = preds[aud["agenda_id"]]
    assert p.vote == VoteChoice.AGAINST and p.rule_ids == ["L3-AUD-01"]
    assert p.tier == Tier.TIER_2


# 5) 체크포인터 정리 경로
class _Conn:
    closed = False

    def close(self) -> None:
        self.closed = True


class _Saver:
    def __init__(self) -> None:
        self.conn = _Conn()


def test_close_checkpointer_closes_connection_and_tolerates_memory_saver() -> None:
    saver = _Saver()
    close_checkpointer(saver)
    assert saver.conn.closed
    close_checkpointer(object())  # conn 없는 MemorySaver 등은 무시


def test_open_checkpointer_context_without_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with open_checkpointer() as saver:
        assert isinstance(saver, MemorySaver)
