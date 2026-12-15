"""Block 12 승인 사유 검증 + Block 13 결재 요약 MD·투표 지시 CSV (이슈 #25)."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.engine import approval as ap
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, VoteChoice
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

ROOT = Path(__file__).resolve().parents[1]
F, A = VoteChoice.FOR, VoteChoice.AGAINST
VOTES = {"AG-01": F, "AG-02": A, "AG-03": F, "AG-04": VoteChoice.ABSTAIN}


@pytest.mark.parametrize("reason", ["", "   ", "\n\t", "짧음"])
def test_approval_without_reason_rejected(reason: str) -> None:
    with pytest.raises(ap.ApprovalError):
        ap.validate_approval(HumanAction.APPROVE, reason)
    with pytest.raises(ap.ApprovalError):
        ap.validate_approval("override", reason)


def test_approval_with_reason_ok() -> None:
    assert ap.validate_approval("approve", "  원문 2곳 확인  ") == "원문 2곳 확인"
    # 재조사 지시는 승인이 아니므로 사유 없이도 허용
    assert ap.validate_approval(HumanAction.REQUEST_REINVESTIGATION, "") == ""


def _graph(tmp_path: Path):
    return build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
    )


@pytest.fixture
def approved_acorp(tmp_path: Path) -> dict:
    graph = _graph(tmp_path)
    cfg = {"configurable": {"thread_id": "test-approval-outputs"}}
    graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=aid,
            reviewer="담당자",
            action=HumanAction.OVERRIDE,
            final_vote=vote,
            rationale=ap.validate_approval(HumanAction.OVERRIDE, f"{aid} 원문 확인 완료"),
        ).model_dump()
        for aid, vote in VOTES.items()
    ]
    return graph.invoke(Command(resume=decisions), config=cfg)


def test_summary_md_has_each_agenda_and_source_location(approved_acorp: dict) -> None:
    state = approved_acorp
    meeting = state["meeting"]
    md = state["deliverable"].executive_summary_md
    # 그래프 Block 13 산출물이 렌더 함수와 동일해야 한다 (중복 구현 없음)
    args = (meeting, state["agenda_results"], state["human_decisions"])
    kw = {"synthesis": state["synthesis"], "rules_version": RuleEngine().rules_version}
    assert md == ap.render_meeting_summary_md(*args, **kw)
    assert "원문 위치" in md
    for agenda in meeting.agendas:
        assert f"`{agenda.agenda_id}`" in md
        assert f"{agenda.agenda_id} 원문 확인 완료" in md
        for ev in state["agenda_results"][agenda.agenda_id].evidences:
            # 가상 샘플은 SEC 주소가 없어 링크 없이 위치만 적는다 (실제 공시는 test_sample_source_links)
            assert f"{ev.doc_id} · {ev.section} · p.{ev.page}" in md


LEGACY_COLUMNS = [
    "meeting_id",
    "company_name",
    "ticker",
    "meeting_date",
    "proposal_number",
    "agenda_title",
    "mock_agency_rec",
    "differs_from_agency",
    "final_vote",
    "engagement_flag",
    "final_tier",
    "reviewer",
    "rationale",
    "evidence_ids",
    "rule_ids",
    "rules_version",
]


def _read(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text, newline="")))


def test_vote_instruction_csv_one_row_per_agenda(approved_acorp: dict) -> None:
    deliverable, meeting = approved_acorp["deliverable"], approved_acorp["meeting"]
    rows = _read(ap.render_vote_instruction_csv(deliverable))
    # 기존 컬럼 이름·순서 유지, 새 컬럼은 끝에 추가만
    assert list(rows[0].keys()) == [
        *LEGACY_COLUMNS,
        "agenda_id",
        "agenda_type",
        "decided_at",
        "internal_deadline",
        "second_reviewer",
    ]
    assert [r["agenda_id"] for r in rows] == [a.agenda_id for a in meeting.agendas]
    doc_ids = {d.doc_id for d in meeting.documents}
    for r in rows:
        assert r["final_vote"] == VOTES[r["agenda_id"]].value
        assert r["rationale"] == f"{r['agenda_id']} 원문 확인 완료"
        assert set(filter(None, r["evidence_ids"].split(";"))) <= doc_ids


TRICKY = ['보수, "성과" 확인\n둘째 줄', '=HYPERLINK("x")', "+1", "-2", "@SUM(A1)", "\tTAB"]


def test_csv_values_round_trip_and_formula_guard(approved_acorp: dict, tmp_path: Path) -> None:
    deliverable = approved_acorp["deliverable"]
    base = deliverable.voting_instructions[0]
    rows = [base.model_copy(update={"rationale": t}) for t in TRICKY]
    tricky = deliverable.model_copy(update={"voting_instructions": rows})
    read = [r["rationale"] for r in _read(ap.render_vote_instruction_csv(tricky))]
    assert read == [TRICKY[0]] + ["'" + t for t in TRICKY[1:]]

    import importlib.util

    spec = importlib.util.spec_from_file_location("run_demo", ROOT / "scripts" / "run_demo.py")
    run_demo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(run_demo)
    _, csv_path = run_demo._write_deliverable(tmp_path, tricky)
    raw = csv_path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw
    assert _read(raw.decode("utf-8-sig"))[0]["rationale"] == TRICKY[0]


def test_md_detail_reason_multiline_escaped(approved_acorp: dict) -> None:
    s = approved_acorp
    decs = dict(s["human_decisions"])
    decs["AG-01"] = decs["AG-01"].model_copy(update={"rationale": "첫 줄\n- 가짜 항목 | 파이프"})
    md = ap.render_meeting_summary_md(s["meeting"], s["agenda_results"], decs)
    assert "사유: 첫 줄 - 가짜 항목 \\| 파이프" in md
    assert "\n- 가짜 항목" not in md


def test_streamlit_approval_button_needs_reason(tmp_path: Path) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    graph = _graph(tmp_path)
    cfg = {"configurable": {"thread_id": "test-ui"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "테스트"}, config=cfg)

    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=30)
    for k, v in {"graph": graph, "thread_cfg": cfg, "session_seq": 1, "state": state}.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception
    agenda = f"AG-01@{state['meeting'].meeting_id}:test-ui"  # 위젯 키 = 안건@주총:thread (#34)
    approve_btn, reason_box = f"approve_{agenda}", f"rat_{agenda}"
    assert at.button(approve_btn).disabled
    at.text_area(reason_box).input("원문 확인 후 승인").run()
    assert not at.button(approve_btn).disabled


def test_holding_weight_zero_is_shown_as_unknown() -> None:
    """0bps는 스키마 기본값(13F 미연결)과 구분되지 않아 숫자로 단정하지 않는다 (#34 실기업 캐시)."""
    assert ap.format_holding_weight(24.5) == "24.5bps"
    assert "미확인" in ap.format_holding_weight(0.0)
