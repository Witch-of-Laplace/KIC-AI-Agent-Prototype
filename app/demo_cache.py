"""데모 결과 캐시 (#34): 미리 돌린 주총 그래프 상태를 JSON으로 저장·복원한다.

- 저장: Mock 샘플(SampleSecProvider + MockAgentLLMClient)로 그래프를 돌려 승인 대기(Block 12)
  상태를 파일로 남긴다. 원문 샘플에서 나온 값만 담기고, 사람 결정·사유는 지어내지 않는다.
- 복원: 승인 화면이 LLM·SEC·DB 없이 캐시 파일만으로 같은 안건 카드를 그린다.
- 기본 위치 `data/cache/demo/`는 .gitignore(data/cache/) 대상이라 커밋되지 않는다.
  배포 환경에서는 `KIC_DEMO_CACHE_DIR`로 바꿀 수 있다.
- 배포 번들 `data/demo_cache/*.json.gz`는 커밋한다. 환경 변수가 없고 기본 폴더가 비어 있으면
  화면이 이 번들을 읽으므로, 저장소만 받아 배포해도 캐시 모드가 바로 돈다.

실행:
    uv run python app/demo_cache.py acorp bcorp
    uv run python scripts/run_real_15.py --demo-cache data/cache/demo   # 실기업 15곳 (#30 오프라인)
    uv run python app/demo_cache.py --bundle-from data/cache/demo      # 배포 번들(gzip) 갱신
    streamlit run app/streamlit_app.py   # 사이드바에서 '데모 캐시' 모드 선택
"""

from __future__ import annotations

import argparse
import gzip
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
BUNDLED_CACHE_DIR = ROOT / "data" / "demo_cache"  # 커밋된 배포용 gzip 번들
CACHE_SUFFIXES = (".json", ".json.gz")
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


def _read_text(path: Path) -> str:
    if path.name.endswith(".gz"):
        return gzip.decompress(path.read_bytes()).decode("utf-8")
    return path.read_text(encoding="utf-8")


def load_cache(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """(그래프 상태, 메타데이터)를 돌려준다. 메타데이터는 source·meeting_ref·saved_at.

    `.json.gz`(배포 번들)도 같은 형식으로 읽는다.
    """
    try:
        payload = json.loads(_read_text(Path(path)))
    except (json.JSONDecodeError, gzip.BadGzipFile, EOFError, UnicodeDecodeError) as exc:
        raise DemoCacheError(f"캐시 JSON을 읽을 수 없습니다: {path}") from exc
    if not isinstance(payload, dict):
        raise DemoCacheError(f"캐시 최상위가 객체가 아닙니다: {path}")
    meta = {k: payload.get(k) for k in ("source", "meeting_ref", "saved_at")}
    return payload_to_state(payload), meta


def _caches_in(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file() and p.name.endswith(CACHE_SUFFIXES))


def list_caches(directory: Path | None = None) -> list[Path]:
    """캐시 파일 목록. 폴더를 안 주면 KIC_DEMO_CACHE_DIR, 없으면 기본 폴더 → 비었으면 배포 번들."""
    if directory is not None:
        return _caches_in(Path(directory))
    if os.environ.get(CACHE_DIR_ENV):
        return _caches_in(cache_dir())
    return _caches_in(DEFAULT_CACHE_DIR) or _caches_in(BUNDLED_CACHE_DIR)


def cache_label(path: Path) -> str:
    """선택 상자 표시 이름: `real_AAPL.json.gz` → `real_AAPL`."""
    name = Path(path).name
    for suffix in sorted(CACHE_SUFFIXES, key=len, reverse=True):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def bundle_caches(src_dir: Path, out_dir: Path) -> list[Path]:
    """src_dir의 캐시를 검증(load_cache)한 뒤 공백 없는 JSON을 gzip(mtime=0)으로 out_dir에 쓴다.

    같은 입력이면 같은 바이트가 나와 다시 묶어도 git diff가 생기지 않는다.
    """
    sources = _caches_in(Path(src_dir))
    if not sources:
        raise DemoCacheError(f"묶을 캐시가 없습니다: {src_dir}")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for src in sources:
        load_cache(src)  # 현재 스키마로 복원되는 파일만 번들에 넣는다
        payload = json.loads(_read_text(src))
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        dst = out_dir / f"{cache_label(src)}.json.gz"
        dst.write_bytes(gzip.compress(data, compresslevel=9, mtime=0))
        written.append(dst)
    return written


def run_mock_sample(meeting_ref: str, *, user_goal: str = DEFAULT_GOAL) -> dict[str, Any]:
    """Mock 샘플 주총을 승인 대기까지 돌린다 (네트워크·DB·.env 사용 없음)."""
    from langgraph.checkpoint.memory import MemorySaver

    from kic_proxy_agent.db.file_checkpointer import checkpoint_serde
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
            checkpointer=MemorySaver(serde=checkpoint_serde()),
        )
        return graph.invoke(
            {"meeting_ref": meeting_ref, "user_goal": user_goal},
            config={"configurable": {"thread_id": f"demo-cache-{meeting_ref}"}},
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mock 샘플 주총 결과를 데모 캐시로 저장")
    parser.add_argument("samples", nargs="*", choices=SAMPLE_REFS, help="기본: 전부")
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="기본: KIC_DEMO_CACHE_DIR (--bundle-from이면 data/demo_cache)",
    )
    parser.add_argument(
        "--bundle-from",
        type=Path,
        default=None,
        help="이 폴더의 캐시를 배포 번들(.json.gz)로 묶는다 (샘플 실행 안 함)",
    )
    args = parser.parse_args(argv)
    if args.bundle_from is not None:
        written = bundle_caches(args.bundle_from, args.out_dir or BUNDLED_CACHE_DIR)
        total = sum(p.stat().st_size for p in written)
        print(f"번들 {len(written)}개 ({total / 1e6:.2f} MB) -> {written[0].parent}")
        return 0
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
