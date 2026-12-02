"""실기업 1건: EDGAR 수집(캐시) → 블록 1~13 → 결재 요약 MD·투표 지시 CSV (이슈 #30).

  uv run python scripts/run_real_meeting.py --ticker AAPL                 # 온라인, 응답을 캐시에 남김
  uv run python scripts/run_real_meeting.py --ticker AAPL --offline       # 캐시만 사용 (네트워크 없음)
  ... --auto-approve-demo                                                  # 데모 사유로 전 안건 승인

LLM은 Mock(기존 meeting_graph 그대로)이다. 투표를 제출하지 않고 파일만 쓴다.
--auto-approve-demo가 없으면 Block 12 승인 대기에서 멈추고 검토 대기 목록(JSON)만 쓴다.
데모 승인은 사유를 '데모 사유'로 적고 선례에서 제외(excluded)해 사람이 검토한 선례로 확정되지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from langgraph.types import Command

from kic_proxy_agent.engine.approval import render_vote_instruction_csv
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.meeting_graph import build_meeting_graph
from kic_proxy_agent.ingest.edgar_client import (
    DEFAULT_CACHE_DIR,
    OFFLINE_USER_AGENT,
    EdgarClient,
    EdgarError,
    cache_only_transport,
    recording_transport,
    urllib_transport,
)
from kic_proxy_agent.ingest.security_map import load_ticker_ciks, normalize_ticker
from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.schemas import FinalDeliverable, HumanAction, HumanDecision, MeetingBundle
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider

DEMO_REVIEWER = "데모 자동 승인 (실제 담당자 검토 아님)"
DEMO_RATIONALE = (
    "데모 사유: 오프라인 관통 시연용 자동 승인 — 실제 담당자 검토가 아니며 선례로 쓰지 않음"
)
MAX_APPROVAL_ROUNDS = 5


class MeetingRunError(RuntimeError):
    """그래프를 끝까지 돌릴 수 없는 실데이터 상태 (원인 메시지 포함)."""


class _FetchedProvider:
    """이미 받은 bundle을 그래프에 넘기는 SecIngestionProvider (같은 실행에서 재수집 없음)."""

    def __init__(self, provider: EdgarSecProvider, bundle: MeetingBundle) -> None:
        self.provider = provider
        self.bundle = bundle

    def fetch_meeting(self, meeting_ref: str) -> MeetingBundle:
        return self.bundle

    def check_additional_filings(self, meeting_id: str) -> list[str]:
        return self.provider.check_additional_filings(meeting_id, self.bundle)


@dataclass
class RunResult:
    bundle: MeetingBundle
    state: dict
    warnings: list[str] = field(default_factory=list)
    deliverable: FinalDeliverable | None = None
    written: list[Path] = field(default_factory=list)
    approval_state: dict | None = None  # 첫 Block 12 승인 대기 상태 (데모 캐시용, #34)


def make_client(
    cache_dir: Path, *, offline: bool, transport: Callable | None = None
) -> EdgarClient:
    """--offline이면 캐시만 읽고, 아니면 받은 응답(submissions 포함)을 캐시에 남긴다."""
    if offline:
        return EdgarClient(
            user_agent=OFFLINE_USER_AGENT,
            cache_dir=cache_dir,
            transport=cache_only_transport(cache_dir),
        )
    return EdgarClient(
        cache_dir=cache_dir,
        transport=recording_transport(cache_dir, transport or urllib_transport),
    )


def resolve_cik(client: EdgarClient, *, cik: str | None, ticker: str | None) -> str:
    if cik:
        return str(int(cik))
    t = normalize_ticker(ticker or "")
    ciks = load_ticker_ciks(client)
    if t not in ciks:
        raise MeetingRunError(f"ticker {t}의 CIK를 company_tickers.json에서 찾지 못함")
    return ciks[t]


def demo_decisions(state: dict) -> list[dict]:
    """승인 대기 안건 전부를 Agent 초안·확정 Tier 그대로 승인 (Tier 하향·표 변경 없음)."""
    pending = state["__interrupt__"][0].value["pending_agendas"]
    return [
        HumanDecision(
            agenda_id=p["agenda_id"],
            reviewer=DEMO_REVIEWER,
            action=HumanAction.APPROVE,
            rationale=DEMO_RATIONALE,
            exclude_from_precedent=True,
        ).model_dump(mode="json")
        for p in pending
    ]


def _write(out_dir: Path, name: str, data: bytes) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / name
    path.write_bytes(data)
    return path


def run_meeting(
    provider: EdgarSecProvider,
    cik: str,
    *,
    out_dir: Path,
    year: int | None = None,
    auto_approve_demo: bool = False,
    memory_dir: Path | None = None,
    llm: Any | None = None,
    bundle: MeetingBundle | None = None,
) -> RunResult:
    """`bundle`을 주면 다시 수집하지 않는다 (submissions 없는 오프라인 원문 경로, #30)."""
    bundle = bundle or provider.fetch_meeting(cik, year=year)
    warnings = list(provider.agenda_warnings.get(bundle.meeting_id, []))
    report = provider.pretier_reports.get(bundle.meeting_id)
    if report is not None:
        warnings += report.warnings
    if not bundle.agendas:
        raise MeetingRunError(f"{bundle.meeting_id}: DEF 14A에서 안건을 만들지 못함 {warnings}")
    if not bundle.meeting_date:
        # Block 13이 meeting_date[:4]로 선례 연도를 만든다 (#53). 접수일로 대신하지 않는다.
        raise MeetingRunError(
            f"{bundle.meeting_id}: 원문에서 주총일을 찾지 못해 Block 13 선례 연도를 정할 수 없음 (#53)"
        )

    graph = build_meeting_graph(
        sec_provider=_FetchedProvider(provider, bundle),
        rule_engine=RuleEngine(),
        llm=llm or MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=memory_dir or out_dir / "memory"),
    )
    cfg = {"configurable": {"thread_id": f"real-{bundle.meeting_id}"}}

    def invoke(arg: Any) -> dict:
        # 그래프 내부 예외(#53 날짜 파싱 등)도 회사 단위 실패로 바꿔 일괄 실행을 멈추지 않게 한다
        try:
            return graph.invoke(arg, config=cfg)
        except ClaudeCLIQuotaError:
            raise
        except Exception as e:
            raise MeetingRunError(
                f"{bundle.meeting_id}: 그래프 실행 실패 ({type(e).__name__}: {e})"
            ) from e

    state = invoke({"meeting_ref": cik, "user_goal": f"{bundle.company_name} 주총 안건 검토"})
    result = RunResult(bundle=bundle, state=state, warnings=warnings)
    stem = bundle.meeting_id

    for _ in range(MAX_APPROVAL_ROUNDS):
        pending = state.get("__interrupt__")
        if not pending:
            break
        payload = pending[0].value
        if payload.get("type") == "human_approval" and result.approval_state is None:
            result.approval_state = state
        if payload.get("type") != "human_approval" or not auto_approve_demo:
            # 담당자 질문·승인 대기: 사람 답을 지어내지 않고 대기 목록만 남긴다
            body = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
            result.written.append(_write(out_dir, f"{stem}_pending.json", body.encode("utf-8")))
            result.state = state
            return result
        state = invoke(Command(resume=demo_decisions(state)))
    result.state = state

    deliverable = state.get("deliverable")
    if deliverable is None:
        raise MeetingRunError(f"{stem}: 승인 {MAX_APPROVAL_ROUNDS}회 안에 산출물이 나오지 않음")
    result.deliverable = deliverable
    md = deliverable.executive_summary_md.encode("utf-8")
    # utf-8-sig: Excel 한글, 줄바꿈은 렌더러가 CRLF로 쓴다 (run_demo.py와 같은 형식)
    csv = render_vote_instruction_csv(deliverable).encode("utf-8-sig")
    result.written += [
        _write(out_dir, f"{stem}_summary.md", md),
        _write(out_dir, f"{stem}_voting_instructions.csv", csv),
    ]
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    who = ap.add_mutually_exclusive_group(required=True)
    who.add_argument("--cik")
    who.add_argument("--ticker")
    ap.add_argument("--year", type=int, help="DEF 14A 접수 연도 (기본: 최신)")
    ap.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    ap.add_argument("--offline", action="store_true", help="캐시만 사용 (네트워크 없음)")
    ap.add_argument("--out-dir", type=Path, default=ROOT / "outputs" / "real")
    ap.add_argument(
        "--auto-approve-demo",
        action="store_true",
        help="데모 사유로 전 안건 승인 (선례 제외). 없으면 승인 대기 목록만 씀",
    )
    args = ap.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):  # cp949 콘솔에서 원문 기호(—)로 죽지 않게
        sys.stdout.reconfigure(errors="replace")

    try:
        client = make_client(args.cache_dir, offline=args.offline)
        cik = resolve_cik(client, cik=args.cik, ticker=args.ticker)
        res = run_meeting(
            EdgarSecProvider(client),
            cik,
            out_dir=args.out_dir,
            year=args.year,
            auto_approve_demo=args.auto_approve_demo,
        )
    except (MeetingRunError, LookupError, EdgarError) as e:
        print(f"[중단] {e}", file=sys.stderr)
        return 2

    b = res.bundle
    print(
        f"{b.company_name} ({b.ticker}) {b.meeting_date} · 안건 {len(b.agendas)}건 · {b.meeting_id}"
    )
    for w in res.warnings:
        print(f"  경고: {w}")
    for aid, r in sorted(res.state.get("agenda_results", {}).items()):
        print(
            f"- {aid} {r.agenda.title[:60]} | 사전 Tier {int(r.pre_tier.pre_tier)}"
            f" {r.pre_tier.triggered_rule_ids} -> {int(r.final_tier)}"
            f" | 초안 {r.selected_draft.recommended_vote.value.upper()}"
        )
    status = "산출물" if res.deliverable else "승인 대기 (--auto-approve-demo 없음)"
    print(f"{status}: {[str(p) for p in res.written]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
