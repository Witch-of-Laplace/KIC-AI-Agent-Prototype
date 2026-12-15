"""이슈 #15: 품질 게이트 XBRL 대조 — 일부러 넣은 대조 실패는 모두 Tier 1 (합성 fixture)."""

from pathlib import Path

import pytest

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl, run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.comp_extract import enrich_say_on_pay, extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.schemas import AgendaItem, AgendaType, MeetingBundle, Tier

HTML = (Path(__file__).parent / "fixtures" / "def14a_sct_full.htm").read_text(encoding="utf-8")
XBRL_25 = '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="fy25" unitRef="usd" decimals="0">'


def _meeting(html: str, *, mutate=None) -> MeetingBundle:
    parsed = parse_def14a(html)
    ex = extract_sct(parsed)
    sop = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
    )
    other = AgendaItem(
        agenda_id="PROP-1",
        proposal_number="1",
        title="Directors",
        agenda_type=AgendaType.DIRECTOR_ELECTION,
        source_doc_ids=["SEC-PROP-2"],
    )
    m = MeetingBundle(
        meeting_id="M",
        cik="1",
        company_name="Synthetic",
        ticker="SYN",
        meeting_date="2026-05-14",
        filing_url="https://www.sec.gov/x",
        filing_hash="h",
        collected_at="t",
        xbrl_reconciliation=reconcile_xbrl(parsed, ex),
        documents=parsed.to_chunks(),
        agendas=[enrich_say_on_pay(sop, parsed, ex), other],
    )
    return mutate(m) if mutate else m


def _pre_tier(m: MeetingBundle, agenda_id: str = "PROP-2") -> Tier:
    gate = run_quality_gate(m)
    agenda = next(a for a in m.agendas if a.agenda_id == agenda_id)
    return RuleEngine().evaluate_pre_tier(m, agenda, gate).pre_tier


def test_clean_meeting_matches_and_passes() -> None:
    m = _meeting(HTML)
    x = m.xbrl_reconciliation
    assert x.status == "matched" and x.ceo_total_comp_sct_usd == x.ceo_total_comp_xbrl_usd
    assert x.ceo_cap_xbrl_usd == 8_100_000
    gate = run_quality_gate(m)
    assert gate.passed, gate.reasons


def test_diff_of_exactly_1000_still_matches() -> None:
    m = _meeting(HTML.replace(f"{XBRL_25}10,800,000", f"{XBRL_25}10,799,000"))
    assert m.xbrl_reconciliation.status == "matched"


def test_peo_found_by_xbrl_value_when_peo_name_differs() -> None:
    """XBRL PeoName이 어느 SCT 행과도 맞지 않아도(표기 차이) 값이 맞는 행이 하나면 대조한다 (#150)."""
    m = _meeting(HTML.replace("Jane Roe</ix:nonNumeric>", "Nobody</ix:nonNumeric>"))
    assert m.xbrl_reconciliation.status == "matched"
    assert m.xbrl_reconciliation.ceo_total_comp_sct_usd == 10_800_000


def test_untitled_sct_accepted_when_xbrl_value_matches() -> None:
    """제목이 없어도 SCT 꼴 표의 행이 XBRL PEO 총보수와 맞으면 SCT로 인정한다 (PACCAR, #150)."""
    m = _meeting(HTML.replace("Summary Compensation Table", "Other Table"))
    assert m.xbrl_reconciliation.status == "matched"


def _drop_doc(doc_id: str):
    def f(m: MeetingBundle) -> MeetingBundle:
        docs = [d for d in m.documents if d.doc_id != doc_id]
        return m.model_copy(update={"documents": docs})

    return f


def _no_sources(m: MeetingBundle) -> MeetingBundle:
    sop = m.agendas[0].model_copy(update={"source_doc_ids": []})
    return m.model_copy(update={"agendas": [sop, *m.agendas[1:]]})


# 일부러 넣은 대조 실패 (사례 이름, 원문 변형, 번들 변형)
FAILURES = [
    ("xbrl_diff_over_1000", HTML.replace(f"{XBRL_25}10,800,000", f"{XBRL_25}10,798,999"), None),
    ("xbrl_fact_missing", HTML.replace("ecd:PeoTotalCompAmt", "ecd:Dropped"), None),
    (
        "xbrl_wrong_year_only",
        HTML.replace('contextRef="fy25" unitRef', 'contextRef="x" unitRef'),
        None,
    ),
    (
        # 이름도 값도 PEO 행을 가리키지 않는다 (이름만 다르면 값으로 찾는다 → 아래 테스트)
        "peo_not_identifiable",
        HTML.replace("Jane Roe</ix:nonNumeric>", "Nobody</ix:nonNumeric>").replace(
            f"{XBRL_25}10,800,000", f"{XBRL_25}12,345,678"
        ),
        None,
    ),
    ("sct_total_unparsable", HTML.replace("<td>10,800,000</td>", "<td>n/a</td>"), None),
    # CEO 행 합계 오류 (#150 결정 1: 다른 행만 깨진 표는 test_gate_policy_150에서 통과)
    (
        "sct_sum_mismatch",
        HTML.replace(
            "<td>1,000,000</td><td>&#8212;</td><td>6,000,000",
            "<td>1,100,000</td><td>&#8212;</td><td>6,000,000",
        ),
        None,
    ),
    (
        "sct_table_shifted",
        HTML.replace("<td>&#8212;</td><td>500,000</td>", "<td>500,000</td>"),
        None,
    ),
    (
        # 제목도 없고 XBRL 값과 맞는 행도 없는 표 (제목만 없으면 값으로 SCT를 인정 → 아래 테스트)
        "sct_section_missing",
        HTML.replace("Summary Compensation Table", "Other Table").replace(
            f"{XBRL_25}10,800,000", f"{XBRL_25}12,345,678"
        ),
        None,
    ),
    ("cited_table_id_missing", HTML, _drop_doc("SEC-SCT-TABLE-1")),
    ("cited_footnote_id_missing", HTML, _drop_doc("FN-SEC-SCT-TABLE-1-1")),
    ("agenda_source_missing", HTML, _no_sources),
]


@pytest.mark.parametrize(("name", "html", "mutate"), FAILURES, ids=[f[0] for f in FAILURES])
def test_every_planted_failure_forces_tier1(name, html, mutate) -> None:
    m = _meeting(html, mutate=mutate)
    gate = run_quality_gate(m)
    assert not gate.passed and "PROP-2" in gate.forced_tier1_agenda_ids, name
    assert _pre_tier(m) == Tier.TIER_1
    # 보수 대조 실패는 보수 안건만 올린다 (다른 안건은 상향 대상 아님)
    if mutate is None:
        assert "PROP-1" not in gate.forced_tier1_agenda_ids


def test_gate_without_sct_facts_keeps_mock_behaviour() -> None:
    """extracted_facts에 sct가 없는 기존 샘플 안건은 새 검사로 바뀌지 않는다."""
    m = _meeting(HTML)
    plain = m.agendas[0].model_copy(update={"extracted_facts": {}})
    gate = run_quality_gate(m.model_copy(update={"agendas": [plain, m.agendas[1]]}))
    assert gate.passed


def test_edgar_provider_fills_xbrl_reconciliation(tmp_path: Path) -> None:
    from kic_proxy_agent.ingest.edgar_client import HttpResponse
    from kic_proxy_agent.ingest.edgar_filings import archive_url
    from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
    from tests.edgar_fakes import FakeTransport, make_client
    from tests.test_edgar_filings import CIK, _routes

    routes = _routes(CIK, "TEST CORP")
    body = HTML.replace(f"{XBRL_25}10,800,000", f"{XBRL_25}10,700,000").encode()
    routes[archive_url(CIK, "0000000003-26-000003", "def14a.htm")] = [HttpResponse(200, body)]
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(routes)))
    bundle = provider.fetch_meeting(CIK)
    assert provider.comp_extractions[bundle.meeting_id].confidence == "high"
    x = bundle.xbrl_reconciliation
    assert (x.status, x.ceo_total_comp_sct_usd, x.ceo_total_comp_xbrl_usd) == (
        "mismatch",
        10_800_000,
        10_700_000,
    )


def test_edgar_provider_low_confidence_table_forces_tier1(tmp_path: Path) -> None:
    """실데이터 경로(enrich_say_on_pay 없이): John 행이 밀려 low면 Jane Total이 XBRL과 같아도 Tier 1."""
    from kic_proxy_agent.ingest.edgar_client import HttpResponse
    from kic_proxy_agent.ingest.edgar_filings import archive_url
    from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
    from tests.edgar_fakes import FakeTransport, make_client
    from tests.test_edgar_filings import CIK, _routes

    routes = _routes(CIK, "TEST CORP")
    body = HTML.replace("<td>&#8212;</td><td>500,000</td>", "<td>500,000</td>").encode()
    routes[archive_url(CIK, "0000000003-26-000003", "def14a.htm")] = [HttpResponse(200, body)]
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(routes)))
    bundle = provider.fetch_meeting(CIK)
    assert provider.comp_extractions[bundle.meeting_id].confidence == "low"
    x = bundle.xbrl_reconciliation
    assert x.status == "missing" and x.ceo_total_comp_xbrl_usd == 10_800_000
    sop = AgendaItem(
        agenda_id="PROP-2",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=[bundle.documents[0].doc_id],
    )
    m = bundle.model_copy(update={"agendas": [sop]})
    assert "PROP-2" in run_quality_gate(m).forced_tier1_agenda_ids
    assert _pre_tier(m) == Tier.TIER_1
