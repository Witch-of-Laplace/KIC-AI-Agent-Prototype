"""EDGAR 수집 실행 명령 (로컬 PC에서 실행).

    uv run python -m kic_proxy_agent.ingest 320193 1045810 789019

- .env 또는 환경 변수 SEC_USER_AGENT="이름 이메일" 필요
- 원문은 data/cache/edgar/ 에 저장되고, 다시 실행하면 캐시를 쓴다

    uv run python -m kic_proxy_agent.ingest kic [--since 2024-01-01] [--no-map]
    uv run python -m kic_proxy_agent.ingest vote-results 320193 789019 [--since 2024-01-01]

- kic: KIC 13F-HR·N-PX 파싱 결과를 data/cache/kic/ 에 JSON으로 (CUSIP→CIK 실패는 unmatched)
- vote-results: 8-K Item 5.07 주총 결과(전년 보수 지지율)를 data/cache/kic/vote_results/ 에
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR, EdgarClient, EdgarError
from kic_proxy_agent.ingest.kic_filings import KIC_CIK, load_kic_filings
from kic_proxy_agent.ingest.security_map import OpenFigiClient, load_ticker_ciks, resolve_ciks
from kic_proxy_agent.ingest.vote_results import load_vote_results
from kic_proxy_agent.schemas import AgendaType
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider


def _load_dotenv(path: Path = Path(".env")) -> None:
    """SEC_USER_AGENT만 .env에서 읽는다 (값은 출력하지 않음)."""
    if "SEC_USER_AGENT" in os.environ or not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "SEC_USER_AGENT":
            os.environ["SEC_USER_AGENT"] = value.strip().strip('"').strip("'")


DEFAULT_OUT = DEFAULT_CACHE_DIR.parent / "kic"
ERRORS = (EdgarError, LookupError, ValueError, KeyError, OSError, ET.ParseError)


def _dump(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=1, default=lambda m: m.model_dump())
    path.write_text(text, encoding="utf-8")


def _kic(argv: list[str], client: EdgarClient, figi: OpenFigiClient | None = None) -> int:
    parser = argparse.ArgumentParser(description="KIC 13F-HR·N-PX 적재")
    parser.add_argument("--cik", default=KIC_CIK)
    parser.add_argument("--since", default="2024-01-01")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--no-map", action="store_true", help="OpenFIGI CUSIP 매핑 생략")
    args = parser.parse_args(argv)
    loaded = load_kic_filings(client, args.cik, since=args.since)
    ciks = None
    if args.no_map:
        figi = None
    else:
        figi, ciks = figi or OpenFigiClient(), load_ticker_ciks(client)
    for r in loaded.thirteen_f:
        unmatched: list[str] = []
        if figi and ciks is not None:
            r.holdings, unmatched = resolve_ciks(r.holdings, figi, ciks)
        _dump(args.out / f"13f_{r.report_period}.json", {**vars(r), "unmatched": unmatched})
        print(f"[13F] {r.report_period} {len(r.holdings)}종목 | 매핑 실패 {len(unmatched)}")
    for n in loaded.npx:
        unmatched = []
        if figi and ciks is not None:
            n.records, unmatched = resolve_ciks(n.records, figi, ciks)
        _dump(args.out / f"npx_{n.filing_year}.json", {**vars(n), "unmatched": unmatched})
        print(f"[N-PX] {n.filing_year} {len(n.records)}건 | 제외 {len(n.skipped)}")
    for line in loaded.failed:
        print(f"[실패] {line}", file=sys.stderr)
    print(
        f"13F {len(loaded.thirteen_f)}건 · N-PX {len(loaded.npx)}건 · "
        f"실패 {len(loaded.failed)}건 → {args.out}"
    )
    return 1 if loaded.failed else 0


def _vote_results(argv: list[str], client: EdgarClient) -> int:
    parser = argparse.ArgumentParser(description="8-K Item 5.07 주총 결과 적재")
    parser.add_argument("ciks", nargs="+")
    parser.add_argument("--since", default="2024-01-01")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT / "vote_results")
    args = parser.parse_args(argv)
    failed = 0
    for cik in args.ciks:
        try:
            results = load_vote_results(client, cik, since=args.since)
        except ERRORS as e:
            failed += 1
            print(f"[실패] {cik}: {e}", file=sys.stderr)
            continue
        _dump(args.out / f"{cik}.json", vars(results))
        sop = sum(r.agenda_type is AgendaType.SAY_ON_PAY for r in results.results)
        print(f"[OK] {cik} 결과 {len(results.results)}건 · 제외 표 {len(results.skipped)}개")
        if not sop:
            print(f"[경고] {cik}: say-on-pay 결과 0건 (skipped 확인)", file=sys.stderr)
    return 1 if failed else 0


SUBCOMMANDS = {"kic": _kic, "vote-results": _vote_results}


def main(
    argv: list[str] | None = None,
    client: EdgarClient | None = None,
    figi: OpenFigiClient | None = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in SUBCOMMANDS:
        try:
            _load_dotenv()
            edgar = client or EdgarClient()
            if argv[0] == "kic":
                return _kic(argv[1:], edgar, figi)
            return SUBCOMMANDS[argv[0]](argv[1:], edgar)
        except ERRORS as e:
            print(f"[실패] {e}", file=sys.stderr)
            return 1
    parser = argparse.ArgumentParser(description="SEC EDGAR DEF 14A 수집")
    parser.add_argument("ciks", nargs="+", help="수집할 회사 CIK (숫자)")
    args = parser.parse_args(argv)

    try:
        _load_dotenv()
        provider = EdgarSecProvider(client or EdgarClient())
    except (EdgarError, OSError, UnicodeDecodeError) as e:
        print(f"[설정 오류] {e}", file=sys.stderr)
        return 2

    failed = 0
    for cik in args.ciks:
        try:
            bundle = provider.fetch_meeting(cik)
            extra = provider.find_additional_filings(bundle.meeting_id)
            print(
                f"[OK] {bundle.cik} {bundle.company_name} ({bundle.ticker or '-'}) | "
                f"DEF 14A {bundle.filing_hash[:12]}… | 추가 공시 {len(extra)}건 | {bundle.filing_url}"
            )
        except ERRORS as e:
            failed += 1
            print(f"[실패] {cik}: {e}", file=sys.stderr)
    print(f"네트워크 요청 {provider.client.network_calls}회 (캐시 적중분 제외)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
