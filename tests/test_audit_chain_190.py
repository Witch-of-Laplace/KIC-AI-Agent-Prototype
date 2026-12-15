"""감사 로그 해시 체인 (#190): 수정·삭제·순서 변경·끼워 넣기를 검증이 잡는다."""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path

from kic_proxy_agent.engine.audit_chain import GENESIS, seal, verify_chain
from kic_proxy_agent.schemas import AuditLogEntry
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore


def _e(i: int) -> AuditLogEntry:
    return AuditLogEntry(meeting_id="M", block="Block 12", event=f"e{i}", detail={"n": i})


def _store(tmp_path: Path, n: int = 4) -> LocalJsonMemoryStore:
    store = LocalJsonMemoryStore(tmp_path)
    for i in range(n):
        store.append_audit_log(_e(i))
    return store


def test_local_store_seals_chain_and_verifies(tmp_path: Path) -> None:
    logs = _store(tmp_path).list_audit_logs()
    assert logs[0].prev_hash == GENESIS
    assert all(b.prev_hash == a.entry_hash for a, b in pairwise(logs))
    rep = verify_chain(logs)
    assert rep.ok and rep.sealed == 4 and rep.unsealed_legacy == 0


def _lines(tmp_path: Path) -> list[dict]:
    path = tmp_path / "audit_logs.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def _logs(rows: list[dict]) -> list[AuditLogEntry]:
    return [AuditLogEntry.model_validate(r) for r in rows]


def test_edit_delete_reorder_insert_are_detected(tmp_path: Path) -> None:
    _store(tmp_path)
    rows = _lines(tmp_path)

    edited = [dict(r) for r in rows]
    edited[2]["detail"] = {"n": 999}
    assert verify_chain(_logs(edited)).broken_at == 2

    deleted = rows[:1] + rows[2:]
    assert verify_chain(_logs(deleted)).broken_at == 1

    swapped = [rows[0], rows[2], rows[1], rows[3]]
    assert verify_chain(_logs(swapped)).broken_at == 1

    plain = _e(9).model_dump(mode="json")
    inserted = rows[:2] + [plain] + rows[2:]
    assert verify_chain(_logs(inserted)).broken_at == 2


def test_legacy_unsealed_prefix_is_counted_not_broken(tmp_path: Path) -> None:
    path = tmp_path / "audit_logs.jsonl"
    path.write_text(_e(0).model_dump_json() + "\n", encoding="utf-8")  # 체인 도입 전 항목
    store = LocalJsonMemoryStore(tmp_path)
    store.append_audit_log(_e(1))
    rep = verify_chain(store.list_audit_logs())
    assert rep.ok and rep.unsealed_legacy == 1 and rep.sealed == 1


def test_seal_is_deterministic_over_content() -> None:
    a, b = seal(_e(1), None), seal(_e(1).model_copy(update={"timestamp": "x"}), None)
    assert a.entry_hash != b.entry_hash  # 시각도 봉인 내용
    assert seal(a, None).entry_hash == a.entry_hash  # 해시 칸은 내용에서 뺀다


def test_long_last_line_and_crlf_file(tmp_path: Path) -> None:
    path = tmp_path / "audit_logs.jsonl"
    first = AuditLogEntry(meeting_id="M", block="B", event="big", detail={"s": "x" * 10000})
    sealed = seal(first, None)
    path.write_bytes((sealed.model_dump_json() + "\r\n").encode("utf-8"))  # CRLF, 4096바이트 초과
    store = LocalJsonMemoryStore(tmp_path)
    store.append_audit_log(_e(1))
    assert verify_chain(store.list_audit_logs()).ok


def test_missing_trailing_newline_does_not_merge_lines(tmp_path: Path) -> None:
    path = tmp_path / "audit_logs.jsonl"
    path.write_text(seal(_e(0), None).model_dump_json(), encoding="utf-8")  # 줄바꿈 없음
    store = LocalJsonMemoryStore(tmp_path)
    store.append_audit_log(_e(1))
    logs = store.list_audit_logs()
    assert len(logs) == 2 and verify_chain(logs).ok


def test_corrupt_last_line_keeps_appending(tmp_path: Path) -> None:
    path = tmp_path / "audit_logs.jsonl"
    path.write_text(seal(_e(0), None).model_dump_json() + "\n{broken", encoding="utf-8")
    store = LocalJsonMemoryStore(tmp_path)
    store.append_audit_log(_e(1))  # 쓰기는 멈추지 않는다
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[1] == "{broken" and json.loads(lines[2])["event"] == "e1"


def test_integral_floats_hash_like_ints() -> None:
    # Postgres JSONB는 1e20을 정수로 돌려준다: 같은 값이면 같은 해시여야 한다
    a = AuditLogEntry(meeting_id="M", block="B", event="f", detail={"x": 1e20, "y": [1.0]})
    b = a.model_copy(update={"detail": {"x": 10**20, "y": [1]}})
    assert seal(a, None).entry_hash == seal(b, None).entry_hash
