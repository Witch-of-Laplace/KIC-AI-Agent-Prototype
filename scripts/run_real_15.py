"""실기업 표본 일괄 완주 (#30) + 데모 캐시 저장 (#34) — 네트워크·LLM 키 없이 캐시만 사용.

  python scripts/run_real_15.py                                  # pilot 15곳, 결과표 출력
  python scripts/run_real_15.py --demo-cache data/cache/demo     # + Block 12 승인 대기 상태를 데모 캐시로
  LLM_BACKEND=claude_cli python scripts/run_real_15.py --llm real  # 실모델(구독 CLI), 회사별 비용 출력

회사마다 run_real_meeting.run_meeting(Mock LLM, 데모 자동 승인·선례 제외)을 돈다.
수집은 오프라인 EDGAR 캐시만 쓴다: 공시 목록(submissions)이 캐시에 있으면 그대로, 없으면
일괄 수집 결과(data/cache/batch/{cik}_{year}.json)의 원문 주소로 캐시된 DEF 14A 원문을 다시 파싱한다.
어느 단계든 예외가 나면 회사 전체를 Tier 1(사람 직접 검토)로 남기고 다음 회사로 간다.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT / "src", ROOT / "scripts", ROOT / "app"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import run_real_meeting as rrm
from demo_cache import save_cache

from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR, EdgarError
from kic_proxy_agent.ingest.kic_context import KicContext, load_kic_context
from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError
from kic_proxy_agent.schemas import MeetingBundle
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider

DEFAULT_TARGETS = ROOT / "data" / "targets" / "pilot_15_2026.csv"
DEFAULT_BATCH_DIR = ROOT / "data" / "cache" / "batch"


@dataclass
class CompanyRun:
    ticker: str
    cik: str
    finished: bool = False  # 산출물(결재 요약·투표 지시)까지 나옴
    tiers: Counter = field(default_factory=Counter)  # 확정 Tier -> 안건 수
    gate_passed: bool | None = None
    notes: list[str] = field(default_factory=list)
    demo_cache: Path | None = None

    @property
    def tier1_fallback(self) -> bool:
        return not self.finished


def load_bundle(provider: EdgarSecProvider, row: dict, batch_dir: Path) -> MeetingBundle:
    """submissions 캐시가 있으면 정식 경로, 없으면 일괄 수집 메타 + 캐시 원문으로 bundle."""
    cik = str(int(row["cik"]))
    try:
        return provider.fetch_meeting(cik, meeting_date=row.get("meeting_date") or None)
    except EdgarError:
        meta_path = batch_dir / f"{cik}_{row['year']}.json"
        if not meta_path.exists():
            raise
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not meta.get("filing_url"):
            raise LookupError(f"{meta_path.name}에 DEF 14A 원문 주소가 없음") from None
        return provider.fetch_cached_def14a(
            cik,
            source_url=meta["filing_url"],
            company_name=meta.get("company_name") or row.get("company_name", ""),
            ticker=meta.get("ticker") or row.get("ticker", ""),
            meeting_date=row.get("meeting_date") or None,
        )


def run_company(
    row: dict,
    *,
    cache_dir: Path,
    batch_dir: Path,
    out_dir: Path,
    demo_dir: Path | None,
    llm: Any | None = None,
    kic: KicContext | None = None,
) -> CompanyRun:
    run = CompanyRun(ticker=row.get("ticker", ""), cik=str(int(row["cik"])))
    try:
        provider = EdgarSecProvider(
            rrm.make_client(cache_dir, offline=True), **(kic.provider_kwargs() if kic else {})
        )
        bundle = load_bundle(provider, row, batch_dir)
        with tempfile.TemporaryDirectory() as mem:
            res = rrm.run_meeting(
                provider,
                run.cik,
                out_dir=out_dir,
                auto_approve_demo=True,
                memory_dir=Path(mem),
                bundle=bundle,
                llm=llm,
            )
    except ClaudeCLIQuotaError:
        raise
    except Exception as e:  # noqa: BLE001 — 회사 하나의 실패는 Tier 1로 남기고 일괄 실행을 계속
        run.notes.append(f"Tier 1 전체(사람 직접 검토): {type(e).__name__}: {e}")
        _write_tier1(out_dir, run)
        return run

    qg = res.state.get("quality_gate")
    run.gate_passed = qg.passed if qg is not None else None
    if qg is not None and not qg.passed:
        run.notes += [r[:160] for r in qg.reasons]
    run.notes += [w[:160] for w in res.warnings]
    if res.deliverable is not None:
        run.finished = True
        run.tiers = Counter(r.final_tier for r in res.deliverable.voting_instructions)
    else:
        run.notes.append("Tier 1 전체(사람 직접 검토): 산출물 없음 — 승인 대기에서 멈춤")
        _write_tier1(out_dir, run)
    if demo_dir is not None and res.approval_state is not None:
        cache_source = "real-offline-real-llm" if llm is not None else "real-offline-mock-llm"
        run.demo_cache = save_cache(
            demo_dir / f"real_{run.ticker or run.cik}.json",
            res.approval_state,
            source=cache_source,
            meeting_ref=run.cik,
        )
    return run


def _write_tier1(out_dir: Path, run: CompanyRun) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    body = {"ticker": run.ticker, "cik": run.cik, "final_tier": 1, "notes": run.notes}
    path = out_dir / f"{run.ticker or run.cik}_tier1.json"
    path.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")


def tier_text(run: CompanyRun) -> str:
    if run.tier1_fallback:
        return "전체 Tier 1"
    return " ".join(f"T{t}×{n}" for t, n in sorted(run.tiers.items()))


def markdown_table(runs: list[CompanyRun]) -> str:
    lines = ["| company | finished | tiers | gate | notes |", "|---|---|---|---|---|"]
    for r in runs:
        gate = {True: "pass", False: "fail", None: "-"}[r.gate_passed]
        note = "; ".join(r.notes[:2]).replace("|", "/")
        lines.append(
            f"| {r.ticker} | {'Y' if r.finished else 'Tier1'} | {tier_text(r)} | {gate} | {note} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--targets", type=Path, default=DEFAULT_TARGETS)
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    ap.add_argument("--batch-dir", type=Path, default=DEFAULT_BATCH_DIR)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "outputs" / "real15")
    ap.add_argument("--demo-cache", type=Path, default=None, help="승인 대기 상태 저장 폴더")
    ap.add_argument(
        "--llm", choices=("mock", "real"), default="mock", help="real: RealAgentLLMClient(캐시)"
    )
    ap.add_argument("--limit", type=int, default=None, help="앞 N개 회사만 실행 (스모크 테스트용)")
    ap.add_argument(
        "--tickers",
        type=str,
        default=None,
        help="실행할 티커 쉼표 구분 필터 (예: TMO,AMD,AAPL)",
    )
    ap.add_argument(
        "--kic-dir",
        type=Path,
        default=ROOT / "data" / "cache" / "kic",
        help="13F·N-PX·8-K 5.07 캐시 (사전 Tier 입력, 없으면 연결 안 함)",
    )
    ap.add_argument("--no-kic", action="store_true", help="KIC 캐시를 연결하지 않음")
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")

    with args.targets.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    if args.tickers:
        wanted = {t.strip().upper() for t in args.tickers.split(",") if t.strip()}
        rows = [r for r in rows if r.get("ticker", "").strip().upper() in wanted]
    if args.limit is not None:
        rows = rows[: max(0, args.limit)]
    dirs = {"cache_dir": args.cache_dir, "batch_dir": args.batch_dir, "out_dir": args.out_dir}
    kic = load_kic_context(None if args.no_kic else args.kic_dir)
    print(kic.describe(), flush=True)
    runs, costs = [], []
    quota_err: ClaudeCLIQuotaError | None = None
    for row in rows:
        llm = None
        if args.llm == "real":
            from kic_proxy_agent.llm import RealAgentLLMClient

            llm = RealAgentLLMClient()  # 회사마다 새 CostTracker -> 회사별 비용
        try:
            runs.append(run_company(row, **dirs, demo_dir=args.demo_cache, llm=llm, kic=kic))
        except ClaudeCLIQuotaError as exc:
            quota_err = exc
            print(
                f"\n[한도 중단] {row.get('ticker') or row.get('cik')} 실행 중 Claude 구독 한도 도달: {exc}\n"
                f"완료 {len(runs)}/{len(rows)}곳 — 이미 완료된 호출은 data/cache/llm/에 캐시되었습니다. "
                "한도 초기화 후 동일 명령을 재실행하면 캐시 히트로 이어서 진행됩니다.",
                file=sys.stderr,
                flush=True,
            )
            break
        if llm is not None:
            sm = llm.cost_tracker.summary()
            costs.append(sm)
            print(
                f"[{runs[-1].ticker}] calls {sm['total_calls']} (live {sm['live_calls']},"
                f" cache {sm['cache_hits']}, mock {sm['mock_calls']}) tokens"
                f" {sm['input_tokens']}+{sm['output_tokens']}"
                f" ${sm['total_cost_usd']:.4f} KRW {sm['total_cost_krw']:,.0f}",
                flush=True,
            )
    if runs:
        print(markdown_table(runs))
    done = sum(r.finished for r in runs)
    label = "Mock(키 없음)" if args.llm == "mock" else "Real"
    print(
        f"\n완주 {done}/{len(runs)} (전체 대상 {len(rows)}) · Tier 1 대체 {len(runs) - done} · LLM={label}"
    )
    if costs:
        usd = sum(sm["total_cost_usd"] for sm in costs)
        print(f"API 정가 환산 합계 ${usd:.4f} · 주총당 평균 ${usd / len(costs):.4f}")
    if args.demo_cache is not None:
        print(
            f"데모 캐시 {sum(r.demo_cache is not None for r in runs)}/{len(runs)} -> {args.demo_cache}"
        )
    return 2 if quota_err is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
