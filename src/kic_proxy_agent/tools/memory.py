"""Memory 계층: 선례(Precedent) · 교훈 메모리(Lesson) · 감사 로그(Audit Log).

기획서 p.5~6:
- 선례 생애주기: candidate -> confirmed(사람이 승인 사유 기록 시) -> excluded
- 교훈 메모리: Auditor 실패 / 담당자 수정을 저장 -> 다음 Planner 계획에 반영
- MVP 뼈대는 로컬 JSON 파일로 동작하며, 동일 인터페이스로 PostgreSQL + pgvector로 교체 가능.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

from kic_proxy_agent.schemas import (
    AgendaType,
    AuditLogEntry,
    LessonMemory,
    Precedent,
    PrecedentStatus,
)


class MemoryStore(Protocol):
    """선례·교훈·감사 로그 저장소 프로토콜."""

    def seed_precedents(self, precedents: list[Precedent]) -> None: ...
    def query_precedents(
        self,
        company_cik: str,
        agenda_type: AgendaType,
        *,
        only_confirmed: bool = True,
    ) -> list[Precedent]: ...
    def save_precedent(self, precedent: Precedent) -> None: ...
    def query_lessons(self, agenda_type: AgendaType) -> list[LessonMemory]: ...
    def save_lesson(self, lesson: LessonMemory) -> None: ...
    def append_audit_log(self, entry: AuditLogEntry) -> None: ...
    def list_audit_logs(self, meeting_id: str | None = None) -> list[AuditLogEntry]: ...


class LocalJsonMemoryStore:
    """로컬 파일 기반 MemoryStore 구현체 (PostgreSQL+pgvector 전환 전 프로토타입용)."""

    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or (
            Path(__file__).resolve().parents[3] / "data" / "runtime" / "memory"
        )
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._precedents_path = self.base_dir / "precedents.json"
        self._lessons_path = self.base_dir / "lessons.json"
        self._audit_log_path = self.base_dir / "audit_logs.jsonl"

    def _load_precedents(self) -> list[Precedent]:
        if not self._precedents_path.exists():
            return []
        data = json.loads(self._precedents_path.read_text(encoding="utf-8"))
        return [Precedent.model_validate(item) for item in data]

    def _write_precedents(self, items: list[Precedent]) -> None:
        payload = [p.model_dump(mode="json") for p in items]
        self._precedents_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def seed_precedents(self, precedents: list[Precedent]) -> None:
        existing = {p.precedent_id: p for p in self._load_precedents()}
        for p in precedents:
            existing.setdefault(p.precedent_id, p)
        self._write_precedents(list(existing.values()))

    def query_precedents(
        self,
        company_cik: str,
        agenda_type: AgendaType,
        *,
        only_confirmed: bool = True,
    ) -> list[Precedent]:
        result: list[Precedent] = []
        for p in self._load_precedents():
            if p.company_cik != company_cik or p.agenda_type != agenda_type:
                continue
            if only_confirmed and p.status != PrecedentStatus.CONFIRMED:
                continue
            result.append(p)
        result.sort(key=lambda x: x.year, reverse=True)
        return result

    def save_precedent(self, precedent: Precedent) -> None:
        existing = {p.precedent_id: p for p in self._load_precedents()}
        existing[precedent.precedent_id] = precedent
        self._write_precedents(list(existing.values()))

    def _load_lessons(self) -> list[LessonMemory]:
        if not self._lessons_path.exists():
            return []
        data = json.loads(self._lessons_path.read_text(encoding="utf-8"))
        return [LessonMemory.model_validate(item) for item in data]

    def query_lessons(self, agenda_type: AgendaType) -> list[LessonMemory]:
        return [l for l in self._load_lessons() if l.agenda_type == agenda_type]

    def save_lesson(self, lesson: LessonMemory) -> None:
        existing = {l.lesson_id: l for l in self._load_lessons()}
        existing[lesson.lesson_id] = lesson
        payload = [l.model_dump(mode="json") for l in existing.values()]
        self._lessons_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    def append_audit_log(self, entry: AuditLogEntry) -> None:
        with self._audit_log_path.open("a", encoding="utf-8") as f:
            f.write(entry.model_dump_json() + "\n")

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
