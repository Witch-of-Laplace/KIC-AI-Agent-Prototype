"""#187 투표 지시 CSV: 결정 시각·담당자·내부 처리 기한(담당자 입력) 열, 기존 열 순서 유지."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command

from kic_proxy_agent.engine.approval import (
    CSV_COLUMNS,
    ApprovalError,
    render_vote_instruction_csv,
    validate_internal_deadline,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import HumanAction, HumanDecision
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


@pytest.fixture
def approved(tmp_path: Path) -> dict:
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "t187"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "g"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=a,
            reviewer="김영건",
            action=HumanAction.APPROVE,
            rationale="원문 확인 후 동의",
            decided_at=f"2026-12-10T09:0{i}:00+00:00",
        ).model_dump()
        for i, a in enumerate(sorted(state["agenda_results"]))
    ]
    return graph.invoke(Command(resume=decisions), config=cfg)


def _rows(text: str) -> list[dict]:
    return list(csv.DictReader(io.StringIO(text)))


def test_new_columns_are_appended_after_existing_ones() -> None:
    assert CSV_COLUMNS[-3:] == ["decided_at", "internal_deadline", "second_reviewer"]
    assert CSV_COLUMNS.index("agenda_type") < CSV_COLUMNS.index("decided_at")
    assert "reviewer" in CSV_COLUMNS


def test_decided_at_and_deadline_filled_from_decisions_and_input(approved: dict) -> None:
    text = render_vote_instruction_csv(
        approved["deliverable"],
        decisions=approved["human_decisions"],
        internal_deadline="2026-12-15",
    )
    rows = _rows(text)
    assert rows and {r["reviewer"] for r in rows} == {"김영건"}
    by_agenda = {r["agenda_id"]: r for r in rows}
    for aid, dec in approved["human_decisions"].items():
        assert by_agenda[aid]["decided_at"] == dec.decided_at
    assert {r["internal_deadline"] for r in rows} == {"2026-12-15"}


def test_columns_stay_blank_without_inputs(approved: dict) -> None:
    rows = _rows(render_vote_instruction_csv(approved["deliverable"]))
    assert all(r["decided_at"] == "" and r["internal_deadline"] == "" for r in rows)


@pytest.mark.parametrize(
    ("raw", "expected"), [(None, None), ("  ", None), ("2026-12-15", "2026-12-15")]
)
def test_validate_internal_deadline(raw, expected) -> None:
    assert validate_internal_deadline(raw) == expected


@pytest.mark.parametrize("bad", ["12/15", "=HYPERLINK(1)", "2026-13-01"])
def test_invalid_deadline_rejected(bad: str) -> None:
    with pytest.raises(ApprovalError):
        validate_internal_deadline(bad)
