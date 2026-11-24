"""PostgreSQL(+pgvector) 기반 MemoryStore 구현 (#24).

LocalJsonMemoryStore와 같은 MemoryStore Protocol을 따른다. 모델은 JSONB payload로 두고, 조회
컬럼은 payload에서 계산되는 generated column이라 어긋나지 않는다. 정렬도 Local과 같다
(선례: 연도 내림차순 → 최초 저장 순서, 교훈·감사 로그: 저장 순서).
pgvector는 확장이 있으면 embedding 컬럼만 만들어 둔다 (검색은 #18에서).
"""

from __future__ import annotations

import threading

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from kic_proxy_agent.schemas import (
    AgendaType,
    AuditLogEntry,
    LessonMemory,
    Precedent,
    PrecedentStatus,
)

_DDL = """
CREATE TABLE IF NOT EXISTS precedents (
    seq BIGSERIAL, payload JSONB NOT NULL,
    precedent_id TEXT GENERATED ALWAYS AS (payload->>'precedent_id') STORED PRIMARY KEY,
    company_cik TEXT GENERATED ALWAYS AS (payload->>'company_cik') STORED,
    agenda_type TEXT GENERATED ALWAYS AS (payload->>'agenda_type') STORED,
    status TEXT GENERATED ALWAYS AS (payload->>'status') STORED,
    year INT GENERATED ALWAYS AS ((payload->>'year')::int) STORED
);
CREATE TABLE IF NOT EXISTS lessons (
    seq BIGSERIAL, payload JSONB NOT NULL,
    lesson_id TEXT GENERATED ALWAYS AS (payload->>'lesson_id') STORED PRIMARY KEY,
    agenda_type TEXT GENERATED ALWAYS AS (payload->>'agenda_type') STORED,
    confirmed BOOLEAN GENERATED ALWAYS AS ((payload->>'confirmed_by_human')::boolean) STORED
);
CREATE TABLE IF NOT EXISTS escalated_agenda_types (agenda_type TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS audit_logs (
    seq BIGSERIAL PRIMARY KEY, payload JSONB NOT NULL,
    meeting_id TEXT GENERATED ALWAYS AS (payload->>'meeting_id') STORED
);
CREATE INDEX IF NOT EXISTS audit_logs_meeting_idx ON audit_logs (meeting_id);
"""

_VECTOR_DDL = """ALTER TABLE precedents ADD COLUMN IF NOT EXISTS embedding vector;
ALTER TABLE lessons ADD COLUMN IF NOT EXISTS embedding vector;"""


def _json(model) -> Jsonb:
    return Jsonb(model.model_dump(mode="json"))


class PostgresMemoryStore:
    """선례·교훈·격상 유형·감사 로그를 Postgres 테이블에 저장한다."""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        self.schema = schema
        self._lock = threading.Lock()  # 안건 병렬 스레드가 연결 하나를 같이 쓴다
        self._conn = psycopg.connect(dsn, autocommit=True)
        self.vector_enabled = self._try_enable_vector()
        with self._conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(_DDL)
            if self.vector_enabled:
                cur.execute(_VECTOR_DDL)

    def _try_enable_vector(self) -> bool:
        try:
            self._conn.execute("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
        except psycopg.Error:
            return False
        return True

    def close(self) -> None:
        self._conn.close()

    def _exec(self, query: str, params: tuple = ()) -> list[tuple]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else [(cur.rowcount,)]

    def seed_precedents(self, precedents: list[Precedent]) -> None:
        for p in precedents:
            self._exec(
                "INSERT INTO precedents (payload) VALUES (%s) ON CONFLICT DO NOTHING", (_json(p),)
            )

    def query_precedents(
        self,
        company_cik: str | None,
        agenda_type: AgendaType,
        *,
        only_confirmed: bool = True,
    ) -> list[Precedent]:
        rows = self._exec(
            "SELECT payload FROM precedents WHERE agenda_type = %s"
            " AND (%s::text IS NULL OR company_cik = %s) AND (NOT %s OR status = 'confirmed')"
            " ORDER BY year DESC, seq",
            (agenda_type.value, company_cik, company_cik, only_confirmed),
        )
        return [Precedent.model_validate(r[0]) for r in rows]

    def save_precedent(self, precedent: Precedent) -> None:
        self._exec(
            "INSERT INTO precedents (payload) VALUES (%s)"
            " ON CONFLICT (precedent_id) DO UPDATE SET payload = EXCLUDED.payload",
            (_json(precedent),),
        )

    def transition_precedent_status(self, precedent_id: str, new_status: PrecedentStatus) -> bool:
        rows = self._exec(
            "UPDATE precedents SET payload = jsonb_set(payload, '{status}', to_jsonb(%s::text))"
            " WHERE precedent_id = %s",
            (new_status.value, precedent_id),
        )
        return rows[0][0] > 0

    def query_lessons(
        self, agenda_type: AgendaType, *, only_confirmed: bool = False
    ) -> list[LessonMemory]:
        rows = self._exec(
            "SELECT payload FROM lessons WHERE agenda_type = %s AND (NOT %s OR confirmed)"
            " ORDER BY seq",
            (agenda_type.value, only_confirmed),
        )
        return [LessonMemory.model_validate(r[0]) for r in rows]

    def save_lesson(self, lesson: LessonMemory) -> None:
        self._exec(
            "INSERT INTO lessons (payload) VALUES (%s)"
            " ON CONFLICT (lesson_id) DO UPDATE SET payload = EXCLUDED.payload",
            (_json(lesson),),
        )

    def confirm_lesson(self, lesson_id: str, *, confirmed: bool = True) -> bool:
        rows = self._exec(
            "UPDATE lessons SET payload ="
            " jsonb_set(payload, '{confirmed_by_human}', to_jsonb(%s::boolean))"
            " WHERE lesson_id = %s",
            (confirmed, lesson_id),
        )
        return rows[0][0] > 0

    def get_escalated_agenda_types(self) -> set[AgendaType]:
        rows = self._exec("SELECT agenda_type FROM escalated_agenda_types")
        return {AgendaType(r[0]) for r in rows}

    def escalate_agenda_type(self, agenda_type: AgendaType) -> None:
        self._exec(
            "INSERT INTO escalated_agenda_types (agenda_type) VALUES (%s) ON CONFLICT DO NOTHING",
            (agenda_type.value,),
        )

    def append_audit_log(self, entry: AuditLogEntry) -> None:
        self._exec("INSERT INTO audit_logs (payload) VALUES (%s)", (_json(entry),))

    def list_audit_logs(self, meeting_id: str | None = None) -> list[AuditLogEntry]:
        rows = self._exec(
            "SELECT payload FROM audit_logs WHERE %s::text IS NULL OR meeting_id = %s ORDER BY seq",
            (meeting_id, meeting_id),
        )
        return [AuditLogEntry.model_validate(r[0]) for r in rows]
