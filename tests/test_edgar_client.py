"""이슈 #5: EDGAR HTTP 클라이언트 테스트 (실제 SEC 접속 없음)."""

import itertools
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.edgar_client import (
    EdgarClient,
    EdgarError,
    HttpResponse,
    RateLimiter,
    validate_user_agent,
)
from tests.edgar_fakes import UA, FakeTransport
from tests.edgar_fakes import make_client as _client

# --- User-Agent ------------------------------------------------------------


@pytest.mark.parametrize("bad", [None, "", "noemail", "Team team@example.com"])
def test_user_agent_rejected(bad: str | None) -> None:
    with pytest.raises(EdgarError):
        validate_user_agent(bad)


def test_user_agent_sent_on_every_request(tmp_path: Path) -> None:
    url = "https://www.sec.gov/x.htm"
    t = FakeTransport({url: [HttpResponse(200, b"body")]})
    _client(tmp_path, t).get(url)
    assert t.calls[0][1]["User-Agent"] == UA


# --- 캐시 · 재시도 · 허용 주소 ------------------------------------------------


def test_cache_prevents_second_request(tmp_path: Path) -> None:
    url = "https://www.sec.gov/doc.htm"
    t = FakeTransport({url: [HttpResponse(200, b"<html>proxy</html>")]})
    c = _client(tmp_path, t)
    assert c.get(url) == c.get(url) == b"<html>proxy</html>"
    assert c.network_calls == 1


def test_retries_on_429_then_succeeds(tmp_path: Path) -> None:
    url = "https://www.sec.gov/r.htm"
    t = FakeTransport({url: [HttpResponse(429, b""), HttpResponse(200, b"ok")]})
    assert _client(tmp_path, t).get(url) == b"ok"
    assert len(t.calls) == 2


def test_gives_up_after_max_retries(tmp_path: Path) -> None:
    url = "https://www.sec.gov/down.htm"
    t = FakeTransport({url: [HttpResponse(503, b"")]})
    with pytest.raises(EdgarError):
        _client(tmp_path, t).get(url)
    assert len(t.calls) == 4  # 첫 요청 + 재시도 3회


def test_network_error_retried_then_reported(tmp_path: Path) -> None:
    def broken(url: str, headers: dict[str, str]) -> HttpResponse:
        raise OSError("connection refused")

    c = EdgarClient(
        user_agent=UA,
        cache_dir=tmp_path,
        transport=broken,
        rate_limiter=RateLimiter(sleep=lambda _: None),
        sleep=lambda _: None,
    )
    with pytest.raises(EdgarError, match="network error"):
        c.get("https://www.sec.gov/x.htm")
    assert c.network_calls == 4


def test_rejects_non_sec_host(tmp_path: Path) -> None:
    with pytest.raises(EdgarError):
        _client(tmp_path, FakeTransport({})).get("https://example.com/a")


# --- 속도 제한 ---------------------------------------------------------------


def test_rate_limiter_keeps_under_10_per_second() -> None:
    now = [0.0]
    slept: list[float] = []

    def sleep(sec: float) -> None:
        slept.append(sec)
        now[0] += sec

    rl = RateLimiter(clock=lambda: now[0], sleep=sleep)
    stamps = []
    for _ in range(11):
        rl.wait()
        stamps.append(now[0])
    assert stamps[-1] - stamps[0] >= 1.0  # 11번째 요청은 1초가 지난 뒤
    assert all(b - a >= 0.1 for a, b in itertools.pairwise(stamps))
