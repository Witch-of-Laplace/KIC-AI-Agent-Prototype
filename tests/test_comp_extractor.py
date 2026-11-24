"""이슈 #13: SCT 보수 추출 · XBRL 대조 · 품질 게이트 Tier 1 강제 (합성 fixture, 네트워크 없음)."""

from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.comp_extractor import extract_sct, reconcile_xbrl
from kic_proxy_agent.ingest.def14a_parser import ParsedTable, parse_def14a
from kic_proxy_agent.schemas import (
    AgendaItem,
    AgendaType,
    MeetingBundle,
    Tier,
    XBRLReconciliation,
)

FIXTURE = (Path(__file__).parent / "fixtures" / "def14a_comp.htm").read_text(encoding="utf-8")
XBRL_2025 = ">9,000,000</ix:nonFraction>"
CEO_2025_TAIL = "<td>$</td><td>250,000(3)</td><td>$</td><td>9,000,000</td>"


def _run(html: str = FIXTURE, *, agenda_ids: list[str] | None = None, xbrl=None):
    parsed = parse_def14a(html)
    rec = xbrl or reconcile_xbrl(parsed, extract_sct(parsed))
    agenda = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Advisory Vote to Approve Executive Compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"] if agenda_ids is None else agenda_ids,
    )
    meeting = MeetingBundle(
        meeting_id="MTG-SYN",
        cik="0000000001",
        company_name="SYNTHETIC",
        ticker="SYN",
        meeting_date="2026-05-20",
        filing_url="",
        filing_hash="",
        collected_at="",
        xbrl_reconciliation=rec,
        documents=parsed.to_chunks(),
        agendas=[agenda],
    )
    gate = run_quality_gate(meeting)
    pre = RuleEngine().evaluate_pre_tier(meeting, agenda, gate)
    return rec, gate, pre


# --- 추출기 --------------------------------------------------------------------


def test_extracts_all_sct_columns_with_locations() -> None:
    ext = extract_sct(parse_def14a(FIXTURE))
    assert ext.table_doc_id == "SEC-SCT-TABLE-1"
    assert [(r.name.split()[0], r.year) for r in ext.rows] == [
        ("Alex", 2025),
        ("Alex", 2024),  # 이름 칸이 빈 다음 연도 행은 위 이름을 이어 쓴다
        ("Blake", 2025),
    ]
    ceo = ext.rows[0]
    assert ceo.confidence == "high" and not ceo.issues
    assert {k: v.value for k, v in ceo.values.items()} == {
        "salary": 1_200_000,
        "stock_awards": 6_000_000,
        "non_equity": 1_500_000,
        "pension_nqdc": 50_000,
        "all_other": 250_000,
        "total": 9_000_000,
    }  # 대시(—) 칸은 값을 만들지 않는다
    total = ceo.values["total"]
    assert (total.doc_id, total.section, total.row, total.col) == (
        "SEC-SCT-TABLE-1",
        "Summary Compensation Table",
        1,
        18,
    )
    assert ceo.values["stock_awards"].footnote_doc_ids == ["FN-SEC-SCT-TABLE-1-1"]
    assert ceo.values["all_other"].footnote_doc_ids == [
        "FN-SEC-SCT-TABLE-1-2",  # 열 머리 각주
        "FN-SEC-SCT-TABLE-1-3",  # 셀 각주
    ]


def test_no_sct_section_yields_empty_extraction() -> None:
    ext = extract_sct(parse_def14a("<p><b>Proposal 1</b></p><p>Elect.</p>"))
    assert ext.table_doc_id is None and ext.rows == []


class _Fallback:
    def __init__(self, values: dict[str, float]) -> None:
        self.values = values

    def extract_sct(self, table: ParsedTable) -> list[dict]:
        return [{"name": "Alex Sample", "year": 2025, "values": self.values}]


def _broken() -> str:
    return FIXTURE.replace("<td>$</td><td>&#8212;</td>", "", 1)  # CEO 2025 행 Bonus 칸 빠짐


def test_fallback_values_only_accepted_when_in_table_cells() -> None:
    parsed = parse_def14a(_broken())
    good = {
        "salary": 1_200_000,
        "stock_awards": 6_000_000,
        "non_equity": 1_500_000,
        "pension_nqdc": 50_000,
        "all_other": 250_000,
        "total": 9_000_000,
    }
    row = extract_sct(parsed, fallback=_Fallback(good)).rows[0]
    assert row.confidence == "fallback"
    assert (row.values["total"].row, row.values["total"].col) == (1, 16)  # 칸이 빠져 당겨짐

    made_up = {**good, "total": 9_123_456}  # 표에 없는 값
    row = extract_sct(parsed, fallback=_Fallback(made_up)).rows[0]
    assert row.confidence == "low" and "total" not in row.values


# --- XBRL 대조 + 게이트 → Tier ---------------------------------------------------


def test_normal_control_matches_and_stays_tier3() -> None:
    rec, gate, pre = _run()
    assert rec.status == "matched"
    assert rec.ceo_total_comp_sct_usd == rec.ceo_total_comp_xbrl_usd == 9_000_000
    assert rec.ceo_cap_xbrl_usd == 8_100_000
    assert rec.extraction_confidence == "high"
    assert rec.evidence_doc_ids == ["SEC-SCT-TABLE-1", "SEC-PVP-TABLE-1"]
    assert gate.passed and pre.pre_tier == Tier.TIER_3


def test_boundary_1000_difference_is_matched() -> None:
    rec, gate, pre = _run(FIXTURE.replace(XBRL_2025, ">9,001,000</ix:nonFraction>"))
    assert rec.status == "matched" and gate.passed and pre.pre_tier == Tier.TIER_3


@pytest.mark.parametrize(
    ("html", "status"),
    [
        (FIXTURE.replace(XBRL_2025, ">9,001,001</ix:nonFraction>"), "mismatch"),  # $1,001
        (
            FIXTURE.replace(
                '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="c-2025" '
                'unitRef="usd" decimals="0">9,000,000</ix:nonFraction>',
                "9,000,000",
            ),
            "missing",
        ),  # XBRL 누락
        (_broken(), "missing"),  # 표 깨짐 (열 수 불일치 → total 없음)
        (
            FIXTURE.replace(CEO_2025_TAIL, CEO_2025_TAIL.replace("9,000,000", "9,500,000")),
            "mismatch",
        ),  # SCT 항목 합계 ≠ total
    ],
    ids=["xbrl-diff-1001", "xbrl-missing", "table-broken", "sct-sum-mismatch"],
)
def test_deliberate_failures_force_tier1(html: str, status: str) -> None:
    rec, gate, pre = _run(html)
    assert rec.status == status
    assert "PROP-2" in gate.forced_tier1_agenda_ids
    assert pre.pre_tier == Tier.TIER_1 and "GATE-001" in pre.triggered_rule_ids


def test_sct_sum_mismatch_marks_low_confidence() -> None:
    html = FIXTURE.replace(CEO_2025_TAIL, CEO_2025_TAIL.replace("9,000,000", "9,500,000"))
    rec, *_ = _run(html)
    assert rec.extraction_confidence == "low"


@pytest.mark.parametrize(
    "update",
    [
        {"evidence_doc_ids": []},  # 원문 ID 누락
        {"evidence_doc_ids": ["SEC-SCT-TABLE-9"]},  # documents에 없는 ID
        {"extraction_confidence": "low"},
        {"ceo_total_comp_sct_usd": None, "ceo_total_comp_xbrl_usd": None},
    ],
    ids=["evidence-empty", "evidence-unknown", "low-confidence", "total-none"],
)
def test_real_path_evidence_checks_force_tier1(update: dict) -> None:
    rec, *_ = _run()
    _, gate, pre = _run(xbrl=rec.model_copy(update=update))
    assert pre.pre_tier == Tier.TIER_1 and "PROP-2" in gate.forced_tier1_agenda_ids


@pytest.mark.parametrize("ids", [[], ["SEC-PROP-99"]], ids=["agenda-ids-empty", "agenda-ids-bad"])
def test_agenda_source_id_missing_or_wrong_forces_tier1(ids: list[str]) -> None:
    _, gate, pre = _run(agenda_ids=ids)
    assert pre.pre_tier == Tier.TIER_1 and not gate.passed


def test_sample_path_skips_evidence_checks() -> None:
    """새 필드가 None(샘플 JSON 경로)이면 기존 동작 그대로 통과한다."""
    sample = XBRLReconciliation(ceo_total_comp_sct_usd=1.0, ceo_total_comp_xbrl_usd=1.0)
    _, gate, pre = _run(xbrl=sample)
    assert gate.passed and pre.pre_tier == Tier.TIER_3


# --- EdgarSecProvider 연결 (가짜 전송) ------------------------------------------


def test_edgar_provider_fills_xbrl_reconciliation(tmp_path: Path) -> None:
    from kic_proxy_agent.ingest.edgar_client import HttpResponse
    from kic_proxy_agent.ingest.edgar_filings import archive_url
    from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
    from tests.edgar_fakes import FakeTransport, make_client
    from tests.test_edgar_filings import CIK, _routes

    routes = _routes(CIK, "TEST CORP")
    doc_url = archive_url(CIK, "0000000003-26-000003", "def14a.htm")
    routes[doc_url] = [HttpResponse(200, FIXTURE.encode("utf-8"))]
    bundle = EdgarSecProvider(make_client(tmp_path, FakeTransport(routes))).fetch_meeting(CIK)
    rec = bundle.xbrl_reconciliation
    assert rec.status == "matched" and rec.ceo_total_comp_sct_usd == 9_000_000
    assert set(rec.evidence_doc_ids or []) <= {d.doc_id for d in bundle.documents}
