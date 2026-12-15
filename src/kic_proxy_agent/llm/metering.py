"""실행 하나의 LLM 사용량 (#188).

역할 호출(계획·초안·감사·종합) 수는 직접 세고, 토큰·비용은 감싼 client의 CostTracker
증가분에서 읽는다. CostTracker가 없는 Mock은 토큰·비용을 None(알 수 없음)으로 둔다.
"""

from __future__ import annotations

import threading
from typing import Any

from kic_proxy_agent.llm.client import AgentLLMClient

# 그래프가 부르는 역할 메서드 (Protocol에 적힌 것만 센다)
ROLE_METHODS = frozenset(
    n for n in vars(AgentLLMClient) if not n.startswith("_") and callable(vars(AgentLLMClient)[n])
)

Mark = tuple[int, int]


class LLMMeter:
    """client를 감싸 역할 호출을 센다. 그 밖의 속성(max_retries 등)은 그대로 넘긴다."""

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self._lock = threading.Lock()
        self._calls = 0

    def __getattr__(self, name: str) -> Any:
        if name == "inner":  # copy·pickle이 __init__ 없이 만들 때 무한 재귀 방지
            raise AttributeError(name)
        attr = getattr(self.inner, name)
        if name not in ROLE_METHODS or not callable(attr):
            return attr

        def counted(*args: Any, **kwargs: Any) -> Any:
            with self._lock:
                self._calls += 1
            return attr(*args, **kwargs)

        return counted

    def _tracker(self):
        return getattr(self.inner, "cost_tracker", None)

    def mark(self) -> Mark:
        """지금까지의 호출 수·기록 수. 실행 시작에 찍고 usage(since=...)로 차이를 본다."""
        tracker = self._tracker()
        with self._lock:
            calls = self._calls
        return calls, len(tracker.records()) if tracker is not None else 0

    def usage(self, *, since: Mark = (0, 0)) -> dict[str, Any]:
        with self._lock:
            calls = self._calls - since[0]
        tracker = self._tracker()
        if tracker is None:
            return {
                "llm_calls": calls,
                "api_calls": None,
                "input_tokens": None,
                "output_tokens": None,
                "cost_usd": None,
                "cost_krw": None,
            }
        recs = tracker.records()[since[1] :]
        return {
            "llm_calls": calls,
            "api_calls": len(recs),
            "input_tokens": sum(r.input_tokens for r in recs),
            "output_tokens": sum(r.output_tokens for r in recs),
            "cost_usd": round(sum(r.cost_usd for r in recs), 8),
            "cost_krw": round(sum(r.cost_krw for r in recs), 4),
        }


__all__ = ["ROLE_METHODS", "LLMMeter"]
