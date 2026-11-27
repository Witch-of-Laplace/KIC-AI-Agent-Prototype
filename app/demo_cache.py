"""데모 결과 캐시 (#34): 미리 돌린 주총 그래프 상태를 JSON으로 저장·복원한다.

- 저장: Mock 샘플(SampleSecProvider + MockAgentLLMClient)로 그래프를 돌려 승인 대기(Block 12)
  상태를 파일로 남긴다. 원문 샘플에서 나온 값만 담기고, 사람 결정·사유는 지어내지 않는다.
- 복원: 승인 화면이 LLM·SEC·DB 없이 캐시 파일만으로 같은 안건 카드를 그린다.
- 기본 위치 `data/cache/demo/`는 .gitignore(data/cache/) 대상이라 커밋되지 않는다.
  배포 환경에서는 `KIC_DEMO_CACHE_DIR`로 바꿀 수 있다.

실행:
    uv run python app/demo_cache.py acorp bcorp
    uv run python scripts/run_real_15.py --demo-cache data/cache/demo   # 실기업 15곳 (#30 오프라인)
    streamlit run app/streamlit_app.py   # 사이드바에서 '데모 캐시' 모드 선택
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, get_type_hints

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from pydantic import TypeAdapter, ValidationError

from kic_proxy_agent.graph.state import MeetingGraphState

CACHE_VERSION = 1
DEFAULT_CACHE_DIR = ROOT / "data" / "cache" / "demo"
CACHE_DIR_ENV = "KIC_DEMO_CACHE_DIR"
SAMPLE_REFS = ("acorp", "bcorp")
DEFAULT_GOAL = "이번 주 마감 주총의 반대 후보와 근거를 정리해줘"
# 캐시 화면이 안건 카드를 그리는 데 꼭 필요한 키 (Block 1~4에서 멈춘 상태는 거부)
REQUIRED_STATE_KEYS = ("meeting", "agenda_results")

# 키별 어댑터: typing.TypedDict 전체를 TypeAdapter에 넣으면 Python 3.11에서 실패한다
_ADAPTERS = {k: TypeAdapter(t) for k, t in get_type_hints(MeetingGraphState).items()}


def cache_dir() -> Path:
    """캐시 폴더. 배포 환경에서는 KIC_DEMO_CACHE_DIR로 바꿀 수 있다 (호출 시점에 읽음)."""
    return Path(os.environ.get(CACHE_DIR_ENV) or DEFAULT_CACHE_DIR)


class DemoCacheError(ValueError):
    """캐시 파일 형식·버전이 맞지 않을 때."""


def state_to_payload(state: dict[str, Any], *, source: str, meeting_ref: str) -> dict[str, Any]:
    """그래프 상태를 JSON 직렬화 가능한 dict로 바꾼다. `__interrupt__` 등 상태 밖 키는 버린다."""
    dumped = {
        k: _ADAPTERS[k].dump_python(v, mode="json") for k, v in state.items() if k in _ADAPTERS
    }
    return {
        "cache_version": CACHE_VERSION,
        "source": source,
        "meeting_ref": meeting_ref,
        "saved_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "state": dumped,
    }


def payload_to_state(payload: dict[str, Any]) -> dict[str, Any]:
    """캐시 dict를 Pydantic 모델이 담긴 그래프 상태로 되돌린다."""
    if payload.get("cache_version") != CACHE_VERSION:
        raise DemoCacheError(
            f"지원하지 않는 캐시 버전: {payload.get('cache_version')!r} (기대 {CACHE_VERSION})"
        )
    raw = payload.get("state")
    missing = [k for k in REQUIRED_STATE_KEYS if not isinstance(raw, dict) or k not in raw]
    if missing:
        raise DemoCacheError(f"캐시 그래프 상태에 필수 키가 없습니다: {', '.join(missing)}")
    try:
        return {
            k: _ADAPTERS[k].validate_python(v)
            for k, v in payload["state"].items()
            if k in _ADAPTERS
        }
    except ValidationError as exc:
        raise DemoCacheError(f"캐시 상태가 현재 스키마와 맞지 않습니다: {exc}") from exc


def save_cache(path: Path, state: dict[str, Any], *, source: str, meeting_ref: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = state_to_payload(state, source=source, meeting_ref=meeting_ref)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def load_cache(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """(그래프 상태, 메타데이터)를 돌려준다. 메타데이터는 source·meeting_ref·saved_at."""
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DemoCacheError(f"캐시 JSON을 읽을 수 없습니다: {path}") from exc
    if not isinstance(payload, dict):
        raise DemoCacheError(f"캐시 최상위가 객체가 아닙니다: {path}")
    meta = {k: payload.get(k) for k in ("source", "meeting_ref", "saved_at")}
    return payload_to_state(payload), meta


def list_caches(directory: Path | None = None) -> list[Path]:
    directory = Path(directory) if directory is not None else cache_dir()
    return sorted(directory.glob("*.json")) if directory.is_dir() else []


def run_mock_sample(meeting_ref: str, *, user_goal: str = DEFAULT_GOAL) -> dict[str, Any]:
    """Mock 샘플 주총을 승인 대기까지 돌린다 (네트워크·DB·.env 사용 없음)."""
    from langgraph.checkpoint.memory import MemorySaver

    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
    from kic_proxy_agent.tools.sec_ingest import SampleSecProvider

    if meeting_ref not in SAMPLE_REFS:
        raise ValueError(f"Mock 샘플이 아닙니다: {meeting_ref!r} (가능: {', '.join(SAMPLE_REFS)})")
    with tempfile.TemporaryDirectory() as mem_dir:
        graph = build_meeting_graph(
            sec_provider=SampleSecProvider(),
            rule_engine=RuleEngine(),
            llm=MockAgentLLMClient(),
            memory=LocalJsonMemoryStore(base_dir=Path(mem_dir)),
            checkpointer=MemorySaver(),
        )
        return graph.invoke(
            {"meeting_ref": meeting_ref, "user_goal": user_goal},
            config={"configurable": {"thread_id": f"demo-cache-{meeting_ref}"}},
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mock 샘플 주총 결과를 데모 캐시로 저장")
    parser.add_argument("samples", nargs="*", choices=SAMPLE_REFS, help="기본: 전부")
    parser.add_argument("--out-dir", type=Path, default=None, help="기본: KIC_DEMO_CACHE_DIR")
    args = parser.parse_args(argv)
    args.out_dir = args.out_dir or cache_dir()
    for ref in args.samples or SAMPLE_REFS:
        state = run_mock_sample(ref)
        path = save_cache(
            args.out_dir / f"{ref}.json", state, source="mock-sample", meeting_ref=ref
        )
        print(f"{ref}: 안건 {len(state.get('agenda_results', {}))}건 -> {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
