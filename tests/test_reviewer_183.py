"""#183 담당자 선택: 고른 이름이 결정·감사 로그·투표 지시 CSV에 남는다."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest

from kic_proxy_agent.engine.approval import (
    CSV_COLUMNS,
    DEFAULT_REVIEWER,
    render_vote_instruction_csv,
    reviewer_options,
)

APP = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")


def test_reviewer_options_parse_env() -> None:
    assert reviewer_options(None) == [DEFAULT_REVIEWER]
    assert reviewer_options(" , ") == [DEFAULT_REVIEWER]
    assert reviewer_options("김영건, 박승호 ,김영건,  홍  길동") == ["김영건", "박승호", "홍 길동"]


def test_selected_reviewer_reaches_decision_audit_and_csv(monkeypatch) -> None:
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_REVIEWERS", "김영건,박승호")
    at = testing.AppTest.from_file(APP, default_timeout=60)
    at.run()
    next(b for b in at.button if b.label == "주총 분석 시작").click().run()
    next(s for s in at.sidebar.selectbox if s.key == "reviewer").select("박승호").run()
    rationale = next(t for t in at.text_area if t.key.startswith("rat_"))
    rationale.input("원문 위치 확인 후 초안 동의").run()
    wid = rationale.key[len("rat_") :]
    next(b for b in at.button if b.key == f"approve_{wid}").click().run()
    assert not at.exception

    state = at.session_state["state"]
    (decision,) = state["human_decisions"].values()
    assert decision.reviewer == "박승호"
    audit = at.session_state["memory"].list_audit_logs()
    assert audit[-1].detail["reviewer"] == "박승호"


def test_csv_has_reviewer_column() -> None:
    assert "reviewer" in CSV_COLUMNS


def test_reviewer_name_reaches_every_csv_row(tmp_path) -> None:
    """담당자 이름이 결정 → 결재 결과 → 투표 지시 CSV 행까지 그대로 간다."""
    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.types import Command

    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.schemas import HumanAction, HumanDecision
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
    from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path),
        checkpointer=MemorySaver(),
    )
    cfg = {"configurable": {"thread_id": "t183"}}
    state = graph.invoke({"meeting_ref": "acorp", "user_goal": "g"}, config=cfg)
    decisions = [
        HumanDecision(
            agenda_id=a,
            reviewer="박승호",
            action=HumanAction.APPROVE,
            rationale="원문 확인 후 동의",
        ).model_dump()
        for a in state["agenda_results"]
    ]
    final = graph.invoke(Command(resume=decisions), config=cfg)
    rows = list(csv.DictReader(io.StringIO(render_vote_instruction_csv(final["deliverable"]))))
    assert rows and {r["reviewer"] for r in rows} == {"박승호"}


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("No secrets found. Valid paths for a secrets.toml file are: x", "off"),
        ("Error parsing secrets file at x: bad", "broken"),
    ],
)
def test_secrets_errors_are_told_apart(monkeypatch, message, expected) -> None:
    """secrets.toml이 없으면 로그인 끔, 문법 오류면 'broken' → 담당자 None으로 승인 잠금."""
    import importlib.util

    errors = pytest.importorskip("streamlit.errors")  # CI에는 ui extra가 없다
    StreamlitSecretNotFoundError = errors.StreamlitSecretNotFoundError  # noqa: N806

    spec = importlib.util.spec_from_file_location("kic_app_183", APP)
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)

    class Broken:
        def __contains__(self, key):
            raise StreamlitSecretNotFoundError(message)

    monkeypatch.setattr(app.st, "secrets", Broken())
    assert app._auth_config() == expected
