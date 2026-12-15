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
