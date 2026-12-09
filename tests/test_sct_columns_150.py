"""#150: 2024~25 새 공시에서 열 이름을 몰라 합계 검사에 걸리던 보수 요약표 (합성 표, 실원문 머리말 그대로)."""

from __future__ import annotations

import pytest

from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def _sct(head_rows: str, body: str) -> str:
    return "<p><b>Summary Compensation Table</b></p><table>" + head_rows + body + "</table>"


def _row(*cells: str) -> str:
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"


@pytest.mark.parametrize(
    ("label", "key"),
    [
        ("Non-Equity Plan Compensation ($)", "non_equity_incentive"),  # MANH
        ("Non-Equity Plan Incentive Compensation ($)", "non_equity_incentive"),  # MRNA
        ("SAR Awards ($)(c)", "option_awards"),  # EOG
        ("OPTION BASED AWARDS ($)", "option_awards"),  # WCN
        ("SHARE BASED AWARDS ($)", "stock_awards"),  # WCN
    ],
)
def test_more_column_names(label: str, key: str) -> None:
    html = _sct(
        _row("Name and Principal Position", "Year", "Salary ($)", label, "Total ($)"),
        _row("Jane Roe Chief Executive Officer", "2025", "1,000,000", "500,000", "1,500,000"),
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert ex.rows[0].values[key].amount == 500_000


def test_sub_columns_under_a_spanning_award_head_are_summed() -> None:
    """EG·FANG: 위 줄 'Stock Awards'가 두 칸에 걸치고 아래 줄이 'Restricted Stock'|'Performance Share Unit'."""
    head = (
        "<tr><td></td><td></td><td></td><td colspan='2'>Stock Awards ($)</td><td></td></tr>"
        + _row(
            "Name and Principal Position",
            "Year",
            "Salary ($)",
            "Performance-based(2)",
            "Time Vested(3)",
            "Total ($)",
        )
    )
    html = _sct(
        head,
        _row(
            "Jane Roe Chief Executive Officer",
            "2025",
            "1,000,000",
            "300,000",
            "200,000",
            "1,500,000",
        ),
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    v = ex.rows[0].values["stock_awards"]
    assert v.amount == 500_000 and len(v.parts) == 2


HEAD = _row("Name and Principal Position", "Year", "Salary ($)", "Bonus ($)", "Total ($)")


def test_unit_row_under_header_is_skipped() -> None:
    """JKHY·MKTX: 머리행 아래 '($)' 단위 줄."""
    html = _sct(
        HEAD + _row("", "", "($)", "($) (1)", "($)"),
        _row("Jane Roe Chief Executive Officer", "2025", "1,000,000", "500,000", "1,500,000"),
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert ex.rows[0].year == 2025


@pytest.mark.parametrize(("raw", "year"), [("FY23", 2023), ("FY 2024", 2024), ("2022-23", 2023)])
def test_fiscal_year_labels(raw: str, year: int) -> None:
    """LOGI 'FY23'·PG '2022-23'."""
    html = _sct(
        HEAD,
        _row("Jane Roe Chief Executive Officer", raw, "1,000,000", "500,000", "1,500,000"),
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert ex.rows[0].year == year


def test_lettered_footnote_after_name_is_removed() -> None:
    """NTAP 'George Kurian(5a, 5b)'."""
    html = _sct(
        HEAD,
        _row(
            "George Kurian(5a, 5b) Chief Executive Officer", "2025", "1,000,000", "0", "1,000,000"
        ),
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.confidence == "high", ex.issues
    assert ex.rows[0].name.startswith("George Kurian Chief")


def _spanning(sub: list[str], values: list[str], *, extra_top: str = "") -> str:
    top = (
        extra_top
        + "<tr><td></td><td></td><td></td>"
        + f"<td colspan='{len(sub)}'>Stock Awards ($)</td><td></td></tr>"
    )
    head = _row("Name and Principal Position", "Year", "Salary ($)", *sub, "Total ($)")
    return _sct(top + head, _row("Jane Roe Chief Executive Officer", "2025", *values))


@pytest.mark.parametrize("subtotal", ["Total(3) ($)", "Aggregate ($)", "Total Stock Awards ($)"])
def test_subtotal_under_spanning_head_is_not_added_twice(subtotal: str) -> None:
    """리뷰: PWR처럼 'Stock Awards' 아래 PSUs | RSUs | 소계가 있으면 소계를 다시 더하지 않는다."""
    html = _spanning(["PSUs ($)", "RSUs ($)", subtotal], ["1,000", "300", "200", "500", "1,500"])
    ex = extract_sct(parse_def14a(html))
    v = ex.rows[0].values
    assert v["total"].amount == 1_500
    assert v["stock_awards"].amount == 500


def test_full_width_note_above_header_is_not_a_parent() -> None:
    """리뷰: 표 전체 폭 설명 줄('Stock awards reflect …')이 직함 열에 KEY를 주지 않는다."""
    note = "<tr><td colspan='7'>Stock awards reflect grant date fair value</td></tr>"
    head = _row(
        "Name",
        "Principal Position",
        "Year",
        "Salary ($)",
        "Bonus ($)",
        "Option Awards ($)",
        "Total ($)",
    )
    body = _row("Jane Roe", "Chief Executive Officer", "2025", "1,000", "200", "300", "1,500")
    ex = extract_sct(parse_def14a(_sct(note + head, body)))
    assert ex.confidence == "high", ex.issues


@pytest.mark.parametrize(("raw", "year"), [("FY99", 1999), ("1999-00", 2000), ("FY25", 2025)])
def test_two_digit_years_keep_their_century(raw: str, year: int) -> None:
    html = _sct(
        HEAD, _row("Jane Roe Chief Executive Officer", raw, "1,000,000", "500,000", "1,500,000")
    )
    ex = extract_sct(parse_def14a(html))
    assert ex.rows and ex.rows[0].year == year, ex.issues
