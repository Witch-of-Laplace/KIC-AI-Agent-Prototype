"""Memory 계층: 선례(Precedent) · 교훈 메모리(Lesson) · 감사 로그(Audit Log) · Tier 3 오류 유형 격상.

기획서 p.5~6, p.8:
- 선례 생애주기: candidate -> confirmed(사람이 승인 사유 기록 시) -> excluded
- 교훈 메모리: Auditor 실패 / 담당자 수정을 저장 -> 사람 확정 -> 다음 Planner 계획에 반영
- 조용한 오류 대응: Tier 3 무작위 표본 오류 발견 시 해당 안건 유형을 최소 Tier 2로 격상
- MVP 뼈대는 로컬 JSON 파일로 동작하며, 동일 인터페이스로 PostgreSQL + pgvector로 교체 가능.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, TypeVar

from kic_proxy_agent.schemas import (
    AgendaType,
    AuditLogEntry,
    LessonMemory,
    Precedent,
    PrecedentStatus,
)


@contextlib.contextmanager
def _file_lock(path: Path, timeout: float = 30.0):
    """프로세스 간 잠금 (#190 감사 로그 체인). 잠금 파일 첫 바이트를 OS 잠금으로 잡는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(
                        f"감사 로그 잠금을 {timeout}초 안에 얻지 못함: {path}"
                    ) from None
                time.sleep(0.01)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class MemoryStore(Protocol):
    """선례·교훈·감사 로그 저장소 프로토콜."""

    def seed_precedents(self, precedents: list[Precedent]) -> None: ...
    def query_precedents(
        self,
        company_cik: str | None,
        agenda_type: AgendaType,
        *,
        only_confirmed: bool = True,
    ) -> list[Precedent]: ...
    def save_precedent(self, precedent: Precedent) -> None: ...
    def transition_precedent_status(
        self, precedent_id: str, new_status: PrecedentStatus
    ) -> bool: ...
    def query_lessons(
        self, agenda_type: AgendaType, *, only_confirmed: bool = False
    ) -> list[LessonMemory]: ...
    def save_lesson(self, lesson: LessonMemory) -> None: ...
    def confirm_lesson(self, lesson_id: str, *, confirmed: bool = True) -> bool: ...
    def get_escalated_agenda_types(self) -> set[AgendaType]: ...
    def escalate_agenda_type(self, agenda_type: AgendaType) -> None: ...
    def append_audit_log(self, entry: AuditLogEntry) -> None: ...
    def list_audit_logs(self, meeting_id: str | None = None) -> list[AuditLogEntry]: ...


_F = TypeVar("_F", bound=Callable[..., Any])


def _locked(method: _F) -> _F:
    """안건이 병렬 스레드로 실행되므로(meeting_graph) 파일 읽기·쓰기를 직렬화한다."""

    @functools.wraps(method)
    def wrapper(self: LocalJsonMemoryStore, *args: Any, **kwargs: Any) -> Any:
        with self._lock:
            return method(self, *args, **kwargs)

    return wrapper  # type: ignore[return-value]


def _atomic_write(path: Path, text: str) -> None:
    """임시 파일에 쓴 뒤 교체해, 읽는 쪽이 반쯤 쓰인 파일을 보지 않게 한다."""
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


class LocalJsonMemoryStore:
    """로컬 파일 기반 MemoryStore 구현체 (PostgreSQL+pgvector 전환 전 프로토타입용)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._lock = threading.RLock()
        self.base_dir = base_dir or (
            Path(__file__).resolve().parents[3] / "data" / "runtime" / "memory"
        )
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._precedents_path = self.base_dir / "precedents.json"
        self._lessons_path = self.base_dir / "lessons.json"
        self._escalated_types_path = self.base_dir / "escalated_types.json"
        self._audit_log_path = self.base_dir / "audit_logs.jsonl"

    def _load_precedents(self) -> list[Precedent]:
        if not self._precedents_path.exists():
            return []
        data = json.loads(self._precedents_path.read_text(encoding="utf-8"))
        return [Precedent.model_validate(item) for item in data]

    def _write_precedents(self, items: list[Precedent]) -> None:
        payload = [p.model_dump(mode="json") for p in items]
        _atomic_write(self._precedents_path, json.dumps(payload, ensure_ascii=False, indent=2))

    @_locked
    def seed_precedents(self, precedents: list[Precedent]) -> None:
        existing = {p.precedent_id: p for p in self._load_precedents()}
        for p in precedents:
            existing.setdefault(p.precedent_id, p)
        self._write_precedents(list(existing.values()))

    @_locked
    def query_precedents(
        self,
        company_cik: str | None,
        agenda_type: AgendaType,
        *,
        only_confirmed: bool = True,
    ) -> list[Precedent]:
        """선례 조회. company_cik=None이면 동종 안건 유형의 전체 확정 선례 반환(다음 기업 인용용)."""
        result: list[Precedent] = []
        for p in self._load_precedents():
            if p.agenda_type != agenda_type:
                continue
            if company_cik is not None and p.company_cik != company_cik:
                continue
            if only_confirmed and p.status != PrecedentStatus.CONFIRMED:
                continue
            result.append(p)
        result.sort(key=lambda x: x.year, reverse=True)
        return result

    @_locked
    def save_precedent(self, precedent: Precedent) -> None:
        existing = {p.precedent_id: p for p in self._load_precedents()}
        existing[precedent.precedent_id] = precedent
        self._write_precedents(list(existing.values()))

    @_locked
    def transition_precedent_status(self, precedent_id: str, new_status: PrecedentStatus) -> bool:
        """선례 상태 전이 (candidate -> confirmed -> excluded)."""
        items = self._load_precedents()
        updated = False
        for idx, p in enumerate(items):
            if p.precedent_id == precedent_id:
                items[idx] = p.model_copy(update={"status": new_status})
                updated = True
                break
        if updated:
            self._write_precedents(items)
        return updated

    def _load_lessons(self) -> list[LessonMemory]:
        if not self._lessons_path.exists():
            return []
        data = json.loads(self._lessons_path.read_text(encoding="utf-8"))
        return [LessonMemory.model_validate(item) for item in data]

    def _write_lessons(self, items: list[LessonMemory]) -> None:
        payload = [l.model_dump(mode="json") for l in items]
        _atomic_write(self._lessons_path, json.dumps(payload, ensure_ascii=False, indent=2))

    @_locked
    def query_lessons(
        self, agenda_type: AgendaType, *, only_confirmed: bool = False
    ) -> list[LessonMemory]:
        return [
            l
            for l in self._load_lessons()
            if l.agenda_type == agenda_type and (not only_confirmed or l.confirmed_by_human)
        ]

    @_locked
    def save_lesson(self, lesson: LessonMemory) -> None:
        existing = {l.lesson_id: l for l in self._load_lessons()}
        existing[lesson.lesson_id] = lesson
        self._write_lessons(list(existing.values()))

    @_locked
    def confirm_lesson(self, lesson_id: str, *, confirmed: bool = True) -> bool:
        """담당자 승인으로 교훈 메모리 확정/취소 (기획서 p.5)."""
        items = self._load_lessons()
        updated = False
        for idx, l in enumerate(items):
            if l.lesson_id == lesson_id:
                items[idx] = l.model_copy(update={"confirmed_by_human": confirmed})
                updated = True
                break
        if updated:
            self._write_lessons(items)
        return updated

    @_locked
    def get_escalated_agenda_types(self) -> set[AgendaType]:
        if not self._escalated_types_path.exists():
            return set()
        raw = json.loads(self._escalated_types_path.read_text(encoding="utf-8"))
        return {AgendaType(val) for val in raw}

    @_locked
    def escalate_agenda_type(self, agenda_type: AgendaType) -> None:
        """Tier 3 표본 오류 발견 시 해당 유형을 최소 Tier 2로 영구 격상 (기획서 p.8)."""
        current = self.get_escalated_agenda_types()
        current.add(agenda_type)
        _atomic_write(
            self._escalated_types_path,
            json.dumps(sorted(a.value for a in current), ensure_ascii=False, indent=2),
        )

    @_locked
    def append_audit_log(self, entry: AuditLogEntry) -> None:
        from kic_proxy_agent.engine.audit_chain import seal

        # 다른 프로세스(화면·데모·워커)가 같은 파일에 쓰면 끝 해시 읽기~쓰기를 파일 잠금으로 묶는다
        with _file_lock(self._audit_log_path.with_suffix(".lock")):
            prev, needs_newline = self._last_audit_hash()
            sealed = seal(entry, prev)
            with self._audit_log_path.open("a", encoding="utf-8") as f:
                f.write(("\n" if needs_newline else "") + sealed.model_dump_json() + "\n")

    def _last_audit_hash(self) -> tuple[str | None, bool]:
        """(파일 끝 줄의 entry_hash, 끝에 줄바꿈이 없는가). 파일 전체를 읽지 않고 끝에서 찾는다.

        끝 줄이 깨졌으면(쓰다가 중단) 그 줄 바이트의 sha256으로 잇는다: 쓰기는 멈추지 않고,
        검증은 깨진 줄에서 실패해 드러난다.
        """
        if not self._audit_log_path.exists():
            return None, False
        with self._audit_log_path.open("rb") as f:
            f.seek(0, 2)
            pos, buf = f.tell(), b""
            while pos > 0 and buf.rstrip(b"\r\n").count(b"\n") < 1:
                step = min(4096, pos)
                pos -= step
                f.seek(pos)
                buf = f.read(step) + buf
        lines = [ln for ln in buf.splitlines() if ln.strip()]
        if not lines:
            return None, False
        needs_newline = not buf.endswith(b"\n")
        try:
            return AuditLogEntry.model_validate_json(lines[-1]).entry_hash, needs_newline
        except ValueError:
            return hashlib.sha256(lines[-1]).hexdigest(), needs_newline

    @_locked
    def list_audit_logs(self, meeting_id: str | None = None) -> list[AuditLogEntry]:
        if not self._audit_log_path.exists():
            return []
        logs: list[AuditLogEntry] = []
        for line in self._audit_log_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            entry = AuditLogEntry.model_validate_json(line)
            if meeting_id is None or entry.meeting_id == meeting_id:
                logs.append(entry)
        return logs
