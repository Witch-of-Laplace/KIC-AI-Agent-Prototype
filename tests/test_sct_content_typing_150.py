"""#150 보수표 열 판정: 머리말 단어 목록을 늘리지 않고 칸 내용·합계 항등식으로 (합성 fixture).

- 연도 열: 아래 칸이 모두 연도인 열 ("Yr." M&T)
- Total 열: 모든 행에서 구성 항목 합계와 같은 열 ("SEC TOTAL" GE, "SEC Total | Adjusted SEC Total" Eversource)
- 값 없는 칸: 유니코드 대시 전체 ('―' STLD)
"""

from pathlib import Path

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct, peo_total
from kic_proxy_agent.ingest.def14a_parser import parse_def14a

HTML = (Path(__file__).parent / "fixtures" / "def14a_sct_full.htm").read_text(encoding="utf-8")


def _rec(html: str):
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    return parsed, ex, reconcile_xbrl(parsed, ex)


def test_year_column_found_by_content() -> None:
    # 머리말 "Yr." (M&T): 아래 칸이 모두 연도인 열
    _parsed, ex, rec = _rec(HTML.replace("<b>Year</b>", "<b>Yr.</b>"))
    assert ex.confidence == "high" and rec.status == "matched"


def test_total_column_found_by_sum_identity() -> None:
    # 머리말 "SEC Total" (GE·Eversource): 모든 행에서 구성 항목 합계와 같은 열
    parsed, ex, rec = _rec(HTML.replace("<b>Total ($)</b>", "<b>SEC Total ($)</b>"))
    assert ex.confidence == "high" and rec.status == "matched"
    assert peo_total(ex, parsed).amount == 10_800_000


def test_total_column_not_guessed_when_sum_breaks() -> None:
    # 합계가 맞지 않으면 그 열을 Total로 보지 않는다 → 표를 못 읽음 (Tier 1)
    html = HTML.replace("<b>Total ($)</b>", "<b>SEC Total ($)</b>").replace(
        "<td>10,800,000</td>", "<td>10,900,000</td>"
    )
    _, ex, rec = _rec(html)
    assert not ex.rows and rec.status != "matched"


def test_unicode_horizontal_bar_is_empty_value() -> None:
    # '―'(U+2015)도 값 없는 칸 (STLD)
    _, ex, rec = _rec(HTML.replace("&#8212;", "&#8213;"))
    assert ex.confidence == "high" and rec.status == "matched"


def test_column_right_of_total_is_supplemental() -> None:
    # "SEC Total | Adjusted SEC Total" (Eversource): 합계와 맞는 열이 Total, 그 오른쪽은 보조 합계
    import re

    html = HTML.replace(
        "<td><b>Total ($)</b></td>",
        "<td><b>SEC Total ($)</b></td><td><b>Adjusted SEC Total ($)</b></td>",
    )
    html = re.sub(r"(<td>\$</td><td>[\d,]+</td>)</tr>", r"\1<td>1,234</td></tr>", html)
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    assert ex.confidence == "high"
    assert peo_total(ex, parsed).amount == 10_800_000
