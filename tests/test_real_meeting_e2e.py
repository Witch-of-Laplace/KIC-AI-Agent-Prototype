"""이슈 #30: 합성 DEF 14A → EdgarSecProvider → 블록 1~13 → 승인 산출물 (네트워크·실제 LLM 없음).

기존 합성 fixture(def14a_directors·sct_full·proposals)와 FakeTransport만 쓴다.
한 번은 FakeTransport로 받아 캐시에 남기고, 다시 --offline(캐시만)으로 같은 결과가 나오는지 본다.
"""

from __future__ import annotations

import csv
import io
import sys
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.edgar_client import EdgarError, HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_BASE
from kic_proxy_agent.ingest.security_map import COMPANY_TICKERS_URL
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import PrecedentStatus, Tier
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.edgar_fakes import FakeTransport
from tests.test_agenda_builder import DEF14A_URL, HTML
from tests.test_edgar_filings import CIK, _routes

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_real_meeting as rrm

SUB_URL = f"{SUBMISSIONS_BASE}CIK{int(CIK):010d}.json"


def _fake(body: str = HTML) -> FakeTransport:
    routes = _routes(CIK, "TEST CORP")
    routes[DEF14A_URL] = [HttpResponse(200, body.encode())]
    routes[COMPANY_TICKERS_URL] = [
        HttpResponse(200, b'{"0": {"cik_str": 1234567, "ticker": "TES", "title": "TEST CORP"}}')
    ]
    return FakeTransport(routes)


@pytest.fixture
def online_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Dokseo Team dokseo@school.ac.kr")
    transport = _fake()
    return rrm.make_client(tmp_path / "edgar", offline=False, transport=transport), transport


def _run(client, tmp_path: Path, **kw) -> rrm.RunResult:
    return rrm.run_meeting(
        EdgarSecProvider(client),
        rrm.resolve_cik(client, cik=None, ticker="tes"),
        out_dir=tmp_path / "out",
        memory_dir=tmp_path / "mem",
        **kw,
    )


def test_end_to_end_writes_outputs_with_cited_doc_ids_and_pre_tier(online_client, tmp_path):
    client, _ = online_client
    res = _run(client, tmp_path, auto_approve_demo=True)
    bundle, deliv = res.bundle, res.deliverable

    assert deliv is not None and [p.name for p in res.written] == [
        f"{bundle.meeting_id}_summary.md",
        f"{bundle.meeting_id}_voting_instructions.csv",
    ]
    assert all(p.exists() and p.stat().st_size for p in res.written)
    rows = list(csv.DictReader(io.StringIO(res.written[1].read_text(encoding="utf-8-sig"))))
    assert [r["agenda_id"] for r in rows] == [a.agenda_id for a in bundle.agendas]

    # 인용 없는 주장 불가 + 모든 초안 인용은 bundle documents 안의 doc_id
    doc_ids = {d.doc_id for d in bundle.documents}
    results = res.state["agenda_results"]
    assert set(results) == {a.agenda_id for a in bundle.agendas}
    for r in results.values():
        for draft in [r.selected_draft, *r.draft_samples]:
            for claim in draft.claims:
                assert claim.evidence_ids, claim
                assert set(claim.evidence_ids) <= doc_ids, (r.agenda.agenda_id, claim)
        assert {e.doc_id for e in r.evidences} <= doc_ids

    # 사전 Tier는 같은 bundle·게이트로 RuleEngine을 다시 돌린 결과와 같다.
    # 확정 Tier는 조사 결과로 다시 정하므로 내려갈 수 있고, 내려가면 그 사유를 남긴다 (#150)
    gate, engine = run_quality_gate(bundle), RuleEngine()
    for r in results.values():
        expected = engine.evaluate_pre_tier(bundle, r.agenda, gate)
        assert r.pre_tier.pre_tier == expected.pre_tier
        assert r.pre_tier.triggered_rule_ids == expected.triggered_rule_ids
        if int(r.final_tier) > int(r.pre_tier.pre_tier):
            assert any("하향" in x for x in r.tier_escalation_reasons), r.agenda.agenda_id
    by_pn = {r.agenda.proposal_number: r for r in results.values()}
    assert {"L1-DIR-02", "L1-DIR-03"} <= set(by_pn["1B"].pre_tier.triggered_rule_ids)
    assert by_pn["6"].pre_tier.pre_tier <= Tier.TIER_2  # 주주제안 최소 Tier 2

    # 데모 승인: 사유는 '데모 사유', 선례는 확정되지 않고 제외로만 남는다
    assert all(r["rationale"].startswith("데모 사유") for r in rows)
    assert deliv.saved_precedent_ids == [] and deliv.candidate_precedent_ids == []
    assert len(deliv.excluded_precedent_ids) == len(bundle.agendas)
    precs = LocalJsonMemoryStore(base_dir=tmp_path / "mem")._load_precedents()
    assert len(precs) == len(bundle.agendas)
    assert all(p.status is PrecedentStatus.EXCLUDED for p in precs)


def test_offline_replay_uses_cache_only(online_client, tmp_path):
    client, _ = online_client
    online = _run(client, tmp_path / "a", auto_approve_demo=True)

    offline_client = rrm.make_client(tmp_path / "edgar", offline=True)
    offline = _run(offline_client, tmp_path / "b", auto_approve_demo=True)
    assert offline_client.network_calls == 1  # submissions만 전송 경로(캐시 재생)로 읽음
    assert offline.bundle.documents == online.bundle.documents
    assert offline.bundle.agendas == online.bundle.agendas
    assert offline.written[1].read_bytes() != b""

    with pytest.raises(EdgarError, match="오프라인 모드"):
        rrm.make_client(tmp_path / "empty", offline=True).get(SUB_URL, use_cache=False)

    # CLI: 같은 캐시로 --offline 실행은 산출물을 쓰고, 빈 캐시는 코드 2로 멈춘다
    common = ["--offline", "--auto-approve-demo", "--out-dir", str(tmp_path / "cli")]
    assert rrm.main(["--cik", CIK, "--cache-dir", str(tmp_path / "edgar"), *common]) == 0
    assert len(list((tmp_path / "cli").glob("*_voting_instructions.csv"))) == 1
    assert rrm.main(["--ticker", "TES", "--cache-dir", str(tmp_path / "empty"), *common]) == 2


def test_without_auto_approve_stops_at_approval_and_writes_no_deliverable(online_client, tmp_path):
    client, _ = online_client
    res = _run(client, tmp_path)
    assert res.deliverable is None
    assert [p.name for p in res.written] == [f"{res.bundle.meeting_id}_pending.json"]
    assert '"human_approval"' in res.written[0].read_text(encoding="utf-8")


class _BrokenLLM(MockAgentLLMClient):
    """Planner 단계에서 예외를 내는 Mock (그래프 내부 실패 재현용)."""

    def plan_investigation(self, *args, **kwargs):
        raise RuntimeError("planner down")

    def draft_votes(self, *args, **kwargs):
        raise RuntimeError("drafter down")


def test_graph_exception_becomes_meeting_run_error(online_client, tmp_path):
    """그래프 내부 예외는 traceback으로 죽지 않고 회사 단위 실패(MeetingRunError)가 된다."""
    client, _ = online_client
    with pytest.raises(rrm.MeetingRunError, match="그래프 실행 실패"):
        _run(client, tmp_path, llm=_BrokenLLM())


def test_missing_meeting_date_stops_before_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Dokseo Team dokseo@school.ac.kr")
    body = HTML.replace("will be held on May 14, 2026", "will be held as announced")
    client = rrm.make_client(tmp_path / "edgar", offline=False, transport=_fake(body))
    with pytest.raises(rrm.MeetingRunError, match="#53"):
        _run(client, tmp_path, auto_approve_demo=True)


def test_graph_block13_with_empty_meeting_date(tmp_path, monkeypatch):
    """스크립트의 #53 사전 차단 없이 빈 meeting_date bundle을 넣어도 Block 13이 끝난다 (연도 0)."""
    monkeypatch.setenv("SEC_USER_AGENT", "Dokseo Team dokseo@school.ac.kr")
    client = rrm.make_client(tmp_path / "edgar", offline=False, transport=_fake())
    provider = EdgarSecProvider(client)
    bundle = provider.fetch_meeting(CIK).model_copy(update={"meeting_date": ""})
    graph = build_meeting_graph(
        sec_provider=rrm._FetchedProvider(provider, bundle),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "mem"),
    )
    cfg = {"configurable": {"thread_id": "t53"}}
    state = graph.invoke({"meeting_ref": CIK}, config=cfg)
    final = graph.invoke(Command(resume=rrm.demo_decisions(state)), config=cfg)
    assert final["deliverable"].voting_instructions
