"""이슈 #17: 2024~25 N-PX × XBRL/SCT 데이터 기반 L2 보수 반대 임계값(`ceo_pay_yoy_pct`) 역추정.

평가 누수 방지를 위해 `train_years`에 2026년 이상이 포함되면 즉시 거부하고,
보정 결과와 출처 공시 ID(`source_ids`)를 `config/rules.yaml` 갱신용 리포트로 반환한다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any

from kic_proxy_agent.ingest.comp_extract import fiscal_year_of
from kic_proxy_agent.schemas import HoldingRecord, NpxVoteRecord, VoteChoice, normalize_cik

DEFAULT_CANDIDATE_THRESHOLDS: tuple[float, ...] = (
    10.0,
    15.0,
    20.0,
    25.0,
    30.0,
    35.0,
    40.0,
    50.0,
    60.0,
    75.0,
)
_PEO_TOTAL_TAG = "ecd:PeoTotalCompAmt"
_CO_TSR_TAG = "ecd:TotalShareholderRtnAmt"
_PEER_TSR_TAG = "ecd:PeerGroupTotalShareholderRtnAmt"
_INDIV_AXIS = "ecd:IndividualAxis"


@dataclass(frozen=True)
class HistoricalCompCase:
    """2024~25 보수 안건 1건의 N-PX 투표 정답 + XBRL/SCT 보수 YoY 결합 레코드."""

    cik: str
    filing_year: int
    ceo_pay_yoy_pct: float
    tsr_below_peer: bool
    kic_vote: VoteChoice
    source_accession_number: str = ""
    xbrl_tag: str = _PEO_TOTAL_TAG


@dataclass(frozen=True)
class PvpYearSnapshot:
    """DEF 14A Inline XBRL Pay-versus-Performance 1개 회계연도 추출 결과 (#17)."""

    fiscal_year: int
    end_date: str
    peo_total_usd: float
    peo_prev_usd: float
    ceo_pay_yoy_pct: float
    company_tsr_amt: float
    peer_tsr_amt: float
    tsr_below_peer: bool
    source_accession_number: str = ""
    peo_member: str | None = None


@dataclass(frozen=True)
class ThresholdCandidate:
    """후보 `ceo_pay_yoy_pct` 임계값의 L2-COMP-01 재현 성능."""

    ceo_pay_yoy_pct: float
    true_positives: int
    false_positives: int
    false_negatives: int
    recall_pct: float
    precision_pct: float
    f1_pct: float
    flag_rate_pct: float


@dataclass(frozen=True)
class L2CalibrationReport:
    """#17 L2 보수 반대 임계값 역추정 결과 (`config/rules.yaml` L2-COMP-01 반영용)."""

    train_years: tuple[int, ...]
    total_cases: int
    against_count: int
    recommended_ceo_pay_yoy_pct: float
    best_candidate: ThresholdCandidate
    candidates: tuple[ThresholdCandidate, ...]
    source_ids: tuple[str, ...]


def _check_train_years(train_years: tuple[int, ...]) -> tuple[int, ...]:
    if not train_years:
        raise ValueError("보정 대상 연도(train_years)가 최소 1개 이상 필요합니다")
    if any(y >= 2026 for y in train_years):
        raise ValueError(f"평가 연도(2026+) 데이터 누수 금지: train_years={train_years}")
    return tuple(sorted(set(train_years)))


def _eval_threshold(cases: list[HistoricalCompCase], threshold: float) -> ThresholdCandidate:
    tp = fp = fn = flagged = 0
    for c in cases:
        pred_against = c.ceo_pay_yoy_pct >= threshold and c.tsr_below_peer
        actual_against = c.kic_vote is VoteChoice.AGAINST
        if pred_against:
            flagged += 1
        if pred_against and actual_against:
            tp += 1
        elif pred_against and not actual_against:
            fp += 1
        elif not pred_against and actual_against:
            fn += 1
    recall = (tp / (tp + fn) * 100.0) if (tp + fn) else 0.0
    precision = (tp / (tp + fp) * 100.0) if (tp + fp) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0
    flag_rate = (flagged / len(cases) * 100.0) if cases else 0.0
    return ThresholdCandidate(
        ceo_pay_yoy_pct=threshold,
        true_positives=tp,
        false_positives=fp,
        false_negatives=fn,
        recall_pct=round(recall, 2),
        precision_pct=round(precision, 2),
        f1_pct=round(f1, 2),
        flag_rate_pct=round(flag_rate, 2),
    )


def calibrate_l2_comp_threshold(
    cases: list[HistoricalCompCase],
    *,
    train_years: tuple[int, ...] = (2024, 2025),
    candidate_thresholds: tuple[float, ...] = DEFAULT_CANDIDATE_THRESHOLDS,
    max_flag_rate_pct: float = 60.0,
) -> L2CalibrationReport:
    """2024~25년 데이터만으로 `L2-COMP-01`의 `ceo_pay_yoy_pct` 임계값을 역추정한다."""
    years = _check_train_years(train_years)
    if not candidate_thresholds:
        raise ValueError("후보 임계값이 최소 1개 이상 필요합니다")

    year_set = set(years)
    train = [c for c in cases if c.filing_year in year_set]
    if not train:
        raise ValueError(f"train_years={train_years}에 해당하는 보정 표본이 없습니다")

    evaluated = tuple(_eval_threshold(train, th) for th in sorted(candidate_thresholds))
    feasible = [c for c in evaluated if c.flag_rate_pct <= max_flag_rate_pct] or list(evaluated)
    best = max(feasible, key=lambda c: (c.f1_pct, c.recall_pct, -c.flag_rate_pct))
    sources = tuple(sorted({c.source_accession_number for c in train if c.source_accession_number}))
    return L2CalibrationReport(
        train_years=years,
        total_cases=len(train),
        against_count=sum(c.kic_vote is VoteChoice.AGAINST for c in train),
        recommended_ceo_pay_yoy_pct=best.ceo_pay_yoy_pct,
        best_candidate=best,
        candidates=evaluated,
        source_ids=sources,
    )


def _put_latest(bucket: dict[int, tuple[str, float]], yr: int, end_d: str, val: float) -> None:
    prev = bucket.get(yr)
    if prev is None or end_d >= prev[0]:
        bucket[yr] = (end_d, val)


def _pct(curr: float, prev: float) -> float:
    return round(((curr - prev) / prev) * 100.0, 2)


def _accession_from_url(url: str) -> str:
    acc = url.rstrip("/").split("/")[-2] if url.count("/") >= 2 else ""
    return f"{acc[:10]}-{acc[10:12]}-{acc[12:]}" if (acc.isdigit() and len(acc) == 18) else ""


def extract_pvp_xbrl_series(
    parsed: Any, *, source_accession_number: str = ""
) -> list[PvpYearSnapshot]:
    """DEF 14A Inline XBRL(`ecd:*`)에서 동일 PEO 연속 2개년 YoY와 누적 TSR 시계열을 추출한다."""
    co_tsr: dict[int, tuple[str, float]] = {}
    peer_tsr: dict[int, tuple[str, float]] = {}
    peo_by_member: dict[str | None, dict[int, tuple[str, float]]] = {}

    for fact in parsed.ecd_facts():
        if fact.value is None or fact.context_ref not in parsed.contexts:
            continue
        ctx = parsed.contexts[fact.context_ref]
        end_d = (ctx.end_date or ctx.instant or "").strip()
        yr = fiscal_year_of(end_d)
        if yr is None:
            continue
        dims, val = ctx.dims or {}, float(fact.value)
        if fact.name == _CO_TSR_TAG and not dims:
            _put_latest(co_tsr, yr, end_d, val)
        elif fact.name == _PEER_TSR_TAG and not dims:
            _put_latest(peer_tsr, yr, end_d, val)
        elif fact.name == _PEO_TOTAL_TAG and set(dims) <= {_INDIV_AXIS}:
            _put_latest(peo_by_member.setdefault(dims.get(_INDIV_AXIS), {}), yr, end_d, val)

    out: list[PvpYearSnapshot] = []
    for yr in sorted(set(co_tsr) & set(peer_tsr)):
        # PEO 교체 연도(같은 해 양수 보수 PEO가 2명 이상)는 부분 재임 왜곡 방지를 위해 제외
        active = [m for m, yrs in peo_by_member.items() if yr in yrs and yrs[yr][1] > 0]
        if len(active) != 1:
            continue
        member = active[0]
        yrs = peo_by_member[member]
        if (yr - 1) not in yrs or yrs[yr - 1][1] <= 0:
            continue
        peo_end, curr_v = yrs[yr]
        prev_v = yrs[yr - 1][1]
        co_end, co_val = co_tsr[yr]
        peer_val = peer_tsr[yr][1]
        out.append(
            PvpYearSnapshot(
                fiscal_year=yr,
                end_date=min(peo_end, co_end) if peo_end[:4] == co_end[:4] else co_end,
                peo_total_usd=curr_v,
                peo_prev_usd=prev_v,
                ceo_pay_yoy_pct=_pct(curr_v, prev_v),
                company_tsr_amt=co_val,
                peer_tsr_amt=peer_val,
                tsr_below_peer=co_val < peer_val,
                source_accession_number=source_accession_number,
                peo_member=member,
            )
        )
    return out


def _cik_from_html_name(path: Path) -> str | None:
    m = re.search(r"(?<!\d)(\d{2,10})(?!\d)", path.stem)
    return normalize_cik(m.group(1)) if m else None


def load_pvp_series_from_caches(
    *,
    html_dir: Path | None = None,
    batch_dir: Path | None = None,
    edgar_cache_dir: Path | None = None,
) -> dict[str, list[PvpYearSnapshot]]:
    """로컬 DEF 14A HTML 또는 `batch_dir`+`edgar_cache_dir`에서 CIK별 PvP XBRL 시계열을 모은다."""
    from kic_proxy_agent.ingest.def14a_parser import parse_def14a

    merged: dict[str, dict[int, PvpYearSnapshot]] = {}

    def _add(cik: str, raw_html: bytes, acc: str) -> None:
        bucket = merged.setdefault(cik, {})
        for snap in extract_pvp_xbrl_series(parse_def14a(raw_html), source_accession_number=acc):
            prev = bucket.get(snap.fiscal_year)
            if prev is None or (not prev.source_accession_number and snap.source_accession_number):
                bucket[snap.fiscal_year] = snap

    if batch_dir and edgar_cache_dir and batch_dir.is_dir():
        for mp in sorted(batch_dir.glob("*.json")):
            if mp.name.endswith(".meeting.json") or mp.name == "summary.json":
                continue
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            cik_raw, url = str(meta.get("cik") or ""), str(meta.get("filing_url") or "")
            if cik_raw.isdigit() and url:
                key = hashlib.sha256(url.encode()).hexdigest()
                cached = edgar_cache_dir / key[:2] / key
                if cached.is_file():
                    _add(normalize_cik(cik_raw), cached.read_bytes(), _accession_from_url(url))

    if html_dir and html_dir.is_dir():
        for hpath in sorted(html_dir.glob("*.htm*")):
            if cik := _cik_from_html_name(hpath):
                _add(cik, hpath.read_bytes(), "")

    return {cik: [v[y] for y in sorted(v)] for cik, v in sorted(merged.items()) if v}


def build_historical_comp_cases(
    npx_records: list[NpxVoteRecord],
    pvp_by_cik: dict[str, list[PvpYearSnapshot]],
    *,
    train_years: tuple[int, ...] = (2024, 2025),
    holdings: list[HoldingRecord] | None = None,
) -> tuple[list[HistoricalCompCase], dict[str, int]]:
    """2024~25 미국 연례 Say-on-Pay N-PX와 주총일 직전 회계연도 XBRL PvP를 누수 없이 결합한다."""
    from eval.npx_matcher import filter_us_npx_records, is_annual_say_on_pay

    year_set = set(_check_train_years(train_years))
    dedup: dict[tuple[str, int], NpxVoteRecord] = {}
    for rec in filter_us_npx_records(npx_records, holdings=holdings):
        if (
            not rec.cik
            or rec.filing_year not in year_set
            or not is_annual_say_on_pay(rec)
            or rec.kic_vote not in (VoteChoice.FOR, VoteChoice.AGAINST)
        ):
            continue
        key = (normalize_cik(rec.cik), rec.filing_year)
        prev = dedup.get(key)
        if prev is None or (
            prev.kic_vote is not VoteChoice.AGAINST and rec.kic_vote is VoteChoice.AGAINST
        ):
            dedup[key] = rec

    cases: list[HistoricalCompCase] = []
    skipped_no_pvp = skipped_no_fy = 0
    for (cik, fy), rec in sorted(dedup.items()):
        snaps = pvp_by_cik.get(cik)
        if not snaps:
            skipped_no_pvp += 1
            continue
        try:
            m_date = date.fromisoformat(rec.meeting_date)
        except ValueError:
            skipped_no_fy += 1
            continue
        valid = [s for s in snaps if 0 < (m_date - date.fromisoformat(s.end_date)).days <= 365]
        if not valid:
            skipped_no_fy += 1
            continue
        chosen = max(valid, key=lambda s: s.end_date)
        src = chosen.source_accession_number or rec.source_accession_number or ""
        cases.append(
            HistoricalCompCase(
                cik, fy, chosen.ceo_pay_yoy_pct, chosen.tsr_below_peer, rec.kic_vote, src
            )
        )
    return cases, {
        "npx_candidates": len(dedup),
        "matched_cases": len(cases),
        "skipped_no_pvp": skipped_no_pvp,
        "skipped_no_fiscal_match": skipped_no_fy,
    }


def render_rules_yaml_patch(report: L2CalibrationReport) -> dict[str, Any]:
    """`config/rules.yaml`의 `L2-COMP-01` 갱신용 구조화 요약(출처 공시 ID 포함)."""
    th = report.recommended_ceo_pay_yoy_pct
    return {
        "rule_id": "L2-COMP-01",
        "train_years": list(report.train_years),
        "total_cases": report.total_cases,
        "against_count": report.against_count,
        "condition": f"ceo_pay_yoy_pct >= {th:g} and company_tsr_pct < peer_median_tsr_pct",
        "thresholds": {"ceo_pay_yoy_pct": th},
        "best_candidate": asdict(report.best_candidate),
        "source_ids": list(report.source_ids),
    }


def main(argv: list[str] | None = None) -> int:
    """#17 2024~25 N-PX × XBRL L2 보수 임계값 역추정 CLI (`inspect-xbrl` / `calibrate`)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="KIC #17 2024~25 N-PX × XBRL L2 임계값 보정 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("inspect-xbrl", "calibrate"):
        p = sub.add_parser(name)
        for flag in ("--html-dir", "--batch-dir", "--edgar-cache-dir"):
            p.add_argument(flag, type=Path, default=None)
        if name == "calibrate":
            p.add_argument("--kic-dir", type=Path, required=True)
            p.add_argument("--years", type=int, nargs="+", default=[2024, 2025])
            p.add_argument("--max-flag-rate", type=float, default=60.0)
            p.add_argument("--out", type=Path, default=None)

    args = ap.parse_args(argv)
    try:
        pvp = load_pvp_series_from_caches(
            html_dir=args.html_dir, batch_dir=args.batch_dir, edgar_cache_dir=args.edgar_cache_dir
        )
        if args.cmd == "inspect-xbrl":
            payload: Any = {
                "companies": len(pvp),
                "total_fiscal_years": sum(len(v) for v in pvp.values()),
                "by_cik": {k: [asdict(s) for s in v] for k, v in pvp.items()},
            }
        else:
            from eval.build_targets import load_cached_kic_data

            years = _check_train_years(tuple(args.years))
            holdings, npx_records, _ = load_cached_kic_data(args.kic_dir)
            cases, stats = build_historical_comp_cases(
                npx_records, pvp, train_years=years, holdings=holdings
            )
            rep = calibrate_l2_comp_threshold(
                cases, train_years=years, max_flag_rate_pct=args.max_flag_rate
            )
            payload = {
                "join_stats": stats,
                "rules_yaml_patch": render_rules_yaml_patch(rep),
                "candidates": [asdict(c) for c in rep.candidates],
            }
    except (OSError, ValueError) as exc:
        print(f"[실패] {exc}", file=sys.stderr)
        return 1

    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.cmd == "calibrate" and args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
