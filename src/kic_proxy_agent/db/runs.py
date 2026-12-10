"""주총 분석 실행 기록 (#181).

실행 하나 = thread 하나. thread_id는 `meeting:{meeting_ref}:{run_seq}`로 고정해 앱을 다시 켜도
같은 체크포인트에서 이어서 승인한다. 기록은 작업함(#182)·지난 결정(#184) 화면이 읽는다.
MemoryStore(선례·교훈·감사 로그)와 따로 둬서 기존 Protocol을 건드리지 않는다.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

RunStatus = Literal["미검토", "진행 중", "완료"]


def thread_id_for(meeting_ref: str, run_seq: int) -> str:
    return f"meeting:{meeting_ref}:{run_seq}"


class RunRecord(BaseModel):
    """실행 하나의 요약. 값은 그래프 상태에서만 채운다 (없는 값은 None)."""

    thread_id: str
    meeting_ref: str
    run_seq: int
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source: str = "sample"  # sample / edgar / cache
    llm: str = "mock"
    rules_version: str | None = None
    meeting_id: str | None = None
    company_name: str | None = None
    ticker: str | None = None
    meeting_date: str | None = None
    holding_weight_bps: float | None = None
    agenda_total: int = 0
    decided: int = 0
    finished: bool = False
    tier_counts: dict[str, int] = Field(default_factory=dict)
    error: str | None = None

    @property
    def status(self) -> RunStatus:
        if self.finished:
            return "완료"
        return "진행 중" if self.decided else "미검토"

    @property
    def progress(self) -> str:
        return f"{self.decided}/{self.agenda_total}"

    def with_state(self, state: dict[str, Any] | None) -> RunRecord:
        """그래프 상태(값)에서 회사·진행·Tier 건수를 다시 계산한 사본을 돌려준다."""
        if not state or "meeting" not in state:
            return self
        meeting = state["meeting"]
        results = state.get("agenda_results") or {}
        decisions = state.get("human_decisions") or {}
        counts: dict[str, int] = {}
        for r in results.values():
            key = str(int(r.final_tier))
            counts[key] = counts.get(key, 0) + 1
        return self.model_copy(
            update={
                "updated_at": datetime.now(UTC),
                "meeting_id": meeting.meeting_id,
                "company_name": meeting.company_name,
                "ticker": meeting.ticker,
                "meeting_date": str(meeting.meeting_date) if meeting.meeting_date else None,
                "holding_weight_bps": meeting.kic_holding_weight_bps,
                "agenda_total": len(results),
                "decided": sum(1 for a in results if a in decisions),
                "finished": state.get("deliverable") is not None,
                "tier_counts": counts,
            }
        )


class RunStore(Protocol):
    def save_run(self, record: RunRecord) -> None: ...
    def get_run(self, thread_id: str) -> RunRecord | None: ...
    def list_runs(self) -> list[RunRecord]: ...
    def next_run_seq(self, meeting_ref: str) -> int: ...
    def reserve_run(self, meeting_ref: str, **meta: Any) -> RunRecord: ...


def _newest_first(runs: list[RunRecord]) -> list[RunRecord]:
    return sorted(runs, key=lambda r: r.started_at, reverse=True)


class LocalJsonRunStore:
    """`runs.json` 한 파일에 thread_id별로 저장한다 (원자적 교체)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.base_dir = base_dir or Path(__file__).resolve().parents[3] / "data" / "runtime"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._path = self.base_dir / "runs.json"

    def _load(self) -> dict[str, RunRecord]:
        if not self._path.exists():
            return {}
        data = json.loads(self._path.read_text(encoding="utf-8"))
        return {k: RunRecord.model_validate(v) for k, v in data.items()}

    def save_run(self, record: RunRecord) -> None:
        with self._lock:
            runs = self._load()
            runs[record.thread_id] = record
            payload = {k: v.model_dump(mode="json") for k, v in runs.items()}
            tmp = self._path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self._path)

    def get_run(self, thread_id: str) -> RunRecord | None:
        with self._lock:
            return self._load().get(thread_id)

    def list_runs(self) -> list[RunRecord]:
        with self._lock:
            return _newest_first(list(self._load().values()))

    def next_run_seq(self, meeting_ref: str) -> int:
        with self._lock:
            seqs = [r.run_seq for r in self._load().values() if r.meeting_ref == meeting_ref]
            return max(seqs, default=0) + 1

    def reserve_run(self, meeting_ref: str, **meta: Any) -> RunRecord:
        """번호 계산과 저장을 한 잠금 안에서: 두 세션이 같은 thread를 받지 않는다."""
        with self._lock:
            seq = self.next_run_seq(meeting_ref)
            record = RunRecord(
                thread_id=thread_id_for(meeting_ref, seq),
                meeting_ref=meeting_ref,
                run_seq=seq,
                **meta,
            )
            self.save_run(record)
            return record


def inbox(records: list[RunRecord]) -> list[RunRecord]:
    """작업함 (#182): 주총마다 가장 최근 실행 하나, Tier 1 건수 → 13F 비중 → 주총일 순.

    분석 도중 꺼진 실행(안건 0건, 실패 사유 없음)은 승인 대기에 닿지 못해 뺀다. 실패는 사유와 함께 남기되,
    같은 주총에 열 수 있는 실행이 있으면 그쪽을 보여 준다 (재분석 실패로 진행 중인 승인이 가려지지 않게).
    13F 비중이 없거나 0이면 맨 뒤로 (0은 미연결과 구분되지 않는다). 주총일이 없으면 같은 순위 안에서 뒤로.
    """
    latest: dict[str, RunRecord] = {}
    for r in records:
        if not r.error and not r.agenda_total:
            continue
        cur = latest.get(r.meeting_ref)
        if cur is None or (bool(r.error), -r.started_at.timestamp()) < (
            bool(cur.error),
            -cur.started_at.timestamp(),
        ):
            latest[r.meeting_ref] = r
    return sorted(
        latest.values(),
        key=lambda r: (
            -r.tier_counts.get("1", 0),
            -(r.holding_weight_bps or 0.0),
            r.meeting_date or "9999-12-31",
            r.meeting_ref,
        ),
    )


def run_config(thread_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id}}


def start_run(
    graph,
    runs: RunStore,
    *,
    meeting_ref: str,
    user_goal: str,
    on_step: Callable[[str], None] | None = None,
    **meta: Any,
) -> tuple[RunRecord, dict]:
    """새 실행 번호로 thread를 만들고 그래프를 돌린 뒤 기록을 남긴다. 실패도 사유와 함께 남긴다.

    on_step을 주면 끝난 그래프 노드 이름을 하나씩 알린다 (화면 진행 표시, #185).
    """
    record = runs.reserve_run(meeting_ref, **meta)  # 분석 중에 앱이 꺼져도 실행이 목록에 남는다
    cfg = run_config(record.thread_id)
    inputs = {"meeting_ref": meeting_ref, "user_goal": user_goal}
    try:
        if on_step is None:
            state = graph.invoke(inputs, config=cfg)
        else:
            for update in graph.stream(inputs, config=cfg, stream_mode="updates"):
                for node in update:
                    if not node.startswith("__"):
                        on_step(node)
            snapshot = graph.get_state(cfg)
            for node in snapshot.next:  # 승인·질문 대기로 멈춘 단계도 알린다
                on_step(node)
            state = dict(snapshot.values)
    except Exception as exc:
        runs.save_run(record.model_copy(update={"error": f"{type(exc).__name__}: {exc}"}))
        raise
    record = record.with_state(state)
    runs.save_run(record)
    return record, state


def resume_state(graph, record: RunRecord) -> dict | None:
    """체크포인트에서 마지막 상태를 읽는다 (앱 재시작 후 이어서 승인)."""
    values = graph.get_state(run_config(record.thread_id)).values
    return dict(values) if values else None


def record_progress(runs: RunStore, record: RunRecord, state: dict | None) -> RunRecord:
    """승인 한 번마다 진행(n/m)·완료를 다시 계산해 저장한다."""
    updated = record.with_state(state)
    runs.save_run(updated)
    return updated


__all__ = [
    "LocalJsonRunStore",
    "RunRecord",
    "RunStatus",
    "RunStore",
    "inbox",
    "record_progress",
    "resume_state",
    "run_config",
    "start_run",
    "thread_id_for",
]
