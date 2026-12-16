"""주총 분석 실행 기록 (#181).

실행 하나 = thread 하나. thread_id는 `meeting:{meeting_ref}:{run_seq}`로 고정해 앱을 다시 켜도
같은 체크포인트에서 이어서 승인한다. 기록은 작업함(#182)·지난 결정(#184) 화면이 읽는다.
MemoryStore(선례·교훈·감사 로그)와 따로 둬서 기존 Protocol을 건드리지 않는다.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol

from langgraph.types import Command
from pydantic import BaseModel, Field

from kic_proxy_agent.engine.approval import (
    approval_tier,
    dual_approval_enabled,
    has_valid_second_approval,
)
from kic_proxy_agent.schemas import HumanAction, HumanDecision

if TYPE_CHECKING:
    from kic_proxy_agent.llm.metering import LLMMeter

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
    # 관측 (#188). #188 이전 기록·알 수 없는 값은 None
    llm_calls: int | None = None  # 역할 호출(계획·초안·감사·종합) 수
    api_calls: int | None = None  # 실제 API 호출 수 (초안 표본·재시도 포함, Mock은 None)
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    cost_krw: float | None = None
    elapsed_s: float | None = None  # 첫 분석에 걸린 시간 (승인 대기 시간은 빼고)
    replans: int | None = None  # 안건별 재계획 횟수 합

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
                "replans": sum(getattr(r, "replan_count", 0) for r in results.values()),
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
    openable = {r.meeting_ref for r in records if not r.error and r.agenda_total}
    for r in records:
        if r.meeting_ref in openable if r.error else not r.agenda_total:
            continue
        # 같은 회사라도 다른 주총(임시주총·다음 해)은 따로 보인다. 실패는 주총을 몰라 회사로 묶는다
        key = r.meeting_ref if r.error else (r.meeting_id or r.meeting_ref)
        cur = latest.get(key)
        if cur is None or (bool(r.error), -r.started_at.timestamp()) < (
            bool(cur.error),
            -cur.started_at.timestamp(),
        ):
            latest[key] = r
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
    meter: LLMMeter | None = None,
    **meta: Any,
) -> tuple[RunRecord, dict]:
    """새 실행 번호로 thread를 만들고 그래프를 돌린 뒤 기록을 남긴다. 실패도 사유와 함께 남긴다.

    on_step을 주면 끝난 그래프 노드 이름을 하나씩 알린다 (화면 진행 표시, #185).
    meter를 주면(그래프를 만들 때 쓴 LLMMeter) 이 실행의 LLM 호출·토큰·비용을 남긴다 (#188).
    """
    record = runs.reserve_run(meeting_ref, **meta)  # 분석 중에 앱이 꺼져도 실행이 목록에 남는다
    cfg = run_config(record.thread_id)
    mark = meter.mark() if meter is not None else None
    t0 = time.monotonic()

    def observed() -> dict[str, Any]:
        out: dict[str, Any] = {"elapsed_s": round(time.monotonic() - t0, 2)}
        if meter is not None and mark is not None:
            out.update(meter.usage(since=mark))
        return out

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
        failed = {"error": f"{type(exc).__name__}: {exc}", **observed()}
        runs.save_run(record.model_copy(update=failed))
        raise
    record = record.with_state(state).model_copy(update=observed())
    runs.save_run(record)
    return record, state


def usage_totals(records: list[RunRecord]) -> dict[str, Any]:
    """작업함 합계 (#188). 사용량을 남긴 실행만 더한다 (#188 이전 기록·Mock 토큰은 빼고)."""
    seen = [r for r in records if r.llm_calls is not None]
    return {
        "runs": len(seen),
        "llm_calls": sum(r.llm_calls or 0 for r in seen),
        "tokens": sum((r.input_tokens or 0) + (r.output_tokens or 0) for r in seen),
        "cost_krw": round(sum(r.cost_krw or 0.0 for r in seen), 4),
        "elapsed_s": round(sum(r.elapsed_s or 0.0 for r in seen), 2),
        "replans": sum(r.replans or 0 for r in seen),
    }


def resume_state(graph, record: RunRecord) -> dict | None:
    """체크포인트에서 마지막 상태를 읽는다 (앱 재시작 후 이어서 승인)."""
    values = graph.get_state(run_config(record.thread_id)).values
    return dict(values) if values else None


SAVED_STATE_KEYS = ("meeting", "agenda_results", "synthesis")


def adopt_saved_state(
    graph, runs: RunStore, state: dict[str, Any], *, meeting_ref: str, **meta: Any
) -> tuple[RunRecord, dict]:
    """미리 분석해 저장한 상태를 새 실행으로 이어받아 승인 대기(Block 12)에 세운다.

    분석을 다시 하지 않으므로 LLM·SEC를 부르지 않는다. 저장 파일에 남은 결정·산출물은 버리고
    담당자가 처음부터 정하게 한다.
    """
    missing = [k for k in SAVED_STATE_KEYS if not state.get(k)]
    if missing:
        raise ValueError(f"승인할 수 없는 저장 결과입니다 (빠진 값: {', '.join(missing)})")
    values = {
        **{k: v for k, v in state.items() if k != "deliverable"},
        "human_decisions": {},
        "all_approved": False,
        "target_agenda_ids": [],
        "synthesis_recheck_ids": [],
        "pending_human_questions": {},
    }
    record = runs.reserve_run(meeting_ref, **meta)
    cfg = run_config(record.thread_id)
    try:
        graph.update_state(cfg, values, as_node="synthesis")
        graph.invoke(None, config=cfg)  # 승인 대기(interrupt)까지만 간다
    except Exception as exc:
        runs.save_run(record.model_copy(update={"error": f"{type(exc).__name__}: {exc}"}))
        raise
    adopted = dict(graph.get_state(cfg).values)
    record = record.with_state(adopted)
    runs.save_run(record)
    return record, adopted


def revise_decision(graph, memory, record: RunRecord, decision: HumanDecision) -> dict:
    """승인이 끝난 주총의 안건 결정 하나를 고치고 결재 요약·투표 지시를 다시 만든다.

    앞 결정은 감사 로그에 그대로 남고(추가 전용) 새 결정이 뒤에 붙는다. 다른 안건 결정은 그대로다.
    """
    if decision.action == HumanAction.REQUEST_REINVESTIGATION:
        raise ValueError("끝난 주총에서는 다시 조사를 할 수 없습니다.")
    cfg = run_config(record.thread_id)
    state = graph.get_state(cfg).values
    if not state or not state.get("deliverable"):
        raise ValueError("승인이 끝난 주총만 고칠 수 있습니다.")
    aid = decision.agenda_id
    old = state["human_decisions"].get(aid)
    if old is None:
        raise ValueError(f"고칠 결정이 없습니다: {aid}")
    # 2인 결재: 앞 결정이 Tier 1이었으면 Tier를 낮춰 고칠 때도 2차 승인이 필요하다
    tier = min(int(approval_tier(state["agenda_results"][aid], d)) for d in (old, decision))
    if not has_valid_second_approval(decision, tier, enabled=dual_approval_enabled()):
        raise ValueError("Tier 1 안건을 고치려면 작성자와 다른 2차 승인자가 필요합니다.")
    before = {k: state.get(k) for k in ("human_decisions", "deliverable", "all_approved")}
    try:
        graph.update_state(
            cfg,
            {"deliverable": None, "all_approved": False, "synthesis_recheck_ids": []},
            as_node="synthesis",
        )
        graph.invoke(None, config=cfg)
        out = graph.invoke(Command(resume=[decision.model_dump()]), config=cfg)
    except Exception:
        # 저장소 오류 등으로 중간에 멈추면 고치기 전의 끝난 상태로 되돌린다 (다시 저장할 수 있게)
        graph.update_state(cfg, before, as_node="generate_deliverable")
        raise
    _retract_lessons(memory, state, old, decision)
    return out


def _retract_lessons(memory, state: dict, old: HumanDecision, new: HumanDecision) -> None:
    """고친 결정이 더는 뒷받침하지 않는 교훈의 확정을 푼다 (다음 분석에 쓰이지 않게)."""
    aid, meeting = new.agenda_id, state["meeting"]
    if old.action == HumanAction.OVERRIDE and new.action != HumanAction.OVERRIDE:
        memory.confirm_lesson(f"LES-OVR-{meeting.ticker}-{aid}", confirmed=False)
    if not old.confirm_lessons or new.confirm_lessons:
        return
    by_agenda = state.get("meeting_lesson_ids_by_agenda") or {}
    # 교훈 ID는 안건 유형 단위라, 이 주총이 확정한 것만 풀고 다른 안건이 여전히 확정한 것은 둔다
    ours = {
        lid
        for e in memory.list_audit_logs(meeting.meeting_id)
        if e.event == "deliverable_generated"
        for lid in e.detail.get("confirmed_lessons", [])
    }
    kept = {
        lid
        for other, dec in state["human_decisions"].items()
        if other != aid and dec.confirm_lessons
        for lid in by_agenda.get(other, [])
    }
    for lid in (set(by_agenda.get(aid, [])) & ours) - kept:
        memory.confirm_lesson(lid, confirmed=False)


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
    "adopt_saved_state",
    "inbox",
    "record_progress",
    "resume_state",
    "revise_decision",
    "run_config",
    "start_run",
    "thread_id_for",
    "usage_totals",
]
