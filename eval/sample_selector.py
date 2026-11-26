"""이슈 #8: 대상 15곳 + 평가 표본 확정 (KIC 반대 전수 + 같은 수의 찬성 무작위) 및 CSV 동결.

출력 CSV는 `cik,ticker,year` 컬럼을 포함해 김영건의 `ingest/batch.py::load_sample_list`에 바로 넣을 수 있다.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from eval.npx_matcher import is_annual_say_on_pay
from kic_proxy_agent.schemas import HoldingRecord, NpxVoteRecord, VoteChoice, normalize_cik

Stratum = Literal["against_all", "for_random", "pilot_15"]


@dataclass(frozen=True)
class SampleRow:
    """평가 표본 및 대상 15곳 CSV 1행 (ingest batch 호환)."""

    cik: str
    ticker: str
    year: int
    company_name: str
    kic_vote: str
    stratum: Stratum
    meeting_date: str
    weight_bps: float = 0.0
    source_accession_number: str = ""
    source_section: str = ""


@dataclass(frozen=True)
class SelectionReport:
    """평가 표본 추출 결과 요약."""

    target_year: int
    seed: int
    against_count: int
    for_pool_count: int
    for_sampled_count: int
    rows: tuple[SampleRow, ...]
    excluded_non_def14a_against: int = 0
    excluded_non_def14a_for: int = 0


def _latest_weight_by_cik(holdings: list[HoldingRecord] | None) -> dict[str, float]:
    if not holdings:
        return {}
    by_cik: dict[str, list[HoldingRecord]] = {}
    for h in holdings:
        if h.cik:
            by_cik.setdefault(normalize_cik(h.cik), []).append(h)
    out: dict[str, float] = {}
    for cik, items in by_cik.items():
        latest = max(i.report_period for i in items)
        out[cik] = round(sum(i.weight_bps for i in items if i.report_period == latest), 2)
    return out


def _dedup_annual_sop(records: list[NpxVoteRecord], target_year: int) -> dict[str, NpxVoteRecord]:
    """대상 연도 미국 연례 Say-on-Pay를 CIK당 1건으로 정리 (AGAINST 우선 보존)."""
    picked: dict[str, NpxVoteRecord] = {}
    for r in records:
        if not r.cik or r.filing_year != target_year or not is_annual_say_on_pay(r):
            continue
        cik = normalize_cik(r.cik)
        prev = picked.get(cik)
        if prev is None or (
            prev.kic_vote is not VoteChoice.AGAINST and r.kic_vote is VoteChoice.AGAINST
        ):
            picked[cik] = r
    return picked


def _to_row(
    cik: str,
    rec: NpxVoteRecord,
    stratum: Stratum,
    cik_tickers: dict[str, str],
    weights: dict[str, float],
) -> SampleRow:
    return SampleRow(
        cik=cik,
        ticker=cik_tickers.get(cik, ""),
        year=rec.filing_year,
        company_name=rec.issuer_name,
        kic_vote=rec.kic_vote.value,
        stratum=stratum,
        meeting_date=rec.meeting_date,
        weight_bps=weights.get(cik, 0.0),
        source_accession_number=getattr(rec, "source_accession_number", None) or "",
        source_section=getattr(rec, "source_section", None) or "",
    )


def _filter_eligible_ciks(
    by_cik: dict[str, NpxVoteRecord],
    eligible_ciks: set[str] | None,
    exclude_ciks: set[str] | None,
) -> tuple[dict[str, NpxVoteRecord], int, int]:
    elig = {normalize_cik(c) for c in eligible_ciks} if eligible_ciks is not None else None
    excl = {normalize_cik(c) for c in exclude_ciks} if exclude_ciks else set()
    kept: dict[str, NpxVoteRecord] = {}
    ex_ag, ex_for = 0, 0
    for cik, rec in by_cik.items():
        if cik in excl:
            ex_ag += rec.kic_vote is VoteChoice.AGAINST
            ex_for += rec.kic_vote is VoteChoice.FOR
            continue
        if elig is not None and cik not in elig:
            continue
        kept[cik] = rec
    return kept, ex_ag, ex_for


def select_eval_sample(
    records: list[NpxVoteRecord],
    *,
    target_year: int = 2026,
    seed: int = 2026,
    cik_tickers: dict[str, str] | None = None,
    holdings: list[HoldingRecord] | None = None,
    eligible_ciks: set[str] | None = None,
    exclude_ciks: set[str] | None = None,
) -> SelectionReport:
    """기획서 p.9 평가 표본 확정: 대상 연도 미국 보수 안건 KIC 반대 전수 + 같은 수 찬성 무작위."""
    tickers = {normalize_cik(k): v for k, v in (cik_tickers or {}).items()}
    weights = _latest_weight_by_cik(holdings)
    by_cik, ex_ag, ex_for = _filter_eligible_ciks(
        _dedup_annual_sop(records, target_year), eligible_ciks, exclude_ciks
    )

    against_ciks = sorted(c for c, r in by_cik.items() if r.kic_vote is VoteChoice.AGAINST)
    for_ciks = sorted(c for c, r in by_cik.items() if r.kic_vote is VoteChoice.FOR)

    rng = random.Random(seed)
    k = min(len(against_ciks), len(for_ciks))
    sampled_for = sorted(rng.sample(for_ciks, k)) if k else []

    rows = tuple(
        [_to_row(c, by_cik[c], "against_all", tickers, weights) for c in against_ciks]
        + [_to_row(c, by_cik[c], "for_random", tickers, weights) for c in sampled_for]
    )
    return SelectionReport(
        target_year=target_year,
        seed=seed,
        against_count=len(against_ciks),
        for_pool_count=len(for_ciks),
        for_sampled_count=len(sampled_for),
        rows=rows,
        excluded_non_def14a_against=ex_ag,
        excluded_non_def14a_for=ex_for,
    )


def select_pilot_targets(
    records: list[NpxVoteRecord],
    holdings: list[HoldingRecord] | None = None,
    *,
    target_year: int = 2026,
    count: int = 15,
    cik_tickers: dict[str, str] | None = None,
    eligible_ciks: set[str] | None = None,
    exclude_ciks: set[str] | None = None,
) -> list[SampleRow]:
    """대상 15곳(파일럿·데모 검증): KIC 반대 기업 우선 + 13F 상위 보유 비중 기업 균형 선별."""
    tickers = {normalize_cik(k): v for k, v in (cik_tickers or {}).items()}
    weights = _latest_weight_by_cik(holdings)
    by_cik, _, _ = _filter_eligible_ciks(
        _dedup_annual_sop(records, target_year), eligible_ciks, exclude_ciks
    )

    against_ciks = sorted(
        (c for c, r in by_cik.items() if r.kic_vote is VoteChoice.AGAINST),
        key=lambda c: (-weights.get(c, 0.0), c),
    )
    other_ciks = sorted(
        (c for c in by_cik if c not in set(against_ciks)),
        key=lambda c: (-weights.get(c, 0.0), c),
    )
    n_against = min(len(against_ciks), max(1, count // 2 + 1)) if against_ciks else 0
    picked = against_ciks[:n_against] + other_ciks[: max(0, count - n_against)]
    if len(picked) < count:
        picked += [c for c in against_ciks[n_against:] if c not in picked][: count - len(picked)]
    return [_to_row(c, by_cik[c], "pilot_15", tickers, weights) for c in picked[:count]]


CSV_COLUMNS = [
    "cik",
    "ticker",
    "year",
    "company_name",
    "kic_vote",
    "stratum",
    "meeting_date",
    "weight_bps",
    "source_accession_number",
    "source_section",
]


def write_target_csv(
    rows: list[SampleRow] | tuple[SampleRow, ...],
    path: Path,
    *,
    manifest_path: Path | None = None,
    seed: int | None = None,
    extra_manifest: dict[str, Any] | None = None,
) -> str:
    """표본 CSV(`cik,ticker,year,...`)를 UTF-8-SIG로 저장하고 SHA-256 해시를 반환한다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        w.writeheader()
        for r in rows:
            w.writerow({col: getattr(r, col) for col in CSV_COLUMNS})
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    if manifest_path is not None:
        manifest: dict[str, Any] = {
            "csv_file": path.name,
            "csv_sha256": digest,
            "total": len(rows),
            "against_count": sum(r.kic_vote == VoteChoice.AGAINST.value for r in rows),
            "for_count": sum(r.kic_vote == VoteChoice.FOR.value for r in rows),
            "seed": seed,
        }
        if extra_manifest:
            manifest.update(extra_manifest)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return digest
