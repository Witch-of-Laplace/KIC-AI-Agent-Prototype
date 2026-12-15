"""원문 지문(sha256)으로 캐시 손상·원문 변경·같은 원문 재접수를 잡는다 (#186 #207).

1. EDGAR 캐시는 저장할 때 지문을 따로 남기고, 읽을 때 대조한다. 다르면 온라인은 다시 받고 오프라인은 멈춘다.
2. 대기열은 분석한 원문의 지문을 남긴다. 같은 접수번호를 다시 분석할 때 지문이 다르면 실패로 멈춘다.
3. 같은 회사의 다른 접수번호인데 원문 지문이 이미 분석한 것과 같으면 다시 분석하지 않는다.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.edgar_client import (
    CacheIntegrityError,
    HttpResponse,
    cache_only_transport,
    cache_path_for,
    digest_path_for,
)
from kic_proxy_agent.ingest.proxy_queue import DONE, FAILED, PENDING, ProxyQueue, check_source
from tests.edgar_fakes import FakeTransport, make_client
from tests.test_queue_autorun_207 import _cached_accession, _item
from tests.test_real_meeting_ui_185 import _deps, seeded_cache  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
from real_jobs import queue_job, run_queue

URL = "https://www.sec.gov/Archives/edgar/data/1/000000000126000001/def14a.htm"


def test_cache_write_records_digest_and_read_checks_it(tmp_path: Path) -> None:
    transport = FakeTransport({URL: [HttpResponse(200, b"original")]})
    client = make_client(tmp_path / "edgar", transport)
    assert client.get(URL) == b"original"
    digest = digest_path_for(client.cache_dir, URL)
    assert digest.read_text(encoding="utf-8").strip() == hashlib.sha256(b"original").hexdigest()

    # 캐시가 바뀌면(잘림·수정) 온라인에서는 다시 받아 덮어쓴다
    cache_path_for(client.cache_dir, URL).write_bytes(b"tampered")
    assert client.get(URL) == b"original"
    assert len(transport.calls) == 2
    assert client.integrity_refetches == 1

    # 오프라인 재생은 다시 받을 수 없으므로 멈춘다
    cache_path_for(client.cache_dir, URL).write_bytes(b"tampered")
    with pytest.raises(CacheIntegrityError, match="지문"):
        cache_only_transport(client.cache_dir)(URL, {})


def test_legacy_cache_without_digest_is_backfilled(tmp_path: Path) -> None:
    cache = tmp_path / "edgar"
    path = cache_path_for(cache, URL)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old cache")
    assert cache_only_transport(cache)(URL, {}).body == b"old cache"
    assert digest_path_for(cache, URL).exists()


def test_queue_records_filing_hash_and_stops_when_source_changed(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(acc)])
    deps = _deps(tmp_path)
    run_queue(
        [queue_job(i, offline=True, llm="mock") for i in q.pending()],
        q,
        cache_dir=seeded_cache,
        **deps,
    )
    first = q.items()[0]
    assert first.status == DONE and first.filing_hash and len(first.filing_hash) == 64

    # 같은 접수번호를 다시 분석하는데 원문 지문이 처음과 다르면 분석하지 않고 실패로 남긴다
    q.update(acc, status="대기", filing_hash="0" * 64)
    jobs = [queue_job(i, offline=True, llm="mock") for i in q.pending()]
    run_queue(jobs, q, cache_dir=seeded_cache, **deps)
    item = q.items()[0]
    assert item.status == FAILED and "원문이 바뀌었습니다" in item.error
    assert item.filing_hash == "0" * 64  # 처음 분석한 원문의 지문은 그대로 둔다


def test_same_source_under_new_accession_is_not_reanalyzed(
    seeded_cache: Path,  # noqa: F811
    tmp_path: Path,
) -> None:
    acc = _cached_accession(seeded_cache)
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item(acc)])
    deps = _deps(tmp_path)
    run_queue(
        [queue_job(i, offline=True, llm="mock") for i in q.pending()],
        q,
        cache_dir=seeded_cache,
        **deps,
    )
    done = q.items()[0]

    # 같은 회사의 이전 접수번호가 같은 원문(지문)으로 이미 분석됐다면, 그 실행 기록을 가리키고 끝낸다
    q.add([_item("0001234567-26-000777")])
    q.update("0001234567-26-000777", filing_hash=done.filing_hash)
    q.update("0001234567-26-000777", status=DONE, thread_id=done.thread_id)
    q.update(acc, status="대기")
    jobs = [queue_job(i, offline=True, llm="mock") for i in q.pending()]
    run_queue(jobs, q, cache_dir=seeded_cache, **deps)
    item = {i.accession_number: i for i in q.items()}[acc]
    assert item.status == DONE and item.duplicate_of == "0001234567-26-000777"
    assert item.thread_id == done.thread_id


H = "a" * 64


def _done(acc: str, cik: str, status: str = DONE, thread: str | None = "t-1"):
    item = _item(acc, cik=cik)
    item.status, item.thread_id, item.filing_hash = status, thread, H
    return item


def test_check_source_only_matches_same_company_finished_runs() -> None:
    me = _item("A", cik="0001234567")
    assert check_source([me, _done("B", "1234567")], "A", H).accession_number == "B"
    assert check_source([me, _done("B", "7654321")], "A", H) is None  # 다른 회사
    assert check_source([me, _done("B", "1234567", status=FAILED)], "A", H) is None
    assert check_source([me, _done("B", "1234567", thread=None)], "A", H) is None
    assert check_source([_done("B", "1234567")], "A", H) is None  # 대기열에 없는 접수번호


def test_accept_new_source_clears_hash_and_requeues(tmp_path: Path) -> None:
    q = ProxyQueue(tmp_path / "q.json")
    q.add([_item("A")])
    q.update("A", status=FAILED, error="원문이 바뀌었습니다", filing_hash=H)
    item = q.accept_new_source("A")
    assert item.status == PENDING and item.filing_hash is None and item.error is None
