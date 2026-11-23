"""이슈 #26: 추가 공시(DEFA14A·8-K) → 영향 안건만 재계획.

아래 HTML은 모두 테스트용으로 만든 합성 문서다 (실제 공시 아님).
"""

from pathlib import Path

from langgraph.types import Command

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.additional_filings import (
    CONSERVATIVE_REASON,
    UNRELATED_REASON,
    build_additional_filing_event,
    html_to_text,
    match_affected_agendas,
)
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import FilingMetadata, FormType
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider, SampleSecProvider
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


def test_proposal_number_hits_only_that_agenda() -> None:
    ids, reason = _match("<p>Supplement to the proxy statement regarding Proposal No. 3.</p>")
    assert ids == ["AG-04"]
    assert "Proposal 3" in reason


def test_proposal_parent_number_covers_sub_items() -> None:
    ids, _ = _match("<p>Proxy supplement: Proposal 1 is amended.</p>")
    assert ids == ["AG-01", "AG-02"]


def test_say_on_pay_keyword() -> None:
    ids, reason = _match("<p>We amended the clawback policy for our named executive officers.</p>")
    assert ids == ["AG-03"]
    assert "named executive officer" in reason


def test_director_name_match() -> None:
    ids, reason = _match("<p>Director John Smith has withdrawn from the annual meeting.</p>")
    assert ids == ["AG-02"]
    assert "John Smith" in reason


def test_8k_item_number_is_not_a_proposal_number() -> None:
    ids, _ = _match("<p>Item 5.02 Departure of Directors. Item 9.01 Exhibits.</p>")
    assert ids == [a.agenda_id for a in MEETING.agendas]  # 이사 관련이지만 안건 특정 실패


def test_unrelated_8k_returns_empty() -> None:
    ids, reason = _match("<p>Item 2.02 Results of Operations. Revenue rose 5%.</p>")
    assert ids == []
    assert reason == UNRELATED_REASON
    assert (
        build_additional_filing_event(_filing(FormType.FORM_8K), b"<p>Revenue</p>", MEETING) is None
    )


def test_proxy_related_but_unmatched_returns_all() -> None:
    ids, reason = _match("<p>Additional proxy soliciting materials. Please vote today.</p>")
    assert ids == ["AG-01", "AG-02", "AG-03", "AG-04"]
    assert reason == CONSERVATIVE_REASON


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


def test_edgar_provider_events_need_agendas(tmp_path: Path) -> None:
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes(CIK, "TEST CORP"))))
    bundle = provider.fetch_meeting(CIK)
    assert provider.check_additional_filings(bundle.meeting_id) == []  # 파서 전: agendas 없음

    provider.bundles[bundle.meeting_id] = bundle.model_copy(update={"agendas": MEETING.agendas})
    (event,) = provider.build_events(bundle.meeting_id)  # 가짜 8-K 본문은 무관 → 빠짐
    assert event.filing_type == "DEFA14A"
    assert event.summary.endswith(CONSERVATIVE_REASON)
    expected = [a.agenda_id for a in MEETING.agendas]
    assert provider.check_additional_filings(bundle.meeting_id) == expected
