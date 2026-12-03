"""실기업 표본 일괄 완주 (#30) + 데모 캐시 저장 (#34) — 네트워크·LLM 키 없이 캐시만 사용.

  python scripts/run_real_15.py                                  # pilot 15곳, 결과표 출력
  python scripts/run_real_15.py --demo-cache data/cache/demo     # + Block 12 승인 대기 상태를 데모 캐시로
  LLM_BACKEND=claude_cli python scripts/run_real_15.py --llm real  # 실모델(구독 CLI), 회사별 비용 출력
  LLM_BACKEND=claude_cli python scripts/run_real_15.py --llm real --live-agenda-types say_on_pay

회사마다 run_real_meeting.run_meeting(기본 Mock LLM, 데모 자동 승인·선례 제외)을 돌고
회사별 진단 JSON({ticker}_diagnostics.json)을 함께 남긴다.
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
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import AgendaAnalysisResult, AgendaItem, AgendaType, MeetingBundle
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider

DEFAULT_TARGETS = ROOT / "data" / "targets" / "pilot_15_2026.csv"
DEFAULT_BATCH_DIR = ROOT / "data" / "cache" / "batch"


def parse_live_agenda_types(raw: str | None) -> frozenset[AgendaType] | None:
    """쉼표 구분 안건 유형 문자열을 AgendaType 집합으로 파싱한다."""
    if raw is None:
        return None
    valid = {t.value: t for t in AgendaType}
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    invalid = [tok for tok in tokens if tok.lower() not in valid]
    if invalid:
        raise ValueError(
            f"지원하지 않는 안건 유형: {', '.join(invalid)} (가능: {', '.join(sorted(valid))})"
        )
    if not tokens:
        raise ValueError(
            f"유효한 안건 유형을 1개 이상 지정해야 합니다 (가능: {', '.join(sorted(valid))})"
        )
    return frozenset(valid[tok.lower()] for tok in tokens)


def _agenda_from_call(args: tuple[Any, ...], kwargs: dict[str, Any]) -> AgendaItem:
    return args[0] if args else kwargs["agenda"]


class _SelectiveAgendaLLM:
    """지정한 안건 유형만 실 LLM으로 돌리고 나머지는 Mock으로 처리하는 래퍼 (#150).

    주총 단위 Block 11 Synthesis는 대상 안건 유형이 1건 이상 포함된 주총에서만 실 LLM을 호출한다.
    """

    def __init__(
        self,
        live: Any,
        live_types: frozenset[AgendaType],
        *,
        mock: MockAgentLLMClient | None = None,
    ) -> None:
        self.live = live
        self.live_types = frozenset(live_types)
        self.mock = mock or MockAgentLLMClient()

    @property
    def cost_tracker(self) -> Any:
        return getattr(self.live, "cost_tracker", None)

    @property
    def max_retries(self) -> int:
        # 그래프(_call_llm)는 max_retries > 1인 클라이언트에 바깥 재시도를 붙이지 않는다.
        # 위임하지 않으면 실 클라이언트 자체 재시도 3회 x 그래프 재시도 3회 = 최대 9회 실호출이 된다.
        return int(getattr(self.live, "max_retries", 0) or 0)

    def _client_for(self, agenda: AgendaItem) -> Any:
        return self.live if agenda.agenda_type in self.live_types else self.mock

    def plan_investigation(self, *args: Any, **kwargs: Any) -> Any:
        return self._client_for(_agenda_from_call(args, kwargs)).plan_investigation(*args, **kwargs)

    def draft_votes(self, *args: Any, **kwargs: Any) -> Any:
        return self._client_for(_agenda_from_call(args, kwargs)).draft_votes(*args, **kwargs)

    def audit_draft(self, *args: Any, **kwargs: Any) -> Any:
        return self._client_for(_agenda_from_call(args, kwargs)).audit_draft(*args, **kwargs)

    def check_meeting_synthesis(
        self,
        meeting: MeetingBundle,
        agenda_results: dict[str, AgendaAnalysisResult],
    ) -> Any:
        has_live = any(r.agenda.agenda_type in self.live_types for r in agenda_results.values())
        client = self.live if has_live else self.mock
        return client.check_meeting_synthesis(meeting, agenda_results)


@dataclass
class CompanyRun:
    ticker: str
    cik: str
    finished: bool = False  # 산출물(결재 요약·투표 지시)까지 나옴
    tiers: Counter = field(default_factory=Counter)  # 확정 Tier -> 안건 수
    gate_passed: bool | None = None
    notes: list[str] = field(default_factory=list)
    demo_cache: Path | None = None
    diagnostics_path: Path | None = None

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
    run.diagnostics_path = _write_diagnostics(out_dir, run, res, llm=llm)
    if demo_dir is not None and res.approval_state is not None:
        run.demo_cache = save_cache(
            demo_dir / f"real_{run.ticker or run.cik}.json",
            res.approval_state,
            source=_CACHE_SOURCES[_llm_mode(llm)],
            meeting_ref=run.cik,
        )
    return run


_CACHE_SOURCES = {
    "mock": "real-offline-mock-llm",
    "partial_real": "real-offline-partial-real-llm",
    "real": "real-offline-real-llm",
}


def _llm_mode(llm: Any | None) -> str:
    if llm is None:
        return "mock"
    return "partial_real" if isinstance(llm, _SelectiveAgendaLLM) else "real"


def _sample_agreement(drafts: list[Any]) -> float:
    if not drafts:
        return 1.0
    return round(Counter(d.recommended_vote for d in drafts).most_common(1)[0][1] / len(drafts), 4)


def _cost_diagnostics(llm: Any | None) -> dict[str, Any] | None:
    tracker = getattr(llm, "cost_tracker", None)
    if tracker is None:
        return None
    summary = dict(tracker.summary())
    by_op: dict[str, dict[str, Any]] = {}
    for r in tracker.records() if hasattr(tracker, "records") else ():
        b = by_op.setdefault(
            r.operation,
            {
                "calls": 0,
                "live_calls": 0,
                "cache_hits": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        b["calls"] += 1
        if r.cached:
            b["cache_hits"] += 1
        elif r.provider != "mock":
            b["live_calls"] += 1
        b["input_tokens"] += r.input_tokens
        b["output_tokens"] += r.output_tokens
        b["cost_usd"] = round(b["cost_usd"] + r.cost_usd, 8)
    summary["by_operation"] = by_op
    return summary


def _write_diagnostics(
    out_dir: Path, run: CompanyRun, res: rrm.RunResult, *, llm: Any | None
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    agenda_results: dict[str, AgendaAnalysisResult] = res.state.get("agenda_results", {})
    synthesis = res.state.get("synthesis")
    mode = _llm_mode(llm)
    live_types = (
        sorted(t.value for t in llm.live_types) if isinstance(llm, _SelectiveAgendaLLM) else None
    )

    agendas_diag = []
    for aid, r in sorted(agenda_results.items()):
        ag_live = (
            r.agenda.agenda_type in llm.live_types
            if isinstance(llm, _SelectiveAgendaLLM)
            else llm is not None
        )
        claims = r.selected_draft.claims
        agendas_diag.append(
            {
                "agenda_id": aid,
                "agenda_type": r.agenda.agenda_type.value,
                "title": r.agenda.title,
                "llm_mode": "live" if ag_live else "mock",
                "pre_tier": int(r.pre_tier.pre_tier),
                "final_tier": int(r.final_tier),
                "recommended_vote": r.selected_draft.recommended_vote.value,
                "engagement_flag": bool(r.selected_draft.engagement_flag),
                "confidence": round(float(r.audit.confidence), 4),
                "audit_passed": bool(r.audit.passed),
                "audit_failure_type": r.audit.failure_type.value,
                "replan_count": int(r.replan_count),
                "draft_sample_count": len(r.draft_samples),
                "sample_agreement": _sample_agreement(r.draft_samples),
                "claims_count": len(claims),
                "evidence_id_count": sum(len(c.evidence_ids) for c in claims),
                "rule_id_count": sum(len(c.rule_ids) for c in claims),
                "evidence_count": len(r.evidences),
                "judgment_deferred": bool(r.judgment_deferred),
                "tier_escalation_reasons": list(r.tier_escalation_reasons),
            }
        )

    body = {
        "ticker": run.ticker,
        "cik": run.cik,
        "meeting_id": res.bundle.meeting_id,
        "company_name": res.bundle.company_name,
        "meeting_date": res.bundle.meeting_date,
        "finished": run.finished,
        "gate_passed": run.gate_passed,
        "llm_mode": mode,
        "live_agenda_types": live_types,
        "cost": _cost_diagnostics(llm),
        "synthesis": (
            {
                "has_contradiction": bool(synthesis.has_contradiction),
                "issue_ids": [i.issue_id for i in synthesis.issues],
                "recheck_agenda_ids": list(synthesis.recheck_agenda_ids),
            }
            if synthesis is not None
            else None
        ),
        "agendas": agendas_diag,
    }
    path = out_dir / f"{run.ticker or run.cik}_diagnostics.json"
    path.write_text(json.dumps(body, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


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
        "--live-agenda-types",
        type=str,
        default=None,
        help=(
            "실 LLM(--llm real)을 적용할 안건 유형 쉼표 구분 필터 "
            "(예: say_on_pay,shareholder_proposal). 비우면 전 안건 실 LLM"
        ),
    )
    ap.add_argument(
        "--kic-dir",
        type=Path,
        default=ROOT / "data" / "cache" / "kic",
        help="13F·N-PX·8-K 5.07 캐시 (사전 Tier 입력, 없으면 연결 안 함)",
    )
    ap.add_argument("--no-kic", action="store_true", help="KIC 캐시를 연결하지 않음")
    args = ap.parse_args(argv)
    try:
        live_types = parse_live_agenda_types(args.live_agenda_types)
    except ValueError as exc:
        ap.error(str(exc))
    if live_types is not None and args.llm != "real":
        ap.error("--live-agenda-types는 --llm real과 함께 사용해야 합니다.")
    partial_live_types = (
        live_types if (live_types is not None and live_types < frozenset(AgendaType)) else None
    )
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
        llm: Any | None = None
        if args.llm == "real":
            from kic_proxy_agent.llm import RealAgentLLMClient

            real_llm = RealAgentLLMClient()  # 회사마다 새 CostTracker -> 회사별 비용
            llm = (
                _SelectiveAgendaLLM(real_llm, partial_live_types)
                if partial_live_types is not None
                else real_llm
            )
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
    if args.llm == "mock":
        label = "Mock(키 없음)"
    elif partial_live_types is not None:
        label = f"Real({','.join(sorted(t.value for t in partial_live_types))})"
    else:
        label = "Real"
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
