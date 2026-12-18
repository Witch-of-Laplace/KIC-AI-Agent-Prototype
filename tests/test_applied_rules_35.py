"""안건별 '적용한 기준'은 그 안건에 실제로 맞는 규칙만 (#35)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from ui_text import display_title, rule_label

from kic_proxy_agent.engine.rule_scope import applicable_rule_ids
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    MeetingBundle,
    QualityGateResult,
)

TYPES = {r["rule_id"]: r["agenda_type"] for r in RuleEngine().config["rules"]}


def _ag(title: str, kind: AgendaType) -> AgendaItem:
    return AgendaItem(agenda_id="AG-01", proposal_number="1", title=title, agenda_type=kind)


def _pick(ids, agenda, contest=False, triggered=()):
    return applicable_rule_ids(
        ids, agenda=agenda, is_proxy_contest=contest, triggered=triggered, rule_types=TYPES
    )


def test_classified_board_rule_only_for_declassify_topics() -> None:
    esg = _ag("Shareholder Proposal on Sustainability Report", AgendaType.SHAREHOLDER_PROPOSAL)
    espp = _ag("Approve Employee Stock Purchase Plan", AgendaType.OTHER)
    declass = _ag("Proposal to Declassify the Board", AgendaType.SHAREHOLDER_PROPOSAL)
    assert _pick(["L1-GOV-01"], esg) == []
    assert _pick(["L1-GOV-01", "L1-GOV-02"], espp) == []
    assert _pick(["L1-GOV-01"], declass) == ["L1-GOV-01"]
    annual = _ag("Shareholder Proposal to Elect Each Director Annually", AgendaType.OTHER)
    assert _pick(["L1-GOV-01"], annual) == ["L1-GOV-01"]
    majority = _ag("Adopt Simple Majority Vote", AgendaType.SHAREHOLDER_PROPOSAL)
    assert _pick(["L1-GOV-01", "L1-GOV-02"], majority) == ["L1-GOV-02"]


def test_contest_rule_only_in_proxy_contest() -> None:
    director = _ag("Election of Director: Lloyd A. Carney", AgendaType.DIRECTOR_ELECTION)
    assert _pick(["L1-CONTEST-01", "L1-DIR-02"], director) == ["L1-DIR-02"]
    assert _pick(["L1-CONTEST-01"], director, contest=True) == ["L1-CONTEST-01"]


def test_gate_and_risk_need_pre_tier_trigger_and_type_must_match() -> None:
    director = _ag("Election of Director", AgendaType.DIRECTOR_ELECTION)
    assert _pick(["GATE-001", "L1-COMP-01", "RF-COMP-01"], director) == []
    assert _pick(["GATE-001"], director, triggered=["GATE-001"]) == ["GATE-001"]
    pay = _ag("Say on Pay", AgendaType.SAY_ON_PAY)
    assert _pick(["L1-COMP-01", "RF-COMP-01", "L1-DIR-01"], pay) == ["L1-COMP-01", "RF-COMP-01"]
    plan = _ag("Approval of the 2025 CEO Performance Award", AgendaType.OTHER)
    assert _pick(["L1-COMP-01"], plan) == ["L1-COMP-01"]
    report = _ag("Report on AI Data Usage", AgendaType.OTHER)
    assert _pick(["L1-COMP-01"], report) == []


def test_rule_label_is_korean_for_codes_missing_from_rule_titles() -> None:
    assert rule_label("GATE-001", {}) == "자료 품질 확인 실패 (GATE-001)"
    assert rule_label("L1-COMP-01", {"L1-COMP-01": "성과-보수"}) == "성과-보수 (L1-COMP-01)"
    assert rule_label("X-9", {}) == "X-9"


def test_engine_attaches_gov_rules_only_when_topic_matches() -> None:
    engine = RuleEngine()
    gate = QualityGateResult(passed=True)
    meeting = MeetingBundle(
        meeting_id="M",
        cik="1",
        company_name="C",
        ticker="C",
        meeting_date="2026-01-01",
        filing_url="u",
        filing_hash="h",
        collected_at="t",
    )
    esg = _ag("Report on AI Risks", AgendaType.SHAREHOLDER_PROPOSAL)
    pre = engine.evaluate_pre_tier(meeting, esg, gate)
    assert "L1-GOV-01" not in pre.triggered_rule_ids and pre.pre_tier == 2
    declass = _ag("Declassify the Board of Directors", AgendaType.SHAREHOLDER_PROPOSAL)
    assert "L1-GOV-01" in engine.evaluate_pre_tier(meeting, declass, gate).triggered_rule_ids


def test_display_title_after_curly_apostrophe_and_known_names() -> None:
    assert display_title("RATIFY THE COMPANY’S AUDITOR") == "Ratify the Company’s Auditor"
    assert display_title("RATIFY PRICEWATERHOUSECOOPERS LLP") == "Ratify PricewaterhouseCoopers LLP"


def test_topic_patterns_skip_share_reclassification_and_authorized_stock():

    from kic_proxy_agent.engine import rule_scope

    gov = rule_scope._TOPIC["L1-GOV-01"]
    assert gov.search("Declassification of the Board of Directors")
    assert gov.search("Proposal to Declassify the Board")
    assert not gov.search("Reclassification of Shares")
    pay = rule_scope._PAY_TITLE
    assert pay.search("Approve the 2026 Stock Incentive Plan")
    assert pay.search("Amended Employee Stock Purchase Plan")
    assert not pay.search("Increase Authorized Common Stock")
    assert not pay.search("Approve Stock Split")
