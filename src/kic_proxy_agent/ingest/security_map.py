"""CUSIP → (OpenFIGI) → ticker → (SEC company_tickers.json) → CIK 매핑 (이슈 #6).

- OpenFIGI: POST /v3/mapping, 키 없으면 요청당 10건·분당 25회 (키는 OPENFIGI_API_KEY, 선택)
- 결과는 JSON 파일에 캐시해 같은 CUSIP을 다시 묻지 않는다 ("못 찾음"도 None으로 캐시)
- 매칭 실패는 값을 만들지 않고 None으로 남겨 호출부가 보고한다.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel

from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR, EdgarClient
from kic_proxy_agent.schemas import normalize_cik

OPENFIGI_URL = "https://api.openfigi.com/v3/mapping"
COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
DEFAULT_FIGI_CACHE = DEFAULT_CACHE_DIR.parent / "openfigi" / "cusip_ticker.json"

Post = Callable[[str, list[dict[str, str]], dict[str, str]], list[dict[str, Any]]]
R = TypeVar("R", bound=BaseModel)


RATE_LIMIT_RETRIES = 3
RATE_LIMIT_WAIT = 60.0  # OpenFIGI 레이트리밋 창(분 단위)


class OpenFigiError(OSError):
    """OpenFIGI 요청 실패 (CLI가 OSError로 잡아 [실패]로 보고)."""


class RateLimited(OpenFigiError):
    """HTTP 429 — 잠시 뒤 재시도한다."""


def httpx_post(url: str, jobs: list[dict[str, str]], headers: dict[str, str]) -> list[dict]:
    import httpx  # sec 선택 의존성: 실제 호출 때만 필요

    try:
        resp = httpx.post(url, json=jobs, headers=headers, timeout=30)
    except httpx.HTTPError as e:
        raise OpenFigiError(f"OpenFIGI 요청 실패: {e}") from e
    if resp.status_code == 429:
        raise RateLimited("OpenFIGI 429 (레이트리밋)")
    if resp.status_code >= 400:
        raise OpenFigiError(f"OpenFIGI HTTP {resp.status_code}")
    return resp.json()


def normalize_ticker(ticker: str) -> str:
    """OpenFIGI 'BRK/B'·'BRK.B' → SEC 'BRK-B'."""
    return ticker.strip().upper().replace("/", "-").replace(".", "-")


# 미국 거래소 코드 (US=복합, UN=NYSE, UW/UQ=Nasdaq, UA=NYSE American, UR=NYSE Arca 등)
US_EXCH_CODES = frozenset({"US", "UN", "UW", "UQ", "UA", "UR", "UP", "UV", "UF", "UD"})


def _pick_ticker(result: dict[str, Any]) -> str | None:
    """미국 거래소 티커만 쓴다. 해외 거래소 티커는 SEC 티커와 겹쳐 엉뚱한 회사가 될 수 있다.

    예: AvalonBay(053484101)는 OpenFIGI에 비엔나 'AVBC'만 오는데, SEC 'AVBC'는 Avidia Bancorp.
    """
    data = [d for d in result.get("data", []) if d.get("ticker")]
    best = next((d for d in data if d.get("exchCode") == "US"), None) or next(
        (d for d in data if d.get("exchCode") in US_EXCH_CODES), None
    )
    return normalize_ticker(best["ticker"]) if best else None


def id_type(cusip: str) -> str:
    """첫 글자가 문자면 CINS(해외 설립 발행사: Linde G54950103 등), 숫자면 CUSIP.

    OpenFIGI는 CINS를 ID_CUSIP으로 보내면 "No identifier found"를 돌려준다.
    """
    return "ID_CINS" if cusip[:1].isalpha() else "ID_CUSIP"


def _cache_key(cusip: str) -> str:
    # v2: 미국 거래소만 고르도록 바뀐 뒤의 캐시 (예전 해외 티커 캐시는 다시 묻는다)
    return f"v2:{id_type(cusip)}:{cusip}"


class OpenFigiClient:
    def __init__(
        self,
        cache_path: Path = DEFAULT_FIGI_CACHE,
        post: Post = httpx_post,
        api_key: str | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cache_path = cache_path
        self.post = post
        self.api_key = api_key or os.environ.get("OPENFIGI_API_KEY")
        self._sleep = sleep
        self.batch = 100 if self.api_key else 10
        self.interval = 60 / 250 if self.api_key else 60 / 25
        self.cache: dict[str, str | None] = (
            json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        )

    def map_cusips(self, cusips: Iterable[str]) -> dict[str, str | None]:
        wanted = list(dict.fromkeys(c.upper() for c in cusips))
        todo = [c for c in wanted if _cache_key(c) not in self.cache]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-OPENFIGI-APIKEY"] = self.api_key
        for n, i in enumerate(range(0, len(todo), self.batch)):
            if n:
                self._sleep(self.interval)
            chunk = todo[i : i + self.batch]
            jobs = [{"idType": id_type(c), "idValue": c} for c in chunk]
            for cusip, result in zip(chunk, self._post_retrying(jobs, headers), strict=True):
                self.cache[_cache_key(cusip)] = _pick_ticker(result)
            self._save()  # 배치마다 저장: 중간에 실패해도 앞서 받은 매핑은 남는다
        return {c: self.cache[_cache_key(c)] for c in wanted}

    def _post_retrying(self, jobs: list[dict[str, str]], headers: dict[str, str]) -> list[dict]:
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            try:
                return self.post(OPENFIGI_URL, jobs, headers)
            except RateLimited:
                if attempt == RATE_LIMIT_RETRIES:
                    raise
                self._sleep(RATE_LIMIT_WAIT)
        raise AssertionError("unreachable")

    def _save(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(self.cache, indent=1), encoding="utf-8")


def load_ticker_ciks(client: EdgarClient) -> dict[str, str]:
    """SEC company_tickers.json → {ticker: 10자리 CIK} (원문은 EdgarClient 캐시)."""
    raw = json.loads(client.get(COMPANY_TICKERS_URL))
    return {normalize_ticker(r["ticker"]): normalize_cik(str(r["cik_str"])) for r in raw.values()}


_NAME_DROP = re.compile(
    r"\b(?:THE|INC|INCORPORATED|CORP|CORPORATION|CO|COMPANY|LTD|LIMITED|PLC|LLC|LP|NV|SA|AG|HOLDINGS?)\b"
)


def normalize_issuer_name(name: str) -> str:
    """'AVALONBAY COMMUNITIES, INC.' == 'AvalonBay Communities Inc' (법인 접미사·구두점 무시)."""
    s = re.sub(r"[^A-Z0-9 ]", " ", name.upper().replace("&", " AND "))
    return " ".join(_NAME_DROP.sub(" ", s).split())


def load_name_ciks(client: EdgarClient) -> dict[str, str]:
    """company_tickers.json 회사명 → CIK. 같은 이름이 다른 CIK 여럿이면 넣지 않는다(모호)."""
    raw = json.loads(client.get(COMPANY_TICKERS_URL))
    seen: dict[str, set[str]] = {}
    for r in raw.values():
        key = normalize_issuer_name(r.get("title", ""))
        if key:
            seen.setdefault(key, set()).add(normalize_cik(str(r["cik_str"])))
    return {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}


def resolve_ciks(
    records: list[R],
    figi: OpenFigiClient,
    ticker_ciks: dict[str, str],
    name_ciks: dict[str, str] | None = None,
) -> tuple[list[R], list[str]]:
    """cusip이 있는 레코드에 ticker·cik를 채운다. CIK까지 못 찾은 CUSIP 목록을 함께 돌려준다.

    미국 티커가 없으면 `name_ciks`(SEC 회사명)와 발행사 이름이 정확히 같을 때만 CIK를 붙인다.
    """
    tickers = figi.map_cusips(r.cusip for r in records if getattr(r, "cusip", None))
    out: list[R] = []
    unmatched: list[str] = []
    for r in records:
        cusip = getattr(r, "cusip", None)
        key = cusip.upper() if cusip else None  # map_cusips는 대문자 키로 저장한다 (#72)
        ticker = tickers.get(key) if key else None
        cik = ticker_ciks.get(ticker) if ticker else None
        if cik is None and ticker is None and name_ciks:
            cik = name_ciks.get(normalize_issuer_name(getattr(r, "issuer_name", "") or ""))
        if key and cik is None and key not in unmatched:
            unmatched.append(key)
        update: dict[str, str | None] = {"cik": cik or getattr(r, "cik", None)}
        if "ticker" in type(r).model_fields:
            update["ticker"] = ticker
        out.append(r.model_copy(update=update))
    return out, unmatched
