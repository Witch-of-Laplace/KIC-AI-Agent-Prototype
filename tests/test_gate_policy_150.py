"""#150 결정 1·2: 다른 행 합계 오류만 있는 표, 반올림된 XBRL 값 (합성 fixture)."""

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.schemas import Tier
from tests.test_quality_gate_xbrl import HTML, XBRL_25, _meeting, _pre_tier

CFO_BAD = HTML.replace("<td>2,500,000</td>", "<td>2,600,000</td>")


def test_other_row_sum_error_passes_gate_when_ceo_matches_xbrl() -> None:
    m = _meeting(CFO_BAD)
    sct = m.agendas[0].extracted_facts["sct"]
    assert sct["confidence"] == "low"  # 표 문제는 그대로 남긴다
    assert m.xbrl_reconciliation.status == "matched"
    gate = run_quality_gate(m)
    assert gate.passed and _pre_tier(m) != Tier.TIER_1


def test_other_row_error_still_fails_when_ceo_does_not_match() -> None:
    m = _meeting(CFO_BAD.replace(f"{XBRL_25}10,800,000", f"{XBRL_25}10,700,000"))
    assert not run_quality_gate(m).passed and _pre_tier(m) == Tier.TIER_1


def test_table_level_problem_still_blocks() -> None:
    """칸이 밀린 행(표 단위 문제)이 있으면 행을 잘못 나눴을 수 있어 그대로 막는다."""
    m = _meeting(HTML.replace("<td>&#8212;</td><td>500,000</td>", "<td>500,000</td>"))
    assert not run_quality_gate(m).passed and _pre_tier(m) == Tier.TIER_1


def _rounded(xbrl_value: str) -> str:
    tag = XBRL_25.replace('decimals="0"', 'decimals="-5"')
    return HTML.replace(f"{XBRL_25}10,800,000", f"{tag}{xbrl_value}")


def test_rounded_xbrl_within_declared_precision_matches() -> None:
    """DKNG: XBRL이 10만 단위 반올림(decimals=-5)을 밝히면 그 반 단위(5만)까지 같은 값."""
    html = _rounded("10,800,000").replace("<td>10,800,000</td>", "<td>10,821,941</td>")
    m = _meeting(
        html.replace("<td>1,000,000</td><td>&#8212;</td>", "<td>1,021,941</td><td>&#8212;</td>", 1)
    )
    rec = m.xbrl_reconciliation
    assert rec.status == "matched", rec
    assert rec.peo_reconciliations[0].tolerance_usd == 50_000
    assert run_quality_gate(m).passed


def test_rounded_xbrl_outside_precision_still_mismatches() -> None:
    m = _meeting(_rounded("10,700,000"))
    assert m.xbrl_reconciliation.status == "mismatch"
    assert _pre_tier(m) == Tier.TIER_1


def test_mis_tagged_large_rounding_is_capped() -> None:
    """리뷰: decimals=-6·-9 오태그로 큰 차이가 맞지 않게 허용치는 값의 0.5%를 넘지 않는다."""
    for d in ("-6", "-9"):
        tag = XBRL_25.replace('decimals="0"', f'decimals="{d}"')
        m = _meeting(HTML.replace(f"{XBRL_25}10,800,000", f"{tag}10,000,000"))
        assert m.xbrl_reconciliation.status == "mismatch", d
        assert m.xbrl_reconciliation.peo_reconciliations[0].tolerance_usd == 50_000


def test_inf_or_bad_decimals_keep_default_tolerance() -> None:
    for d in ("INF", "x"):
        tag = XBRL_25.replace('decimals="0"', f'decimals="{d}"')
        m = _meeting(HTML.replace(f"{XBRL_25}10,800,000", f"{tag}10,800,000"))
        assert m.xbrl_reconciliation.peo_reconciliations[0].tolerance_usd == 1_000


def test_other_row_issue_plus_table_level_issue_blocks() -> None:
    m = _meeting(CFO_BAD.replace("<td>&#8212;</td><td>500,000</td>", "<td>500,000</td>"))
    assert not run_quality_gate(m).passed and _pre_tier(m) == Tier.TIER_1


def test_peo_previous_year_row_error_passes() -> None:
    """결정 1: PEO의 지난 연도 행만 합계가 깨지면 최근 연도 PEO 값은 XBRL로 확인해 통과."""
    m = _meeting(HTML.replace("<td>950,000</td>", "<td>960,000</td>"))
    assert m.agendas[0].extracted_facts["sct"]["confidence"] == "low"
    assert m.xbrl_reconciliation.status == "matched"
    assert run_quality_gate(m).passed
