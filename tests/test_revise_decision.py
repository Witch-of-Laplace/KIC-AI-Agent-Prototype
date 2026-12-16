"""저장된 분석을 이어받아 승인하고, 끝난 주총의 결정을 고친다 (LLM 재호출 없음)."""

from __future__ import annotations

from pathlib import Path

import pytest
from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer
from kic_proxy_agent.db.runs import (
    LocalJsonRunStore,
    RunRecord,
    adopt_saved_state,
    inbox,
    resume_state,
    revise_decision,
    run_config,
    start_run,
)
from kic_proxy_agent.engine.history import decided_agendas
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, LessonMemory, VoteChoice
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


class _NoCallLLM:
    def __getattr__(self, name):
        if name in ("max_retries", "supports_routine_tier3_auditor"):
            return 0
        raise AssertionError(f"LLM을 부르면 안 된다: {name}")


def _graph(memory, saver, llm):
    return build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=llm,
        memory=memory,
        checkpointer=saver,
    )


def _dec(aid: str, **kw) -> HumanDecision:
    base = {"reviewer": "김영건", "action": HumanAction.APPROVE, "rationale": "원문 확인 후 동의"}
    return HumanDecision(agenda_id=aid, **{**base, **kw})


@pytest.fixture
def adopted(tmp_path: Path):
    """다른 저장소에서 분석한 상태를 빈 저장소로 이어받는다."""
    src = _graph(
        LocalJsonMemoryStore(base_dir=tmp_path / "src"),
        make_checkpointer(path=tmp_path / "src.pkl"),
        MockAgentLLMClient(),
    )
    src_runs = LocalJsonRunStore(base_dir=tmp_path / "src_runs")
    _, saved = start_run(src, src_runs, meeting_ref="acorp", user_goal="g")

    memory = LocalJsonMemoryStore(base_dir=tmp_path / "mem")
    graph = _graph(memory, make_checkpointer(path=tmp_path / "ck.pkl"), _NoCallLLM())
    runs = LocalJsonRunStore(base_dir=tmp_path / "runs")
    record, state = adopt_saved_state(
        graph, runs, saved, meeting_ref="ALPT", source="saved", llm="real"
    )
    return graph, runs, memory, record, state


def _approve_all(graph, record, state, **overrides):
    for aid in list(state["agenda_results"]):
        dec = overrides.get(aid) or _dec(aid)
        state = graph.invoke(
            Command(resume=[dec.model_dump()]), config=run_config(record.thread_id)
        )
    return state


def test_adopted_state_waits_for_approval_and_finishes(adopted) -> None:
    graph, runs, _, record, state = adopted
    assert graph.get_state(run_config(record.thread_id)).next == ("human_approval",)
    assert record.agenda_total == len(state["agenda_results"]) and record.decided == 0
    assert runs.get_run(record.thread_id).source == "saved"
    state = _approve_all(graph, record, state)
    assert state["deliverable"] and record.with_state(state).finished


def test_adopt_rejects_state_waiting_for_question(adopted, tmp_path: Path) -> None:
    graph, runs, _, _, state = adopted
    with pytest.raises(ValueError):
        adopt_saved_state(graph, runs, {"meeting": state["meeting"]}, meeting_ref="X")


def test_revise_finished_decision_keeps_others_and_history(adopted) -> None:
    graph, _, memory, record, state = adopted
    state = _approve_all(graph, record, state)
    aid = min(state["agenda_results"])
    others = {k: v for k, v in state["human_decisions"].items() if k != aid}
    old_vote = state["agenda_results"][aid].selected_draft.recommended_vote
    new_vote = VoteChoice.AGAINST if old_vote == VoteChoice.FOR else VoteChoice.FOR
    new = _dec(
        aid,
        reviewer="박승호",
        action=HumanAction.OVERRIDE,
        final_vote=new_vote,
        rationale="추가 확인 뒤 변경",
    )
    state = revise_decision(graph, memory, record, new)
    assert state["deliverable"]
    assert {k: v for k, v in state["human_decisions"].items() if k != aid} == others
    row = next(r for r in state["deliverable"].voting_instructions if r.agenda_id == aid)
    assert row.final_vote == new_vote and row.reviewer == "박승호"
    # 앞 결정은 감사 로그에 남고, 이력은 지금 결정과 변경 횟수를 보여 준다
    item = next(
        d for d in decided_agendas(record, state, memory.list_audit_logs()) if d.agenda_id == aid
    )
    assert item.decision.reviewer == "박승호" and item.saved_at
    assert [p["reviewer"] for p in item.previous] == ["김영건"]
    assert resume_state(graph, record)["deliverable"]  # 다시 열어도 끝난 상태


def test_revising_back_to_draft_unconfirms_override_lesson(adopted) -> None:
    graph, _, memory, record, state = adopted
    aid = min(state["agenda_results"])
    agenda = state["agenda_results"][aid].agenda
    old_vote = state["agenda_results"][aid].selected_draft.recommended_vote
    flip = VoteChoice.AGAINST if old_vote == VoteChoice.FOR else VoteChoice.FOR
    _approve_all(
        graph, record, state, **{aid: _dec(aid, action=HumanAction.OVERRIDE, final_vote=flip)}
    )
    lid = f"LES-OVR-{state['meeting'].ticker}-{aid}"

    def confirmed() -> set[str]:
        return {x.lesson_id for x in memory.query_lessons(agenda.agenda_type, only_confirmed=True)}

    assert lid in confirmed()
    revise_decision(graph, memory, record, _dec(aid, rationale="초안대로 되돌림"))
    assert lid not in confirmed()


def test_revise_rejects_reinvestigation_and_unfinished(adopted) -> None:
    graph, _, memory, record, state = adopted
    aid = min(state["agenda_results"])
    with pytest.raises(ValueError):  # 아직 승인 중인 주총은 원래 저장 경로를 쓴다
        revise_decision(graph, memory, record, _dec(aid))
    _approve_all(graph, record, state)
    with pytest.raises(ValueError):
        revise_decision(
            graph, memory, record, _dec(aid, action=HumanAction.REQUEST_REINVESTIGATION)
        )


def test_failed_revision_restores_finished_state_and_can_retry(adopted, monkeypatch) -> None:
    graph, _, memory, record, state = adopted
    state = _approve_all(graph, record, state)
    aid = min(state["agenda_results"])
    new = _dec(aid, rationale="고친 사유입니다")

    def broken(_):
        raise OSError("디스크 가득 참")

    with monkeypatch.context() as m:
        m.setattr(type(memory), "save_precedent", lambda self, p: broken(p))
        with pytest.raises(OSError):
            revise_decision(graph, memory, record, new)
    after = resume_state(graph, record)
    assert after["deliverable"] == state["deliverable"]
    assert after["human_decisions"] == state["human_decisions"]
    assert revise_decision(graph, memory, record, new)["human_decisions"][aid] == new


def test_lowering_tier1_decision_still_needs_second_approver(adopted, monkeypatch) -> None:
    graph, _, memory, record, state = adopted
    monkeypatch.setenv("KIC_DUAL_APPROVAL", "1")
    aid = next(a for a, r in state["agenda_results"].items() if int(r.final_tier) == 3)
    first = _dec(aid, action=HumanAction.OVERRIDE, final_tier=1, second_reviewer="박승호")
    _approve_all(graph, record, state, **{aid: first})
    with pytest.raises(ValueError, match="2차 승인자"):
        revise_decision(graph, memory, record, _dec(aid, final_tier=3))
    out = revise_decision(graph, memory, record, _dec(aid, final_tier=3, second_reviewer="박승호"))
    assert out["human_decisions"][aid].second_reviewer == "박승호"


def test_unchecking_lesson_unconfirms_only_this_meetings_lesson(adopted) -> None:
    graph, _, memory, record, state = adopted
    aid = min(state["agenda_results"])
    kind = state["agenda_results"][aid].agenda.agenda_type
    for lid, done in (("LES-mine", False), ("LES-other-meeting", True)):
        memory.save_lesson(
            LessonMemory(
                lesson_id=lid,
                agenda_type=kind,
                trigger="auditor_failure",
                lesson_text="각주 확인",
                confirmed_by_human=done,
            )
        )
    graph.update_state(
        run_config(record.thread_id),
        {"meeting_lesson_ids_by_agenda": {aid: ["LES-mine", "LES-other-meeting"]}},
        as_node="synthesis",
    )
    graph.invoke(None, config=run_config(record.thread_id))
    _approve_all(graph, record, state, **{aid: _dec(aid, confirm_lessons=True)})

    def confirmed() -> set[str]:
        return {x.lesson_id for x in memory.query_lessons(kind, only_confirmed=True)}

    assert {"LES-mine", "LES-other-meeting"} <= confirmed()
    revise_decision(graph, memory, record, _dec(aid, rationale="교훈 반영을 취소함"))
    assert "LES-mine" not in confirmed() and "LES-other-meeting" in confirmed()


def test_inbox_keeps_two_meetings_of_one_company() -> None:
    def run(seq, **kw):
        return RunRecord(thread_id=f"t{seq}", meeting_ref="AMZN", run_seq=seq, **kw)

    annual = run(1, meeting_id="M-2026", agenda_total=3)
    special = run(2, meeting_id="M-2026-special", agenda_total=1)
    failed = run(3, error="시간 초과")
    assert {r.thread_id for r in inbox([failed, special, annual])} == {"t1", "t2"}
    assert [r.thread_id for r in inbox([failed])] == ["t3"]
