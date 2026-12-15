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
        """직전 항목 해시에 이어 봉인해 추가한다 (#190). 여러 프로세스가 같이 써도 체인이
        갈라지지 않게 트랜잭션 advisory lock 안에서 마지막 해시를 읽고 넣는다."""
        from kic_proxy_agent.engine.audit_chain import seal

        with self._lock, self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('kic_audit_logs'))")
            cur.execute("SELECT payload->>'entry_hash' FROM audit_logs ORDER BY seq DESC LIMIT 1")
            row = cur.fetchone()
            sealed = seal(entry, row[0] if row else None)
            cur.execute("INSERT INTO audit_logs (payload) VALUES (%s)", (_json(sealed),))

    def list_audit_logs(self, meeting_id: str | None = None) -> list[AuditLogEntry]:
        rows = self._exec(
            "SELECT payload FROM audit_logs WHERE %s::text IS NULL OR meeting_id = %s ORDER BY seq",
            (meeting_id, meeting_id),
        )
        return [AuditLogEntry.model_validate(r[0]) for r in rows]


_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS runs (
    payload JSONB NOT NULL,
    thread_id TEXT GENERATED ALWAYS AS (payload->>'thread_id') STORED PRIMARY KEY,
    meeting_ref TEXT GENERATED ALWAYS AS (payload->>'meeting_ref') STORED,
    run_seq INT GENERATED ALWAYS AS ((payload->>'run_seq')::int) STORED,
    started_at TEXT GENERATED ALWAYS AS (payload->>'started_at') STORED
);
"""


class PostgresRunStore:
    """실행 기록(#181)을 `runs` 테이블에 둔다. LocalJsonRunStore와 같은 RunStore Protocol."""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        self.schema = schema
        self._lock = threading.Lock()
        self._conn = psycopg.connect(dsn, autocommit=True)
        with self._conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(_RUNS_DDL)

    def close(self) -> None:
        self._conn.close()

    def _exec(self, query: str, params: tuple = ()) -> list[tuple]:
        with self._lock, self._conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall() if cur.description else []

    def save_run(self, record) -> None:
        self._exec(
            "INSERT INTO runs (payload) VALUES (%s)"
            " ON CONFLICT (thread_id) DO UPDATE SET payload = EXCLUDED.payload",
            (_json(record),),
        )

    def get_run(self, thread_id: str):
        from kic_proxy_agent.db.runs import RunRecord

        rows = self._exec("SELECT payload FROM runs WHERE thread_id = %s", (thread_id,))
        return RunRecord.model_validate(rows[0][0]) if rows else None

    def list_runs(self):
        from kic_proxy_agent.db.runs import RunRecord

        rows = self._exec("SELECT payload FROM runs")
        runs = [RunRecord.model_validate(r[0]) for r in rows]
        return sorted(runs, key=lambda r: r.started_at, reverse=True)

    def reserve_run(self, meeting_ref: str, **meta):
        """같은 번호를 두 세션이 받으면 INSERT가 충돌하므로 다음 번호로 다시 시도한다."""
        from kic_proxy_agent.db.runs import RunRecord, thread_id_for

        while True:
            seq = self.next_run_seq(meeting_ref)
            record = RunRecord(
                thread_id=thread_id_for(meeting_ref, seq),
                meeting_ref=meeting_ref,
                run_seq=seq,
                **meta,
            )
            rows = self._exec(
                "INSERT INTO runs (payload) VALUES (%s) ON CONFLICT DO NOTHING RETURNING thread_id",
                (_json(record),),
            )
            if rows:
                return record

    def next_run_seq(self, meeting_ref: str) -> int:
        rows = self._exec(
            "SELECT COALESCE(MAX(run_seq), 0) + 1 FROM runs WHERE meeting_ref = %s", (meeting_ref,)
        )
        return int(rows[0][0])


_VOTE_RECORDS_DDL = """
CREATE TABLE IF NOT EXISTS vote_records (
    seq BIGSERIAL PRIMARY KEY, payload JSONB NOT NULL, record_key TEXT NOT NULL UNIQUE,
    meeting_id TEXT GENERATED ALWAYS AS (payload->>'meeting_id') STORED
);
CREATE INDEX IF NOT EXISTS vote_records_meeting_idx ON vote_records (meeting_id);
"""


class PostgresVoteRecordStore:
    """행사 기록(#213)을 `vote_records` 테이블에 추가만 한다. 같은 결정은 record_key로 한 번만."""

    def __init__(self, dsn: str, *, schema: str = "public") -> None:
        self._lock = threading.Lock()
        self._conn = psycopg.connect(dsn, autocommit=True)
        with self._conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(_VOTE_RECORDS_DDL)

    def close(self) -> None:
        self._conn.close()

    def append(self, records) -> int:
        n = 0
        with self._lock, self._conn.cursor() as cur:
            for r in records:
                cur.execute(
                    "INSERT INTO vote_records (payload, record_key) VALUES (%s, %s) "
                    "ON CONFLICT (record_key) DO NOTHING",
                    (_json(r), r.key()),
                )
                n += cur.rowcount
        return n

    def list_records(self, meeting_id: str | None = None):
        from kic_proxy_agent.db.vote_records import VoteRecord

        with self._lock, self._conn.cursor() as cur:
            cur.execute(
                "SELECT payload FROM vote_records WHERE %s::text IS NULL OR meeting_id = %s "
                "ORDER BY seq",
                (meeting_id, meeting_id),
            )
            return [VoteRecord.model_validate(p) for (p,) in cur.fetchall()]
