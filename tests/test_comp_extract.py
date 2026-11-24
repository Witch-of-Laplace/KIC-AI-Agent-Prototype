"""이슈 #13: SCT 행 추출·mini 폴백 훅·레드 플래그 연결 (합성 fixture, 네트워크 없음)."""

from pathlib import Path

import pytest

from kic_proxy_agent.ingest.comp_extract import (
    CompExtraction,
    MiniJsonFallback,
    enrich_say_on_pay,
    extract_sct,
    peo_total,
)
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def full():
    return parse_def14a((FIXTURES / "def14a_sct_full.htm").read_bytes())


def test_full_sct_rows_values_and_locations(full) -> None:
    ex = extract_sct(full)
    assert ex.confidence == "high" and ex.source == "parser" and ex.issues == []
    assert [(r.name, r.year) for r in ex.rows] == [
        ("Jane Roe, Chief Executive Officer", 2025),
        ("Jane Roe, Chief Executive Officer", 2024),  # 이름 칸이 빈 연도 행은 위 이름을 잇는다
        ("John Poe, Chief Financial Officer", 2025),
    ]
    jane = ex.rows[0].values
    assert jane["salary"].amount == 1_000_000 and jane["bonus"].amount is None
    assert jane["bonus"].raw == "—"
    assert jane["total"].amount == 10_800_000
    assert jane["total"].doc_id == "SEC-SCT-TABLE-1" and jane["total"].section == (
        "Summary Compensation Table"
    )
    # 머리행 (1)·(2) 각주가 그 열의 값에 붙는다
    assert jane["stock_awards"].footnote_doc_ids == ["FN-SEC-SCT-TABLE-1-1"]
    assert jane["all_other"].footnote_doc_ids == ["FN-SEC-SCT-TABLE-1-2"]
    assert set(jane) == {
        "salary",
        "bonus",
        "stock_awards",
        "option_awards",
        "non_equity_incentive",
        "pension_nqdc_change",
        "all_other",
        "total",
    }


def test_peo_total_uses_xbrl_peo_name_and_latest_year(full) -> None:
    v = peo_total(extract_sct(full), full)
    assert v is not None and v.amount == 10_800_000 and v.row == 1


def test_existing_bold_fixture_partial_columns() -> None:
    bold = parse_def14a((FIXTURES / "def14a_bold.htm").read_bytes())
    ex = extract_sct(bold)
    assert ex.confidence == "high"
    assert ex.rows[1].values["total"].amount == -12_500
    assert ex.rows[1].footnote_doc_ids == ["FN-SEC-SCT-TABLE-1-2"]  # 이름 칸 각주


def test_sum_mismatch_is_low_confidence(full) -> None:
    html = (FIXTURES / "def14a_sct_full.htm").read_text(encoding="utf-8")
    broken = parse_def14a(html.replace("<td>2,500,000</td>", "<td>2,600,000</td>"))
    ex = extract_sct(broken)
    assert ex.confidence == "low" and any("합계" in i for i in ex.issues)


def test_broken_table_without_fallback_is_low_confidence() -> None:
    edge = parse_def14a((FIXTURES / "def14a_edge.htm").read_bytes())  # Total 열 없음
    ex = extract_sct(edge)
    assert ex.confidence == "low" and ex.rows == [] and ex.source == "parser"


def test_missing_sct_section() -> None:
    ex = extract_sct(parse_def14a("<p><b>Proposal 1</b></p><p>x</p>"))
    assert ex.confidence == "low" and ex.table_doc_id is None


class FakeMini:
    """RealAgentLLMClient.extract_json과 같은 모양의 가짜 (네트워크 없음)."""

    def __init__(self, payload: dict) -> None:
        self.payload, self.calls = payload, 0

    def extract_json(self, system_prompt: str, user_prompt: str, **_: object) -> dict:
        self.calls += 1
        return self.payload


def _shifted(full_html: str):
    # John 행에서 칸 하나를 지워 열 정렬을 깨뜨린다 → 결정론 파서는 low confidence
    return parse_def14a(full_html.replace("<td>&#8212;</td><td>500,000</td>", "<td>500,000</td>"))


def _cell(amount: float, row: int = 1, col: int = 11) -> dict:
    return {"rows": [{"name": "Jane Roe", "year": 2025, "values": {"total": [amount, row, col]}}]}


def test_mini_fallback_called_only_when_low_and_values_verified() -> None:
    html = (FIXTURES / "def14a_sct_full.htm").read_text(encoding="utf-8")
    parsed = _shifted(html)
    assert extract_sct(parsed).confidence == "low"
    mini = FakeMini(_cell(10_800_000))  # 원문 row 1 / col 11 칸 값과 같다
    ex = extract_sct(parsed, fallback=MiniJsonFallback(mini))
    assert mini.calls == 1 and ex.source == "mini" and ex.confidence == "high"
    total = ex.rows[0].values["total"]
    assert total.amount == 10_800_000 and total.doc_id == "SEC-SCT-TABLE-1" and total.col == 11
    # 원문 칸 값과 다른 숫자(지어낸 값)·없는 칸은 버리고 low로 남는다
    for payload in (_cell(999), _cell(10_800_000, row=9, col=9)):
        ex_bad = extract_sct(parsed, fallback=MiniJsonFallback(FakeMini(payload)))
        assert ex_bad.confidence == "low" and ex_bad.source == "parser"
    high = extract_sct(parse_def14a(html), fallback=MiniJsonFallback(mini))
    assert mini.calls == 1 and high.source == "parser"


def test_enrich_say_on_pay_links_red_flags_and_sources(full) -> None:
    agenda = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
    )
    ex = extract_sct(full)
    out = enrich_say_on_pay(agenda, full, ex)
    assert "RF-COMP-03" in out.detected_red_flags
    assert {"SEC-PROP-2", "SEC-SCT-TABLE-1", "SEC-CDA"} <= set(out.source_doc_ids)
    sct = out.extracted_facts["sct"]
    assert sct["confidence"] == "high" and sct["peo_total_usd"] == 10_800_000
    assert "FN-SEC-SCT-TABLE-1-1" in sct["doc_ids"]
    assert agenda.detected_red_flags == []  # 원본 불변
    assert isinstance(CompExtraction.model_validate(sct["extraction"]), CompExtraction)
