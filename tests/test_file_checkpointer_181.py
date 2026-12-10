"""#181 파일 체크포인터: 재시작 후 같은 thread에서 이어서 승인, 여러 세션 동시 사용."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from langgraph.types import Command

from kic_proxy_agent.db import make_checkpointer
from kic_proxy_agent.db.file_checkpointer import FileCheckpointSaver
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def _graph(memory, saver):
    return build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=memory,
        checkpointer=saver,
    )


def _cfg(tid: str) -> dict:
    return {"configurable": {"thread_id": tid}}


def test_make_checkpointer_with_path_and_no_database_is_file(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert isinstance(make_checkpointer(path=tmp_path / "ck.pkl"), FileCheckpointSaver)
    assert not isinstance(make_checkpointer(), FileCheckpointSaver)  # 경로 없으면 기존 MemorySaver


def test_resume_from_file_checkpoint_after_restart(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ck, cfg = tmp_path / "ck.pkl", _cfg("meeting:acorp:1")
    graph1 = _graph(LocalJsonMemoryStore(base_dir=tmp_path / "m"), make_checkpointer(path=ck))
    graph1.invoke({"meeting_ref": "acorp", "user_goal": "g"}, config=cfg)
    del graph1  # 프로세스 종료 흉내

    graph2 = _graph(LocalJsonMemoryStore(base_dir=tmp_path / "m"), make_checkpointer(path=ck))
    snapshot = graph2.get_state(cfg)
    assert snapshot.next == ("human_approval",)
    pending = snapshot.tasks[0].interrupts[0].value["pending_agendas"]
    decisions = [
        HumanDecision(
            agenda_id=a["agenda_id"],
            reviewer="스튜어드십 담당자",
            action=HumanAction.APPROVE,
            rationale="재개 후 승인",
        ).model_dump()
        for a in pending
    ]
    final = graph2.invoke(Command(resume=decisions), config=cfg)
    assert graph2.get_state(cfg).next == ()
    assert len(final["deliverable"].voting_instructions) == len(pending)


def test_file_saver_survives_concurrent_threads(tmp_path: Path) -> None:
    """여러 세션이 세이버 하나를 같이 써도 저장 중 dict 변경 오류가 나지 않는다."""
    saver = FileCheckpointSaver(tmp_path / "ck.pkl")  # CI의 DATABASE_URL과 무관하게 파일 세이버

    def run(i: int):
        graph = _graph(LocalJsonMemoryStore(base_dir=tmp_path / f"m{i}"), saver)
        return graph.invoke({"meeting_ref": "acorp", "user_goal": "g"}, config=_cfg(f"t{i}"))

    with ThreadPoolExecutor(4) as pool:
        states = list(pool.map(run, range(4)))
    assert all(s["agenda_results"] for s in states)
    reloaded = FileCheckpointSaver(tmp_path / "ck.pkl")
    assert {f"t{i}" for i in range(4)} <= set(reloaded.storage)
