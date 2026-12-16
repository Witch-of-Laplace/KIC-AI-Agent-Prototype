"""화면·대기열 워커가 함께 쓰는 LLM 설정 (#260).

KIC_APP_LLM=real  실제 LLM으로 분석·재조사
KIC_APP_LLM=mock  개발·테스트 전용: 샘플 회사와 Mock LLM을 켠다
비우면            분석을 새로 하지 않는다 (저장된 실제 분석의 승인·수정만)
"""

from __future__ import annotations

import os
from pathlib import Path

from kic_proxy_agent.llm.client import MockAgentLLMClient

APP_LLM_ENV = "KIC_APP_LLM"
RUNTIME_DIR_ENV = "KIC_RUNTIME_DIR"
_RUNTIME = Path(__file__).resolve().parents[1] / "data" / "runtime"


class LLMUnavailable(RuntimeError):
    """분석에 쓸 실제 LLM이 준비되지 않았다."""


class NoLLM:
    """LLM 없이 승인만 할 때 그래프에 넣는다. 혹시 불리면 Mock 답을 지어내지 않고 멈춘다."""

    def _stop(self, *args, **kwargs):
        raise LLMUnavailable("실제 LLM이 연결되지 않아 분석할 수 없습니다.")

    plan_investigation = draft_votes = audit_draft = check_meeting_synthesis = _stop


def llm_mode() -> str:
    """ "real" / "mock" / "off"."""
    raw = (os.environ.get(APP_LLM_ENV) or "").strip().lower()
    return raw if raw in ("real", "mock") else "off"


def make_llm():
    """(client, 이름). 실제 LLM은 키·구독이 없으면 조용히 Mock으로 바뀌므로 여기서 막는다."""
    mode = llm_mode()
    if mode == "mock":
        return MockAgentLLMClient(), "mock"
    if mode == "off":
        raise LLMUnavailable(f"{APP_LLM_ENV}=real을 설정해야 새로 분석할 수 있습니다.")
    from kic_proxy_agent.llm.real_client import RealAgentLLMClient
    from kic_proxy_agent.llm.runtime import ModelRole

    client = RealAgentLLMClient()
    if not all(client.has_live_backend(r) for r in ModelRole):
        raise LLMUnavailable("실제 LLM 키나 구독 설정(LLM_BACKEND)이 없습니다.")
    return client, "real"


def runtime_dir() -> Path:
    """결정·실행 기록 폴더. 따로 정하지 않으면 Mock으로 만든 기록(data/runtime)과 섞이지 않게 나눈다."""
    default = _RUNTIME if llm_mode() == "mock" else _RUNTIME / "app"
    return Path(os.environ.get(RUNTIME_DIR_ENV) or default)
