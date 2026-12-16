"""EDGAR 수집 실행 명령 (로컬 PC에서 실행).

    uv run python -m kic_proxy_agent.ingest 320193 1045810 789019

- .env 또는 환경 변수 SEC_USER_AGENT="이름 이메일" 필요
- 원문은 data/cache/edgar/ 에 저장되고, 다시 실행하면 캐시를 쓴다

    uv run python -m kic_proxy_agent.ingest kic [--since 2024-01-01] [--no-map]
    uv run python -m kic_proxy_agent.ingest vote-results 320193 789019 [--since 2024-01-01]

- kic: KIC 13F-HR·N-PX 파싱 결과를 data/cache/kic/ 에 JSON으로 (CUSIP→CIK 실패는 unmatched)
- vote-results: 8-K Item 5.07 주총 결과(전년 보수 지지율)를 data/cache/kic/vote_results/ 에

    uv run python -m kic_proxy_agent.ingest batch samples.csv [--out data/cache/batch] [--force]
        [--offline] [--cache-dir data/cache/edgar]

- batch: 표본 목록(CSV/JSON: cik 또는 ticker, year)을 블록 1~4로 일괄 처리 (#28).
  회사별 결과·summary.json을 --out에 쓰고, 성공분은 다시 실행해도 캐시를 쓴다.
  온라인 실행은 공시 목록(submissions)까지 캐시에 남기므로, 파서를 고친 뒤
  `--offline --force`로 SEC 접속·SEC_USER_AGENT 없이 같은 표본을 다시 추출할 수 있다.
  `--kic-dir`(기본 data/cache/kic, 있을 때만)의 13F·N-PX·8-K 5.07 캐시를 사전 Tier 입력
  (보유 비중·전년 지지율·작년 KIC 투표)으로 연결한다. `--no-kic`이면 연결하지 않는다

    uv run python -m kic_proxy_agent.ingest precedents data/targets/pilot_15_2026.csv

    uv run python -m kic_proxy_agent.ingest queue [--since 2026-01-01] [--top 100] [--offline]

- queue: KIC 13F 최근 4분기 보유 회사 + N-PX 투표 회사(+ --extra-targets 외부 목록)마다 새 DEF 14A를
  찾아 대기열(data/runtime/proxy_queue.json, KIC_RUNTIME_DIR이 있으면 그 아래)에 넣는다.
  이미 넣은 접수번호는 건너뛴다 (#186, 하루 한 번)

- precedents: 표본(cik, meeting_date)마다 작년 KIC N-PX 투표 선례 → rules.yaml 조항(L1→L2→L3)을
  data/cache/kic/npx_*.json만으로 조회해 회사별 요약을 출력 (네트워크 없음, #19)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from kic_proxy_agent.engine.precedent_lookup import load_npx_records, lookup_precedents
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.ingest.batch import DEFAULT_BATCH_DIR, load_sample_list, run_batch
from kic_proxy_agent.ingest.edgar_client import (
    DEFAULT_CACHE_DIR,
    OFFLINE_USER_AGENT,
    EdgarClient,
    EdgarError,
    cache_only_transport,
    recording_transport,
)
from kic_proxy_agent.ingest.kic_context import load_kic_context
from kic_proxy_agent.ingest.kic_filings import KIC_CIK, load_kic_filings
from kic_proxy_agent.ingest.proxy_queue import (
    QUEUE_FILE,
    ProxyQueue,
    holding_targets,
    load_target_list,
    merge_targets,
    npx_targets,
    scan_new_proxies,
)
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


# Docker에서는 볼륨 경로를 환경 변수로 준다 (#189·#186): 컨테이너를 다시 만들어도 캐시가 남게
DEFAULT_OUT = Path(os.environ.get("KIC_FILINGS_DIR") or DEFAULT_CACHE_DIR.parent / "kic")
EDGAR_CACHE_DIR = Path(os.environ.get("KIC_EDGAR_CACHE_DIR") or DEFAULT_CACHE_DIR)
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


def _client_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--offline", action="store_true", help="캐시만 사용 (SEC 접속 없음)")
    parser.add_argument("--cache-dir", type=Path, default=EDGAR_CACHE_DIR)


def _batch_client(argv: list[str]) -> EdgarClient:
    """--offline이면 캐시만 읽고, 아니면 submissions까지 캐시에 남겨 다음 --offline 재생에 쓴다."""
    parser = argparse.ArgumentParser(add_help=False)
    _client_options(parser)
    args, _ = parser.parse_known_args(argv)
    if args.offline:
        transport = cache_only_transport(args.cache_dir)
        return EdgarClient(OFFLINE_USER_AGENT, cache_dir=args.cache_dir, transport=transport)
    return EdgarClient(cache_dir=args.cache_dir, transport=recording_transport(args.cache_dir))


def _batch(argv: list[str], client: EdgarClient) -> int:
    parser = argparse.ArgumentParser(description="평가 표본 일괄 수집·추출 (블록 1~4)")
    parser.add_argument("samples", type=Path, help="표본 목록 CSV/JSON (cik 또는 ticker, year)")
    parser.add_argument("--out", type=Path, default=DEFAULT_BATCH_DIR)
    parser.add_argument("--force", action="store_true", help="성공 캐시를 무시하고 다시 실행")
    parser.add_argument(
        "--kic-dir", type=Path, default=DEFAULT_OUT, help="13F·N-PX·8-K 5.07 캐시 (사전 Tier 입력)"
    )
    parser.add_argument("--no-kic", action="store_true", help="KIC 캐시를 연결하지 않음")
    _client_options(parser)  # 클라이언트는 main에서 _batch_client로 만든다
    args = parser.parse_args(argv)
    entries = load_sample_list(args.samples)
    if not args.offline:
        # 이사 겸직 문장의 상장사 판단(#150)에 쓰는 SEC 상장사 목록을 캐시에 받아 둔다
        try:
            load_ticker_ciks(client)
        except ERRORS as e:  # 목록이 없으면 문장 읽기만 빠진다 (표·라벨 추출은 그대로)
            print(f"[경고] SEC 상장사 목록을 받지 못함: {e}", file=sys.stderr)
    kic = load_kic_context(None if args.no_kic else args.kic_dir)
    print(kic.describe())
    provider = EdgarSecProvider(client, **kic.provider_kwargs())
    summary = run_batch(entries, provider, args.out, force=args.force)
    for row in summary["companies"]:
        cached = " (캐시)" if row["from_cache"] else ""
        if row["status"] == "ok":
            print(f"[OK] {row['key']} {row['meeting_id']}{cached}")
        else:
            tag = "실패" if row["status"] == "failed" else "부분"
            print(f"[{tag}] {row['key']}{cached}: {row['error']}", file=sys.stderr)
    print(
        f"합계 {summary['total']}곳 · 성공 {summary['ok']} · 부분 {summary['partial']} · "
        f"실패 {summary['failed']} · 캐시 재사용 {summary['from_cache']} → {args.out / 'summary.json'}"
    )
    return 1 if summary["failed"] else 0


def _precedents(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="작년 KIC N-PX 선례·조항 조회 (오프라인)")
    parser.add_argument("samples", type=Path, help="표본 목록 CSV/JSON (cik, meeting_date)")
    parser.add_argument("--npx-dir", type=Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--agenda-type", type=AgendaType, default=AgendaType.SAY_ON_PAY, choices=list(AgendaType)
    )
    args = parser.parse_args(argv)
    records = load_npx_records(args.npx_dir)
    if not records:
        print(f"[실패] {args.npx_dir}에 N-PX 레코드 없음 (ingest kic 먼저)", file=sys.stderr)
        return 1
    engine = RuleEngine()
    entries = load_sample_list(args.samples)
    queried = found = 0
    print("| CIK | 회사 | 주총일 | 작년 선례 (투표·상태·근거) | 조항 L1→L2→L3 |")
    print("|---|---|---|---|---|")
    for e in entries:
        if not e.ref.isdigit() or not e.meeting_date:
            print(f"[건너뜀] {e.ref}: cik·meeting_date 필요", file=sys.stderr)
            continue
        r = lookup_precedents(
            records, engine, cik=e.ref, agenda_type=args.agenda_type, meeting_date=e.meeting_date
        )
        queried += 1
        found += bool(r.precedents)
        name = r.precedents[0].company_name if r.precedents else "-"
        precs = (
            "; ".join(
                f"{p.year} {p.vote.value} {p.status.value} {','.join(p.evidence_ids)}"
                for p in r.precedents
            )
            or f"없음 ({'; '.join(r.warnings)})"
        )
        clauses = " → ".join(f"{c['level']}:{c['rule_id']}" for c in r.clauses) or "-"
        print(f"| {r.cik} | {name} | {e.meeting_date} | {precs} | {clauses} |")
    print(
        f"조회 {queried}/{len(entries)}곳 · 작년 선례 있음 {found} · 없음 {queried - found} "
        f"· 안건 유형 {args.agenda_type.value} · N-PX {len(records)}건"
    )
    return 0 if queried == len(entries) else 1


def _runtime_dir() -> Path:
    env = os.environ.get("KIC_RUNTIME_DIR")
    if env:
        return Path(env)
    # 화면(app/llm_mode.py runtime_dir)과 같은 기본 폴더: Mock 개발 기록은 따로 둔다
    base = DEFAULT_CACHE_DIR.parent.parent / "runtime"
    return base if os.environ.get("KIC_APP_LLM", "").strip().lower() == "mock" else base / "app"


def _queue(argv: list[str], client: EdgarClient) -> int:
    parser = argparse.ArgumentParser(
        description="13F 보유·N-PX 투표 회사의 새 DEF 14A → 분석 대기열 (#186)"
    )
    parser.add_argument("--since", required=True, help="이 날짜(YYYY-MM-DD) 이후 공시만")
    parser.add_argument(
        "--top", type=int, default=None, help="13F 비중 큰 회사 N곳만 (N-PX·외부 목록은 모두)"
    )
    parser.add_argument(
        "--kic-dir", type=Path, default=DEFAULT_OUT, help="13F 캐시 (ingest kic 결과)"
    )
    parser.add_argument("--queue", type=Path, default=None, help="대기열 파일 (기본 runtime 폴더)")
    parser.add_argument(
        "--lookback-quarters",
        type=int,
        default=4,
        help="최근 N개 분기 13F 보유 회사를 조회 (분기 중 매매로 최신 13F에서 빠진 회사 포함)",
    )
    parser.add_argument(
        "--no-npx", action="store_true", help="N-PX 투표 회사(13F에 없는 곳)를 더하지 않음"
    )
    parser.add_argument(
        "--extra-targets",
        type=Path,
        default=None,
        help="외부 주총 일정 목록 CSV (cik[,issuer_name,ticker]) — 수탁은행·의결권 플랫폼 피드",
    )
    _client_options(parser)  # 클라이언트는 main에서 _batch_client로 만든다
    args = parser.parse_args(argv)
    kic = load_kic_context(args.kic_dir)
    npx = [] if args.no_npx else npx_targets(kic.npx_records or [])
    extra = load_target_list(args.extra_targets) if args.extra_targets else []
    if not kic.holdings and not npx and not extra:
        print(f"[실패] 13F 캐시가 없습니다: {args.kic_dir} (먼저 `ingest kic`)", file=sys.stderr)
        return 1
    held, unmapped = holding_targets(
        kic.holdings or [], top=args.top, lookback_quarters=args.lookback_quarters
    )
    targets = merge_targets(held, npx, extra)
    if not targets:
        print(
            f"[실패] 13F·N-PX·외부 목록에 CIK가 연결된 종목이 없습니다 (13F CIK 미연결 {unmapped}행)",
            file=sys.stderr,
        )
        return 1
    by_source: dict[str, int] = {}
    for t in targets:
        by_source[t.source] = by_source.get(t.source, 0) + 1
    queue = ProxyQueue(args.queue or _runtime_dir() / QUEUE_FILE)
    result = scan_new_proxies(client, targets, queue, since=args.since)
    for item in result.added:
        print(
            f"[새 공시] {item.filing_date} {item.ticker or item.cik} {item.issuer_name} → {item.source_url}"
        )
    for err in result.errors:
        print(f"[조회 실패] {err}", file=sys.stderr)
    print(
        f"조회 {result.checked}곳 ({' · '.join(f'{k} {v}' for k, v in by_source.items())}, "
        f"13F CIK 미연결 {unmapped}행) · "
        f"새 공시 {len(result.added)}건 · 실패 {len(result.errors)}곳 · 대기열 {len(queue.items())}건 → {queue.path}"
    )
    return 1 if result.errors and not result.added and len(result.errors) == result.checked else 0


SUBCOMMANDS = {"kic": _kic, "vote-results": _vote_results, "batch": _batch, "queue": _queue}


def main(
    argv: list[str] | None = None,
    client: EdgarClient | None = None,
    figi: OpenFigiClient | None = None,
) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "precedents":  # 캐시만 읽으므로 SEC_USER_AGENT·EdgarClient 불필요
        try:
            return _precedents(argv[1:])
        except (ValueError, OSError) as e:
            print(f"[실패] {e}", file=sys.stderr)
            return 1
    if argv and argv[0] in SUBCOMMANDS:
        try:
            _load_dotenv()
            if client is not None:
                edgar = client
            elif argv[0] in ("batch", "queue"):
                edgar = _batch_client(argv[1:])
            else:
                edgar = EdgarClient()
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
