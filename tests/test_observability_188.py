"""관측 (#188): 실행 기록에 LLM 호출 수·토큰·비용·걸린 시간·재계획 횟수를 남긴다."""

from __future__ import annotations

from pathlib import Path

from kic_proxy_agent.db import make_checkpointer
from kic_proxy_agent.db.runs import LocalJsonRunStore, RunRecord, start_run, usage_totals
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.metering import LLMMeter
from kic_proxy_agent.llm.runtime import CostTracker
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


class _Fake:
    """역할 호출마다 CostTracker에 API 호출 2건(초안 표본 등)을 남기는 가짜 client."""

    max_retries = 3

    def __init__(self) -> None:
        self.cost_tracker = CostTracker(pricing={"m": (1.0, 2.0)}, usd_to_krw=1000)

    def draft_votes(self, *a, **k):
        for _ in range(2):
            self.cost_tracker.record("drafter", "anthropic", "m", "draft", 1000, 500)
        return "ok"


def test_meter_counts_calls_and_tracker_delta() -> None:
    inner = _Fake()
    inner.cost_tracker.record("x", "anthropic", "m", "old", 10, 10)  # 이전 실행 기록은 빼고 센다
    meter = LLMMeter(inner)
    assert meter.max_retries == 3  # 그래프가 읽는 속성은 그대로 넘긴다
    mark = meter.mark()
    assert meter.draft_votes() == "ok"
    u = meter.usage(since=mark)
    assert u["llm_calls"] == 1 and u["api_calls"] == 2
    assert u["input_tokens"] == 2000 and u["output_tokens"] == 1000
    assert u["cost_usd"] == round(2 * (1000 * 1.0 + 500 * 2.0) / 1e6, 8)
    assert u["cost_krw"] == round(u["cost_usd"] * 1000, 4)
    assert meter.usage(since=meter.mark())["llm_calls"] == 0  # 다음 실행은 0부터


def test_meter_on_mock_has_calls_but_no_tokens() -> None:
    meter = LLMMeter(MockAgentLLMClient())
    u = meter.usage(since=meter.mark())
    assert u == {
        "llm_calls": 0,
        "api_calls": None,
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "cost_krw": None,
    }


def test_start_run_records_usage_time_and_replans(tmp_path: Path) -> None:
    meter = LLMMeter(MockAgentLLMClient())
    graph = build_meeting_graph(
        sec_provider=SampleSecProvider(),
        rule_engine=RuleEngine(),
        llm=meter,
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "memory"),
        checkpointer=make_checkpointer(path=tmp_path / "ck.pkl"),
    )
    runs = LocalJsonRunStore(base_dir=tmp_path)
    record, state = start_run(graph, runs, meeting_ref="acorp", user_goal="g", meter=meter)
    assert record.llm_calls and record.llm_calls >= len(state["agenda_results"])
    assert record.elapsed_s is not None and record.elapsed_s >= 0
    assert record.replans == sum(r.replan_count for r in state["agenda_results"].values())
    saved = runs.get_run(record.thread_id)
    assert saved.llm_calls == record.llm_calls and saved.replans == record.replans
    # 두 번째 실행은 같은 meter를 써도 자기 호출만 센다
    record2, _ = start_run(graph, runs, meeting_ref="acorp", user_goal="g", meter=meter)
    assert record2.llm_calls == record.llm_calls


def test_old_run_records_load_without_usage() -> None:
    old = RunRecord.model_validate({"thread_id": "t", "meeting_ref": "m", "run_seq": 1})
    assert old.llm_calls is None and old.elapsed_s is None and old.replans is None


def test_usage_totals_skip_unknown() -> None:
    runs = [
        RunRecord(
            thread_id="a",
            meeting_ref="a",
            run_seq=1,
            llm_calls=10,
            input_tokens=100,
            output_tokens=50,
            cost_krw=12.5,
            elapsed_s=3.0,
            replans=1,
        ),
        RunRecord(thread_id="b", meeting_ref="b", run_seq=1, llm_calls=4, elapsed_s=1.0, replans=0),
        RunRecord(thread_id="c", meeting_ref="c", run_seq=1),  # #188 이전 기록
    ]
    t = usage_totals(runs)
    assert t == {
        "runs": 2,
        "llm_calls": 14,
        "tokens": 150,
        "cost_krw": 12.5,
        "elapsed_s": 4.0,
        "replans": 1,
    }


def test_inbox_shows_usage_per_run_and_totals(monkeypatch, tmp_path: Path) -> None:
    import pytest

    testing = pytest.importorskip("streamlit.testing.v1")
    app = Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py"
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))
    at = testing.AppTest.from_file(str(app), default_timeout=60)
    at.run()
    at.sidebar.button[0].click().run()  # A사 분석 (Mock)
    at.button(key="back_to_inbox").click().run()
    assert not at.exception
    captions = [c.value for c in at.caption]
    assert any(c.startswith("LLM 사용 합계 (기록이 있는 실행 1건): 호출 ") for c in captions)
    row = next(c for c in captions if c.startswith("LLM ") and "회" in c and "합계" not in c)
    assert "토큰" not in row and "₩" not in row  # Mock은 토큰·비용을 만들지 않는다
