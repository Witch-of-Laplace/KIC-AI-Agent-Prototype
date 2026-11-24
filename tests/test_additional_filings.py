"""이슈 #26: 추가 공시(DEFA14A·8-K) → 영향 안건만 재계획.

아래 HTML은 모두 테스트용으로 만든 합성 문서다 (실제 공시 아님).
"""

from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.additional_filings import (
    AGENDAS_UNKNOWN_REASON,
    CONSERVATIVE_REASON,
    UNRELATED_REASON,
    build_additional_filing_event,
    html_to_text,
    match_affected_agendas,
)
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import archive_url
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import FilingMetadata, FormType
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import (
    AgendasUnknownError,
    EdgarSecProvider,
    SampleSecProvider,
)
from tests.edgar_fakes import FakeTransport, make_client
from tests.test_edgar_filings import CIK, _routes

MEETING = SampleSecProvider().fetch_meeting("acorp")  # AG-01 1A, AG-02 1B, AG-03 2, AG-04 3


def _filing(form: FormType = FormType.DEFA14A) -> FilingMetadata:
    return FilingMetadata(
        cik=MEETING.cik,
        accession_number="0000000009-26-000009",
        form_type=form,
        filing_date="2026-04-28",
        primary_document="synthetic.htm",
        source_url="https://www.sec.gov/Archives/edgar/data/1999999/000000000926000009/synthetic.htm",
    )


def _match(html: str) -> tuple[list[str], str]:
    return match_affected_agendas(html_to_text(html.encode()), MEETING.agendas)


def test_html_to_text_drops_script_and_collapses_whitespace() -> None:
    raw = b"<html><style>p{}</style><script>var x=1;</script><p>Deloitte &amp;\n  Touche</p></html>"
    assert html_to_text(raw) == "Deloitte & Touche"


ALL = [a.agenda_id for a in MEETING.agendas]


@pytest.mark.parametrize(
    ("html", "expected", "reason_part"),
    [
        ("Proxy statement supplement regarding Proposal No. 3.", ["AG-04"], "Proposal 3"),
        ("Proxy supplement: Proposal 1 is amended.", ["AG-01", "AG-02"], "Proposal 1"),
        ("Proxy supplement on Proposals 2 and 3.", ["AG-03", "AG-04"], "Proposal 2"),
        ("Proxy supplement on Proposal Nos. 1B, 2 & 3.", ["AG-02", "AG-03", "AG-04"], "1B"),
        ("Proxy supplement: Proposal 1B only.", ["AG-02"], "Proposal 1B"),
        ("Proxy supplement: Proposal 10 is withdrawn.", ALL, CONSERVATIVE_REASON),
        ("Clawback for our named executive officers.", ["AG-03"], "named executive officer"),
        ("Director John Smith withdrew from the annual meeting.", ["AG-02"], "John Smith"),
        ("Item 5.02 Departure of Directors. Item 9.01 Exhibits.", ALL, CONSERVATIVE_REASON),
        ("Additional proxy soliciting materials. Please vote.", ALL, CONSERVATIVE_REASON),
        ("Item 2.02 Results of Operations. Revenue rose 5%.", [], UNRELATED_REASON),
    ],
)
def test_match_rules(html: str, expected: list[str], reason_part: str) -> None:
    ids, reason = _match(f"<p>{html}</p>")
    assert ids == expected
    assert reason_part in reason


def test_unrelated_8k_builds_no_event() -> None:
    event = build_additional_filing_event(_filing(FormType.FORM_8K), b"<p>Revenue</p>", MEETING)
    assert event is None


def test_auditor_abbreviation_and_name_boundaries() -> None:
    agendas = SampleSecProvider().fetch_meeting("bcorp").agendas  # BG-01 Robert Park, BG-03 PwC
    assert match_affected_agendas("PwC will attend the annual meeting.", agendas)[0] == ["BG-03"]
    # "Robert Park"가 "Robert Parker"에 부분 일치하지 않음 → 특정 실패(전체)
    assert len(match_affected_agendas("Robert Parker joined the proxy team.", agendas)[0]) == 3
    titled = [MEETING.agendas[0].model_copy(update={"title": "Election of Director Jane Doe"})]
    assert match_affected_agendas("Jane Doe resigned before the vote.", titled)[0] == ["AG-01"]


def test_build_event_fills_only_from_filing() -> None:
    event = build_additional_filing_event(
        _filing(), b"<p>Revised say-on-pay disclosure.</p>", MEETING
    )
    assert event is not None
    assert event.filing_type == "DEFA14A"
    assert event.filing_date == "2026-04-28"
    assert event.affected_agenda_ids == ["AG-03"]
    (doc,) = event.new_documents
    assert doc.doc_id == "DEFA14A-0000000009-26-000009"
    assert doc.text == "Revised say-on-pay disclosure."


def test_end_to_end_only_affected_agenda_replans(tmp_path: Path) -> None:
    memory = LocalJsonMemoryStore(base_dir=tmp_path)
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
    )
    cfg = {"configurable": {"thread_id": "test-26-replan"}}
    s1 = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    assert set(s1["agenda_results"]) == {"AG-01", "AG-02", "AG-03", "AG-04"}

    html = b"<p>DEFA14A supplement: Proposal 2 (say-on-pay) clawback expansion.</p>"
    event = build_additional_filing_event(_filing(), html, s1["meeting"])
    assert event is not None and event.affected_agenda_ids == ["AG-03"]

    n_logs = len(memory.list_audit_logs())
    s2 = graph.invoke(
        Command(resume={"event_type": "additional_filing", "payload": event.model_dump()}),
        config=cfg,
    )
    new_logs = memory.list_audit_logs()[n_logs:]
    rerun = {e.agenda_id for e in new_logs if e.agenda_id}
    assert rerun == {"AG-03"}  # 다른 안건은 다시 돌지 않는다
    # is_replan: Block 5를 건너뛰고 Block 6 Planner로 직행
    assert not any(e.block.startswith("Block 5") for e in new_logs if e.agenda_id == "AG-03")
    assert "DEFA14A" in s2["additional_filing_notes"]["AG-03"]
    assert set(s2["additional_filing_notes"]) == {"AG-03"}
    for aid in ("AG-01", "AG-02", "AG-04"):
        assert s2["agenda_results"][aid] == s1["agenda_results"][aid]


def _provider(tmp_path: Path, defa_html: bytes) -> EdgarSecProvider:
    routes = _routes(CIK, "TEST CORP")
    routes[archive_url(CIK, "0000000004-26-000004", "defa.htm")] = [HttpResponse(200, defa_html)]
    return EdgarSecProvider(make_client(tmp_path, FakeTransport(routes)))


def test_edgar_provider_with_agendas_replans_only_affected(tmp_path: Path) -> None:
    provider = _provider(tmp_path, b"<p>Supplement: Proposal 1B nominee update.</p>")
    bundle = provider.fetch_meeting(CIK)
    meeting = bundle.model_copy(update={"agendas": MEETING.agendas})  # 그래프가 가진 안건
    (event,) = provider.build_events(bundle.meeting_id, meeting)  # 가짜 8-K 본문은 무관 → 빠짐
    assert event.filing_type == "DEFA14A"
    assert event.affected_agenda_ids == ["AG-02"]
    assert event.new_documents[0].page == 0  # 페이지 없음
    assert provider.check_additional_filings(bundle.meeting_id, meeting) == ["AG-02"]


def test_edgar_provider_without_agendas_flags_unknown(tmp_path: Path) -> None:
    provider = _provider(tmp_path, b"<p>Supplement: Proposal 1B nominee update.</p>")
    bundle = provider.fetch_meeting(CIK)  # 파서(#12) 전: agendas 없음
    (event,) = provider.build_events(bundle.meeting_id)
    assert event.affected_agenda_ids == []
    assert event.summary.endswith(AGENDAS_UNKNOWN_REASON)
    with pytest.raises(AgendasUnknownError):
        provider.check_additional_filings(bundle.meeting_id)
