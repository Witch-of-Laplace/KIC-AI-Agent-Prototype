"""#150 TSLA 실험에서 나온 두 문제: OTHER 안건의 Tier 3 탐색 생략, 감사 보수 표 단위 미환산."""

import pytest

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.agenda_builder import audit_fees
from kic_proxy_agent.ingest.def14a_parser import ParsedTable
from kic_proxy_agent.schemas import AgendaItem, AgendaType, QualityGateResult, Tier
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _table(head: list[list[str]], audit: str, tax: str, caption: str = "") -> ParsedTable:
    return ParsedTable(
        doc_id="SEC-AUDIT-FEES-TABLE-1",
        section_doc_id="SEC-AUDIT-FEES",
        section="Audit Fees",
        page=1,
        rows=[*head, ["Audit Fees(1)", "$", audit], ["Tax Fees", "$", tax]],
        caption=caption,
    )


def test_other_agenda_is_at_least_tier2_so_investigation_is_not_skipped() -> None:
    meeting = SampleSecProvider().fetch_meeting("acorp")
    agenda = AgendaItem(
        agenda_id="AG-99",
        proposal_number="4",
        title="Approval of the 2025 CEO Performance Award",
        agenda_type=AgendaType.OTHER,
    )
    engine = RuleEngine()
    pre = engine.evaluate_pre_tier(
        meeting.model_copy(update={"is_proxy_contest": False}),
        agenda,
        QualityGateResult(passed=True),
    )
    assert pre.pre_tier == Tier.TIER_2
    assert not engine.get_search_budget(pre.pre_tier).skip_investigation


@pytest.mark.parametrize(
    ("head", "caption", "audit", "tax", "want"),
    [
        ([["", "2025"], ["", "(in thousands)"]], "", "12,628", "500", (12_628_000, 500_000)),
        ([["($000)", "2025"]], "", "11,913", "706", (11_913_000, 706_000)),
        ([["", "2025"], ["", "($ IN MILLIONS)"]], "", "34.5", "1.5", (34_500_000, 1_500_000)),
        ([["DOLLARS IN MILLIONS", "2025"]], "", "14.5", "5.5", (14_500_000, 5_500_000)),
        # TSLA: 단위가 표 바로 앞 문단에만 있다
        (
            [["", "2024"]],
            "The dollar amounts in the table and accompanying footnotes are in thousands.",
            "15,634",
            "2,235",
            (15_634_000, 2_235_000),
        ),
        ([["", "2025"]], "Fees billed by our auditor.", "4,000,000", "500,000", (4e6, 5e5)),
        # 이미 달러인 표 앞의 "$2 million" 같은 금액 문장은 단위 표기가 아니다
        ([["", "2025"]], "Fees rose by $2 million in 2025.", "4,000,000", "500,000", (4e6, 5e5)),
    ],
)
def test_audit_fees_are_converted_to_dollars(head, caption, audit, tax, want) -> None:
    fees = audit_fees([_table(head, audit, tax, caption)], [])
    assert fees is not None
    assert (fees["audit_fees_usd"], fees["non_audit_fees_usd"]) == pytest.approx(want)
    assert fees["fee_components"]["tax_fees_usd"] == pytest.approx(want[1])
    assert fees["non_audit_fee_ratio"] == round(want[1] / sum(want), 4)


def test_small_fees_without_unit_keep_ratio_but_not_dollar_amounts() -> None:
    warns: list[str] = []
    fees = audit_fees([_table([["", "2025"]], "7.7", "1.1")], warns)
    assert fees is not None
    assert fees["non_audit_fee_ratio"] == 0.125
    assert "audit_fees_usd" not in fees and "non_audit_fees_usd" not in fees
    assert "fee_components" not in fees
    assert set(fees["fact_sources"]) == {"non_audit_fee_ratio"}
    assert any("단위" in w for w in warns)


@pytest.mark.parametrize(
    ("unit", "scale"),
    [
        ("(in $ thousands)", 1_000),
        ("($ thousands)", 1_000),
        ("(In US$ thousands)", 1_000),
        ("(Thousands)", 1_000),
        ("(in 000s)", 1_000),
        ("(in $ millions)", 1_000_000),
        ("($ millions)", 1_000_000),
    ],
)
def test_common_unit_notations_are_recognized(unit: str, scale: int) -> None:
    fees = audit_fees([_table([[unit, "2025"]], "120", "30")], [])
    assert fees is not None and fees.get("audit_fees_usd") == 120 * scale


def test_unrelated_unit_in_caption_does_not_inflate_dollar_table() -> None:
    warns: list[str] = []
    caption = "Our market cap table above is presented in thousands. / Fees billed:"
    fees = audit_fees([_table([["", "2025"]], "4,000,000", "500,000", caption)], warns)
    assert fees is not None and fees["non_audit_fee_ratio"] == 0.1111
    assert "audit_fees_usd" not in fees
    assert any("단위" in w for w in warns)
