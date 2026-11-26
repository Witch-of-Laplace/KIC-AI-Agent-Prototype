"""이슈 #6: CUSIP → OpenFIGI → ticker → CIK 매핑 (가짜 전송, 네트워크 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.security_map import (
    COMPANY_TICKERS_URL,
    RATE_LIMIT_WAIT,
    OpenFigiClient,
    OpenFigiError,
    RateLimited,
    load_ticker_ciks,
    resolve_ciks,
)
from kic_proxy_agent.schemas import HoldingRecord
from tests.edgar_fakes import FakeTransport, make_client

# 합성 응답 — 실제 FIGI·티커 아님
FIGI = {
    "00000AA11": {
        "data": [{"ticker": "ALSY", "exchCode": "GR"}, {"ticker": "ALSY", "exchCode": "US"}]
    },
    "00000BB22": {"data": [{"ticker": "BTA/B", "exchCode": "US"}]},
    "00000CC33": {"warning": "No identifier found."},
}


class FakePost:
    def __init__(self) -> None:
        self.calls: list[tuple[list[dict], dict[str, str]]] = []

    def __call__(self, url: str, jobs: list[dict], headers: dict[str, str]) -> list[dict]:
        self.calls.append((jobs, headers))
        return [FIGI[j["idValue"]] for j in jobs]


def _holding(cusip: str) -> HoldingRecord:
    return HoldingRecord(
        cusip=cusip,
        issuer_name="X",
        value_usd_thousands=1,
        weight_bps=1,
        report_period="2025-06-30",
    )


def test_openfigi_batches_caches_and_prefers_us_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    post = FakePost()
    figi = OpenFigiClient(cache_path=tmp_path / "figi.json", post=post, sleep=lambda _: None)
    mapping = figi.map_cusips(["00000AA11", "00000BB22", "00000CC33"])
    assert mapping == {"00000AA11": "ALSY", "00000BB22": "BTA-B", "00000CC33": None}
    assert post.calls[0][0][0] == {"idType": "ID_CUSIP", "idValue": "00000AA11"}
    assert "X-OPENFIGI-APIKEY" not in post.calls[0][1]

    again = OpenFigiClient(cache_path=tmp_path / "figi.json", post=FakePost())
    assert again.map_cusips(["00000AA11"]) == {"00000AA11": "ALSY"}  # 캐시, 재요청 없음


def test_resolve_ciks_reports_unmatched(tmp_path: Path) -> None:
    tickers = {
        "0": {"cik_str": 1111, "ticker": "ALSY", "title": "ALPHA SYNTH"},
        "1": {"cik_str": 2222, "ticker": "BTA-B", "title": "BETA SYNTH"},
    }
    transport = FakeTransport(
        {COMPANY_TICKERS_URL: [HttpResponse(200, json.dumps(tickers).encode())]}
    )
    ciks = load_ticker_ciks(make_client(tmp_path / "edgar", transport))
    figi = OpenFigiClient(cache_path=tmp_path / "figi.json", post=FakePost(), sleep=lambda _: None)
    records = [_holding("00000AA11"), _holding("00000BB22"), _holding("00000CC33")]
    resolved, unmatched = resolve_ciks(records, figi, ciks)
    assert [(r.ticker, r.cik) for r in resolved] == [
        ("ALSY", "0000001111"),
        ("BTA-B", "0000002222"),
        (None, None),
    ]
    assert unmatched == ["00000CC33"]


def test_openfigi_retries_429_and_saves_cache_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENFIGI_API_KEY", raising=False)
    inner = FakePost()
    replies: list[object] = [RateLimited("429"), "ok", OpenFigiError("HTTP 500")]

    def post(url: str, jobs: list[dict], headers: dict[str, str]) -> list[dict]:
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return inner(url, jobs, headers)

    waits: list[float] = []
    cache = tmp_path / "figi.json"
    figi = OpenFigiClient(cache_path=cache, post=post, sleep=waits.append)
    figi.batch = 2
    with pytest.raises(OSError):  # 두 번째 배치 실패 → CLI는 OSError로 보고
        figi.map_cusips(["00000AA11", "00000BB22", "00000CC33"])
    assert RATE_LIMIT_WAIT in waits  # 429는 기다렸다 재시도
    # 첫 배치 결과는 캐시에 남아 다시 묻지 않는다
    assert json.loads(cache.read_text(encoding="utf-8")) == {
        "v2:ID_CUSIP:00000AA11": "ALSY",
        "v2:ID_CUSIP:00000BB22": "BTA-B",
    }


def test_cins_cusip_uses_id_cins_and_requeries_old_none_cache(tmp_path: Path) -> None:
    """해외 설립 발행사(CINS, 문자 시작)는 ID_CINS로 묻는다. 예전 ID_CUSIP 실패 캐시는 무시."""
    cache = tmp_path / "figi.json"
    cache.write_text('{"G0000AA11": null}', encoding="utf-8")  # 예전 실행이 남긴 실패
    calls: list[list[dict]] = []

    def post(url: str, jobs: list[dict], headers: dict[str, str]) -> list[dict]:
        calls.append(jobs)
        return [
            {"data": [{"ticker": "LNX", "exchCode": "US"}]}
            if j["idType"] == "ID_CINS"
            else {"warning": "No identifier found."}
            for j in jobs
        ]

    figi = OpenFigiClient(cache_path=cache, post=post, sleep=lambda _: None)
    assert figi.map_cusips(["g0000aa11", "000000AA1"]) == {"G0000AA11": "LNX", "000000AA1": None}
    assert [(j["idType"], j["idValue"]) for j in calls[0]] == [
        ("ID_CINS", "G0000AA11"),
        ("ID_CUSIP", "000000AA1"),
    ]


def test_non_us_listing_ticker_is_not_used() -> None:
    """OpenFIGI가 해외 거래소 티커만 주면 쓰지 않는다 (AvalonBay → 비엔나 'AVBC' = SEC의 다른 회사)."""
    from kic_proxy_agent.ingest.security_map import _pick_ticker

    vienna_only = {
        "data": [{"ticker": "AVBC", "exchCode": "AV"}, {"ticker": "AVB*", "exchCode": "MM"}]
    }
    assert _pick_ticker(vienna_only) is None
    nyse = {"data": [{"ticker": "AVBC", "exchCode": "AV"}, {"ticker": "LIN", "exchCode": "UN"}]}
    assert _pick_ticker(nyse) == "LIN"
    composite = {"data": [{"ticker": "X1", "exchCode": "UN"}, {"ticker": "LIN", "exchCode": "US"}]}
    assert _pick_ticker(composite) == "LIN"


def test_name_fallback_only_on_exact_unique_match() -> None:
    from kic_proxy_agent.ingest.security_map import normalize_issuer_name

    class _NoTicker:
        def map_cusips(self, cusips):
            return {c.upper(): None for c in cusips}

    names = {normalize_issuer_name("AvalonBay Communities Inc"): "0000915912"}
    recs = [_holding("053484101").model_copy(update={"issuer_name": "AVALONBAY COMMUNITIES, INC."})]
    out, unmatched = resolve_ciks(recs, _NoTicker(), {}, names)
    assert out[0].cik == "0000915912" and unmatched == []
    other = [_holding("000000ZZ9").model_copy(update={"issuer_name": "AVALON HOLDINGS CORP"})]
    out, unmatched = resolve_ciks(other, _NoTicker(), {}, names)
    assert out[0].cik is None and unmatched == ["000000ZZ9"]


def test_ambiguous_company_names_are_dropped(tmp_path: Path) -> None:
    import json as _json

    from kic_proxy_agent.ingest.security_map import load_name_ciks

    class _Client:
        def get(self, url: str) -> bytes:
            return _json.dumps(
                {
                    "0": {"cik_str": 1, "ticker": "AAA", "title": "Same Name Inc"},
                    "1": {"cik_str": 2, "ticker": "BBB", "title": "SAME NAME CORP"},
                    "2": {"cik_str": 3, "ticker": "CCC", "title": "Unique Co"},
                    "3": {"cik_str": 3, "ticker": "CCC-P", "title": "Unique Co"},
                }
            ).encode()

    names = load_name_ciks(_Client())  # type: ignore[arg-type]
    assert "SAME NAME" not in names and names["UNIQUE"] == "0000000003"
