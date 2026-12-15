"""감사 로그 해시 체인 (#190): 기록을 몰래 고치거나 지우면 검증에서 드러나게 한다.

각 항목의 `entry_hash` = sha256(직전 항목 해시 + 이 항목 내용(해시 칸 제외)의 정규화 JSON).
첫 항목의 직전 해시는 GENESIS. 저장소(로컬 JSONL·Postgres)가 추가할 때 봉인하고,
`verify_chain`이 처음부터 다시 계산해 어긋난 첫 위치를 알려 준다.

체인 도입 전에 쌓인 항목(해시 없음)은 '봉인 전'으로 세고, 체인은 첫 봉인 항목부터 검사한다.
봉인 뒤에 해시 없는 항목이 끼면 변조로 본다.
"""

from __future__ import annotations

import hashlib
import json

from pydantic import BaseModel

from kic_proxy_agent.schemas import AuditLogEntry

GENESIS = "0" * 64
_HASH_FIELDS = {"prev_hash", "entry_hash"}


def _norm(v: object) -> object:
    """정수 값 float는 int로: Postgres JSONB는 1e20을 100000000000000000000(int)으로 돌려준다."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_norm(x) for x in v]
    return v


def _canonical(entry: AuditLogEntry) -> str:
    body = _norm(entry.model_dump(mode="json", exclude=_HASH_FIELDS))
    return json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def entry_digest(prev_hash: str, entry: AuditLogEntry) -> str:
    return hashlib.sha256((prev_hash + _canonical(entry)).encode("utf-8")).hexdigest()


def seal(entry: AuditLogEntry, prev_hash: str | None) -> AuditLogEntry:
    """직전 해시(없으면 GENESIS)에 이어 봉인한 사본."""
    prev = prev_hash or GENESIS
    return entry.model_copy(update={"prev_hash": prev, "entry_hash": entry_digest(prev, entry)})


class ChainReport(BaseModel):
    total: int
    unsealed_legacy: int  # 체인 도입 전 항목 수
    sealed: int
    broken_at: int | None = None  # 처음 어긋난 항목의 0-기준 위치 (없으면 None)
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.broken_at is None


def verify_chain(entries: list[AuditLogEntry]) -> ChainReport:
    """저장 순서 그대로의 전체 로그를 받아 체인을 다시 계산한다 (주총별로 거른 목록은 검증 불가)."""
    legacy = 0
    while legacy < len(entries) and entries[legacy].entry_hash is None:
        legacy += 1
    prev = GENESIS
    for i in range(legacy, len(entries)):
        e = entries[i]
        if e.entry_hash is None:
            return _broken(entries, legacy, i, "봉인 뒤에 해시 없는 항목이 끼어 있음")
        if e.prev_hash != prev:
            return _broken(entries, legacy, i, "직전 해시가 이어지지 않음 (삭제·순서 변경)")
        if entry_digest(prev, e) != e.entry_hash:
            return _broken(entries, legacy, i, "내용이 해시와 맞지 않음 (수정)")
        prev = e.entry_hash
    return ChainReport(total=len(entries), unsealed_legacy=legacy, sealed=len(entries) - legacy)


def _broken(entries: list[AuditLogEntry], legacy: int, i: int, reason: str) -> ChainReport:
    return ChainReport(
        total=len(entries),
        unsealed_legacy=legacy,
        sealed=len(entries) - legacy,
        broken_at=i,
        reason=reason,
    )


def main() -> int:
    """`python -m kic_proxy_agent.engine.audit_chain`: 설정된 저장소(DATABASE_URL 또는 로컬)의
    감사 로그 체인을 검증한다. 어긋나면 종료 코드 1."""
    from kic_proxy_agent.db import make_memory_store

    rep = verify_chain(make_memory_store().list_audit_logs())
    status = "정상" if rep.ok else f"변조 의심: {rep.broken_at}번째 항목 — {rep.reason}"
    print(
        f"감사 로그 {rep.total}건 (봉인 {rep.sealed}, 체인 도입 전 {rep.unsealed_legacy}): {status}"
    )
    return 0 if rep.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
