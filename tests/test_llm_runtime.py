"""이슈 #10 1/2: LLM 런타임(비용 집계·디스크 캐시·Langfuse·JSON 펜스 정리) 단위 테스트."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest

from kic_proxy_agent.llm.runtime import (
    CostTracker,
    LangfuseTracer,
    ModelRole,
    RawLLMResponse,
    ResponseCache,
    estimate_cost,
    strip_json_fence,
)


def test_estimate_cost_usd_krw_and_prefix_fallback(caplog: pytest.LogCaptureFixture) -> None:
    usd, krw = estimate_cost("gpt-4o-mini-2024-07-18", 1_000, 500, usd_to_krw=1400.0)
    # 긴 접두어 우선 매칭: gpt-4o가 아닌 gpt-4o-mini 단가가 적용되어야 한다
    assert usd == pytest.approx(0.00045, rel=1e-6) and krw == pytest.approx(0.63, rel=1e-6)
    c_usd, c_krw = estimate_cost("claude-sonnet-20260101", 1_000_000, 0, usd_to_krw=1400.0)
    assert c_usd == pytest.approx(3.0) and c_krw == pytest.approx(4200.0)
    assert estimate_cost("mock", 999, 999) == (0.0, 0.0)
    with caplog.at_level("WARNING"):
        assert estimate_cost("unknown-model-x", 1000, 1000) == (0.0, 0.0)
    assert "미등록 LLM 모델 단가" in caplog.text
    assert strip_json_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_json_fence('  {"a": 1}  ') == '{"a": 1}'


def test_cost_tracker_ignores_empty_env_rate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KIC_USD_KRW_RATE", "   ")
    assert CostTracker().usd_to_krw == 1400.0


def test_response_cache_roundtrip_and_corrupt_recovery(tmp_path: Path) -> None:
    cache = ResponseCache(tmp_path)
    key = cache.make_key("gpt-4o-mini", "sys", "user", 0.0, 256)
    assert cache.get(key) is None
    cache.set(key, RawLLMResponse("hi", "gpt-4o-mini", 10, 5, provider="openai"))
    hit = cache.get(key)
    assert hit is not None and hit.cached is True and hit.text == "hi" and hit.input_tokens == 10
    next(tmp_path.rglob("*.json")).write_text("{broken", encoding="utf-8")
    assert cache.get(key) is None


def test_cost_tracker_aggregates_live_cached_mock_and_threads() -> None:
    tracker = CostTracker(usd_to_krw=1400.0)
    r_live = tracker.record("claude", "anthropic", "claude-sonnet-4-5-20250929", "plan", 1000, 500)
    r_hit = tracker.record(
        "claude", "anthropic", "claude-sonnet-4-5-20250929", "plan", 1000, 500, cached=True
    )
    r_mock = tracker.record("gpt", "mock", "mock", "audit")
    assert r_live.cost_krw > 0 and r_hit.cost_krw == 0.0 and r_mock.cost_krw == 0.0

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda i: tracker.record(
                    ModelRole.MINI.value, "openai", "gpt-4o-mini", f"op-{i}", 100, 50
                ),
                range(8),
            )
        )

    s = tracker.summary()
    assert (s["total_calls"], s["live_calls"], s["cache_hits"], s["mock_calls"]) == (11, 9, 1, 1)
    assert set(s["by_role"]) == {"claude", "gpt", "mini"}


def test_langfuse_tracer_logs_and_degrades_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    assert not LangfuseTracer().enabled

    events: list[dict[str, Any]] = []

    class FakeLangfuse:
        def trace(self, **kw: Any) -> FakeLangfuse:
            events.append({"trace": kw})
            return self

        def generation(self, **kw: Any) -> None:
            events.append({"gen": kw})

    rec = CostTracker(usd_to_krw=1400.0).record("mini", "openai", "gpt-4o-mini", "extract", 50, 20)
    tracer = LangfuseTracer(client=FakeLangfuse())
    assert tracer.enabled
    tracer.log_generation(system="s", user="u", output="o", rec=rec)
    assert events[1]["gen"]["usage"] == {"input": 50, "output": 20}

    class FakeLangfuseV3:
        def start_generation(self, **kw: Any) -> FakeLangfuseV3:
            events.append({"v3_start": kw})
            return self

        def update(self, **kw: Any) -> None:
            events.append({"v3_update": kw})

        def end(self) -> None:
            events.append({"v3_end": True})

    LangfuseTracer(client=FakeLangfuseV3()).log_generation(
        system="s", user="u", output="o", rec=rec
    )
    assert any("v3_update" in e and e["v3_update"]["usage_details"]["input"] == 50 for e in events)
    assert any("v3_end" in e for e in events)

    class Broken:
        def trace(self, **kw: Any) -> Any:
            raise RuntimeError("down")

    LangfuseTracer(client=Broken()).log_generation(system="s", user="u", output="o", rec=rec)
