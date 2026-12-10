"""체크포인트 역직렬화 허용 목록: schemas 모델은 경고 없이, 목록 밖 타입은 막는다."""

from __future__ import annotations

import logging
from pathlib import Path

from langgraph.types import Command
from pydantic import BaseModel

from kic_proxy_agent.db import make_checkpointer
from kic_proxy_agent.db.file_checkpointer import checkpoint_serde
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision, Tier
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


class NotAllowed(BaseModel):  # schemas 밖의 임의 모델
    x: int = 1


def test_schema_types_round_trip_without_warning(monkeypatch, tmp_path: Path, caplog) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    ck, cfg = tmp_path / "ck.pkl", {"configurable": {"thread_id": "t"}}
    g1 = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m"),
        checkpointer=make_checkpointer(path=ck),
    )
    state = g1.invoke({"meeting_ref": "acorp", "user_goal": "g"}, config=cfg)
    caplog.set_level(logging.WARNING)
    g2 = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m"),
        checkpointer=make_checkpointer(path=ck),
    )
    decisions = [
        HumanDecision(
            agenda_id=a, reviewer="r", action=HumanAction.APPROVE, rationale="원문 확인 동의"
        ).model_dump()
        for a in state["agenda_results"]
    ]
    final = g2.invoke(Command(resume=decisions), config=cfg)
    assert final["deliverable"] is not None
    assert isinstance(next(iter(final["agenda_results"].values())).final_tier, Tier)
    assert not [r for r in caplog.records if "unregistered" in r.getMessage()]


def test_allowlist_names_schema_types() -> None:
    """경고는 프로세스에 한 번만 나므로 목록을 직접 확인한다 (앞 테스트가 이미 경고를 냈어도)."""
    allowed = checkpoint_serde()._allowed_msgpack_modules
    for name in ("Tier", "MeetingBundle", "AgendaAnalysisResult", "HumanDecision", "VoteChoice"):
        assert ("kic_proxy_agent.schemas", name) in allowed


def test_unlisted_type_is_not_rebuilt() -> None:
    serde = checkpoint_serde()
    blob = serde.dumps_typed({"x": NotAllowed(x=3)})
    restored = serde.loads_typed(blob)["x"]
    assert not isinstance(restored, NotAllowed)
