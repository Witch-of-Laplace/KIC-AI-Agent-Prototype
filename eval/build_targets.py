"""이슈 #7·#8 일괄 생성 CLI: `data/cache/kic/` → 미국 재집계·대상 15곳·평가 표본·표본 100건 CSV.

로컬 실행 예시:
    uv run python -m kic_proxy_agent.ingest kic --since 2024-01-01
    uv run python -m eval.build_targets --year 2026
    uv run python -m kic_proxy_agent.ingest batch data/targets/pilot_15_2026.csv
    uv run python -m eval.build_targets --year 2026 --batch-dir data/cache/batch
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from eval.npx_matcher import (
    AgendaMatch,
    export_audit_sample_csv,
    filter_us_npx_records,
    match_npx_to_agendas,
    summarize_us_npx,
)
from eval.sample_selector import (
    select_eval_sample,
    select_pilot_targets,
    write_target_csv,
)
from kic_proxy_agent.schemas import HoldingRecord, MeetingBundle, NpxVoteRecord, normalize_cik

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KIC_DIR = ROOT / "data" / "cache" / "kic"
DEFAULT_TARGETS_DIR = ROOT / "data" / "targets"


def load_cached_kic_data(
    kic_dir: Path,
) -> tuple[list[HoldingRecord], list[NpxVoteRecord], dict[str, str]]:
    """`ingest kic`가 저장한 `13f_*.json`·`npx_*.json`에서 13F·N-PX·CIK→ticker 사전을 읽는다."""
    holdings: list[HoldingRecord] = []
    cik_tickers: dict[str, str] = {}
    for path in sorted(kic_dir.glob("13f_*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        for row in raw.get("holdings", []):
            h = HoldingRecord.model_validate(row)
            holdings.append(h)
            if h.cik and h.ticker:
                cik_tickers[normalize_cik(h.cik)] = h.ticker

    npx_records: list[NpxVoteRecord] = []
    for path in sorted(kic_dir.glob("npx_*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        for row in raw.get("records", []):
            npx_records.append(NpxVoteRecord.model_validate(row))
    return holdings, npx_records, cik_tickers


def _match_against_batch(us_records: list[NpxVoteRecord], batch_dir: Path) -> list[AgendaMatch]:
    by_cik: dict[str, list[NpxVoteRecord]] = {}
    for rec in us_records:
        if rec.cik:
            by_cik.setdefault(normalize_cik(rec.cik), []).append(rec)
    matches: list[AgendaMatch] = []
    for path in sorted(batch_dir.glob("*.meeting.json")):
        mtg = MeetingBundle.model_validate_json(path.read_text(encoding="utf-8"))
        recs = by_cik.get(normalize_cik(mtg.cik), [])
        if recs:
            matches.extend(match_npx_to_agendas(recs, mtg))
    return matches


def build_targets(
    *,
    kic_dir: Path = DEFAULT_KIC_DIR,
    out_dir: Path = DEFAULT_TARGETS_DIR,
    target_year: int = 2026,
    pilot_count: int = 15,
    seed: int = 2026,
    batch_dir: Path | None = None,
    audit_sample_size: int = 100,
) -> dict[str, Any]:
    """캐시된 KIC 13F·N-PX에서 #7 재집계·검수표와 #8 대상 15곳·평가 표본 CSV를 생성한다."""
    holdings, npx_records, cik_tickers = load_cached_kic_data(kic_dir)
    if not npx_records:
        raise FileNotFoundError(
            f"{kic_dir}에 npx_*.json 파일이 없습니다. 먼저 "
            "`uv run python -m kic_proxy_agent.ingest kic --since 2024-01-01`을 실행하세요."
        )

    us_records = filter_us_npx_records(npx_records, holdings=holdings)
    us_summary = summarize_us_npx(us_records)
    out_dir.mkdir(parents=True, exist_ok=True)

    summary_path = out_dir / "us_npx_summary.json"
    summary_payload = {
        "total_npx_records": len(npx_records),
        "us_npx_records": len(us_records),
        "holdings_records": len(holdings),
        "by_year_and_type": [
            {
                "filing_year": row.filing_year,
                "agenda_type": row.agenda_type.value,
                "total": row.total,
                "votes_for": row.votes_for,
                "votes_against": row.votes_against,
                "votes_abstain": row.votes_abstain,
                "against_rate_pct": row.against_rate_pct,
                "against_mgmt_count": row.against_mgmt_count,
            }
            for row in us_summary.values()
        ],
    }
    summary_path.write_text(
        json.dumps(summary_payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    eval_sel = select_eval_sample(
        us_records,
        target_year=target_year,
        seed=seed,
        cik_tickers=cik_tickers,
        holdings=holdings,
    )
    eval_csv = out_dir / f"eval_{target_year}.csv"
    eval_manifest = out_dir / f"eval_{target_year}.manifest.json"
    eval_sha = write_target_csv(eval_sel.rows, eval_csv, manifest_path=eval_manifest, seed=seed)

    pilot_rows = select_pilot_targets(
        us_records,
        holdings=holdings,
        target_year=target_year,
        count=pilot_count,
        cik_tickers=cik_tickers,
    )
    pilot_csv = out_dir / f"pilot_{pilot_count}_{target_year}.csv"
    pilot_manifest = out_dir / f"pilot_{pilot_count}_{target_year}.manifest.json"
    pilot_sha = write_target_csv(pilot_rows, pilot_csv, manifest_path=pilot_manifest, seed=seed)

    audit_csv: Path | None = None
    audit_count = 0
    if batch_dir is not None and batch_dir.is_dir():
        matches = _match_against_batch(us_records, batch_dir)
        if matches:
            audit_csv = out_dir / f"npx_audit_{audit_sample_size}.csv"
            picked = export_audit_sample_csv(
                matches, audit_csv, sample_size=audit_sample_size, seed=seed
            )
            audit_count = len(picked)

    return {
        "us_npx_records": len(us_records),
        "summary_path": str(summary_path),
        "eval_csv": str(eval_csv),
        "eval_rows": len(eval_sel.rows),
        "eval_against": eval_sel.against_count,
        "eval_for_sampled": eval_sel.for_sampled_count,
        "eval_sha256": eval_sha,
        "pilot_csv": str(pilot_csv),
        "pilot_rows": len(pilot_rows),
        "pilot_sha256": pilot_sha,
        "audit_csv": str(audit_csv) if audit_csv else None,
        "audit_rows": audit_count,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="#7 미국 N-PX 재집계·검수표 & #8 대상 15곳·평가 표본 CSV 생성"
    )
    parser.add_argument("--kic-dir", type=Path, default=DEFAULT_KIC_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_TARGETS_DIR)
    parser.add_argument("--year", type=int, default=2026)
    parser.add_argument("--pilot-count", type=int, default=15)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument(
        "--batch-dir",
        type=Path,
        default=None,
        help="ingest batch 출력 폴더(지정 시 *.meeting.json과 N-PX를 매칭해 검수 CSV 생성)",
    )
    parser.add_argument("--audit-size", type=int, default=100)
    args = parser.parse_args(argv)
    try:
        res = build_targets(
            kic_dir=args.kic_dir,
            out_dir=args.out_dir,
            target_year=args.year,
            pilot_count=args.pilot_count,
            seed=args.seed,
            batch_dir=args.batch_dir,
            audit_sample_size=args.audit_size,
        )
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"[실패] {exc}", file=sys.stderr)
        return 1

    print(f"[#7 재집계] 미국 N-PX {res['us_npx_records']}건 → {res['summary_path']}")
    print(
        f"[#8 평가표본] {res['eval_rows']}곳(반대 {res['eval_against']} + 찬성 {res['eval_for_sampled']}) "
        f"→ {res['eval_csv']}"
    )
    print(f"[#8 대상15곳] {res['pilot_rows']}곳 → {res['pilot_csv']}")
    if res["audit_csv"]:
        print(f"[#7 검수표] {res['audit_rows']}건 → {res['audit_csv']}")
    print(f"다음 실행: uv run python -m kic_proxy_agent.ingest batch {res['pilot_csv']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
