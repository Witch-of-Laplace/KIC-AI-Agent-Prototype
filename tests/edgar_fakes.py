"""EDGAR 테스트용 가짜 전송·가짜 submissions (실제 공시 아님)."""

from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import EdgarClient, HttpResponse, RateLimiter

UA = "Dokseo Team dokseo@school.ac.kr"


class FakeTransport:
    def __init__(self, responses: dict[str, list[HttpResponse]]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, str]]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> HttpResponse:
        self.calls.append((url, headers))
        queue = self.responses.get(url)
        if not queue:
            return HttpResponse(404, b"")
        return queue.pop(0) if len(queue) > 1 else queue[0]


def make_client(tmp_path: Path, transport: FakeTransport) -> EdgarClient:
    return EdgarClient(
        user_agent=UA,
        cache_dir=tmp_path,
        transport=transport,
        rate_limiter=RateLimiter(sleep=lambda _: None),
        sleep=lambda _: None,
    )


def fake_submissions(cik: str, name: str, prefix: str = "26") -> dict:
    """가짜 회사 1곳: 8-K, DEFA14A, DEF 14A(올해), 10-K, DEF 14A(작년)."""
    acc = [f"000000000{i}-{prefix}-00000{i}" for i in range(5, 0, -1)]
    return {
        "cik": cik,
        "name": name,
        "tickers": [name[:3].upper()],
        "filings": {
            "recent": {
                "form": ["8-K", "DEFA14A", "DEF 14A", "10-K", "DEF 14A"],
                "accessionNumber": acc,
                "filingDate": [
                    "2026-04-20",
                    "2026-04-10",
                    "2026-04-01",
                    "2026-02-15",
                    "2025-04-01",
                ],
                "primaryDocument": [
                    "e8k.htm",
                    "defa.htm",
                    "def14a.htm",
                    "10k.htm",
                    "def14a_25.htm",
                ],
            },
            "files": [],
        },
    }
