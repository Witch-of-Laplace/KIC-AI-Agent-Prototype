"""이슈 #33 근거 지지율 50건 수동 교차 라벨 표본 CSV 추출 및 Cohen's κ 채점 CLI."""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import sys
from pathlib import Path
from typing import Any

_YES = {"1", "y", "yes", "true", "t", "o", "supported", "pass"}
_NO = {"0", "n", "no", "false", "f", "x", "unsupported", "fail"}
_COLS = (
    "case_id",
    "ticker",
    "agenda_id",
    "claim_index",
    "statement",
    "cited_doc_ids",
    "cited_rule_ids",
    "evidence_excerpt",
    "rater_a_supported",
    "rater_b_supported",
    "notes",
)


_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _safe_csv(val: str) -> str:
    return f"'{val}" if val and val[0] in _FORMULA_PREFIXES else val


def _wilson_ci_pct(k: int, n: int, z: float = 1.959964) -> list[float]:
    if n <= 0:
        return [0.0, 0.0]
    p, z2 = k / n, z * z
    den = 1.0 + z2 / n
    ctr = (p + z2 / (2.0 * n)) / den
    half = (z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * n)) / n)) / den
    return [round(max(0.0, (ctr - half) * 100.0), 2), round(min(100.0, (ctr + half) * 100.0), 2)]


def export_citation_support_sample(
    b3_details: list[dict[str, Any]],
    out_csv: Path,
    *,
    sample_size: int = 50,
    seed: int = 42,
    blind: bool = False,
) -> int:
    """`eval.report`의 `b3_details`에서 안건별 층화 무작위 추출로 50건 교차 라벨 CSV를 생성한다."""
    rng = random.Random(seed)
    buckets: list[list[dict[str, Any]]] = []
    for d_idx, d in enumerate(b3_details, start=1):
        ev = d.get("evidences") or {}
        cid = f"BLIND-{d_idx:03d}" if blind else d["case_id"]
        tkr = "[BLINDED]" if blind else d.get("ticker", "")
        rows = []
        for i, cl in enumerate(d.get("claims") or []):
            doc_ids = list(cl.get("evidence_ids") or cl.get("doc_ids") or [])
            rule_ids = list(cl.get("rule_ids") or [])
            excerpt = " | ".join(f"[{did}] {ev[did]}" for did in doc_ids if did in ev)
            rows.append(
                {
                    "case_id": cid,
                    "ticker": tkr,
                    "agenda_id": d.get("agenda_id", ""),
                    "claim_index": i + 1,
                    "statement": _safe_csv(str(cl.get("statement", ""))),
                    "cited_doc_ids": ";".join(doc_ids),
                    "cited_rule_ids": ";".join(rule_ids),
                    "evidence_excerpt": _safe_csv(excerpt),
                    "rater_a_supported": "",
                    "rater_b_supported": "",
                    "notes": "",
                }
            )
        if rows:
            rng.shuffle(rows)
            buckets.append(rows)
    rng.shuffle(buckets)
    picked: list[dict[str, Any]] = []
    while buckets and len(picked) < sample_size:
        nxt: list[list[dict[str, Any]]] = []
        for b in buckets:
            if len(picked) < sample_size:
                picked.append(b.pop())
            if b:
                nxt.append(b)
        buckets = nxt
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(_COLS))
        w.writeheader()
        w.writerows(picked)
    return len(picked)


def score_citation_support_csv(csv_path: Path) -> dict[str, Any]:
    """교차 라벨 완료 CSV에서 보수적 합의 근거 지지율(≥90%)과 평가자 간 일치도(Cohen's κ)를 계산한다."""
    pairs: list[tuple[bool, bool]] = []
    total_rows = unlabeled_rows = invalid_rows = 0
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            total_rows += 1
            ra = (row.get("rater_a_supported") or "").strip().lower()
            rb = (row.get("rater_b_supported") or "").strip().lower()
            if not ra or not rb:
                unlabeled_rows += 1
                continue
            a = True if ra in _YES else (False if ra in _NO else None)
            b = True if rb in _YES else (False if rb in _NO else None)
            if a is None or b is None:
                invalid_rows += 1
                continue
            pairs.append((a, b))
    n = len(pairs)
    if n == 0:
        return {
            "total_rows": total_rows,
            "labeled_claims": 0,
            "unlabeled_rows": unlabeled_rows,
            "invalid_rows": invalid_rows,
            "consensus_support_rate_pct": 0.0,
            "support_ci95_pct": [0.0, 0.0],
            "meets_target_90pct": False,
            "agreement_pct": 0.0,
            "cohens_kappa": 0.0,
            "pabak": 0.0,
        }
    yy, yn = sum(a and b for a, b in pairs), sum(a and not b for a, b in pairs)
    ny, nn = sum(not a and b for a, b in pairs), sum(not a and not b for a, b in pairs)
    po = (yy + nn) / n
    pe = ((yy + yn) * (yy + ny) + (ny + nn) * (yn + nn)) / (n * n)
    kappa = (1.0 if po == 1.0 else 0.0) if pe >= 1.0 else (po - pe) / (1.0 - pe)
    pabak = 2.0 * po - 1.0
    rate = round(yy / n * 100.0, 2)
    return {
        "total_rows": total_rows,
        "labeled_claims": n,
        "unlabeled_rows": unlabeled_rows,
        "invalid_rows": invalid_rows,
        "rater_a_support_pct": round((yy + yn) / n * 100.0, 2),
        "rater_b_support_pct": round((yy + ny) / n * 100.0, 2),
        "consensus_support_rate_pct": rate,
        "support_ci95_pct": _wilson_ci_pct(yy, n),
        "meets_target_90pct": rate >= 90.0,
        "agreement_pct": round(po * 100.0, 2),
        "cohens_kappa": round(kappa, 4),
        "pabak": round(pabak, 4),
    }


def main(argv: list[str] | None = None) -> int:
    """#33 근거 지지율 50건 표본 추출 및 교차 라벨 채점 CLI (`export` / `score`)."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="KIC #33 근거 지지율 50건 표본/채점 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pe = sub.add_parser("export")
    pe.add_argument("--report-json", type=Path, required=True)
    pe.add_argument("--out", type=Path, required=True)
    pe.add_argument("--sample-size", type=int, default=50)
    pe.add_argument("--seed", type=int, default=42)
    pe.add_argument(
        "--blind", action="store_true", help="티커·case_id 기업 식별자를 블라인드 마스킹"
    )
    sub.add_parser("score").add_argument("--csv", type=Path, required=True)
    args = ap.parse_args(argv)
    if args.cmd == "export":
        data = json.loads(args.report_json.read_text(encoding="utf-8"))
        n = export_citation_support_sample(
            data.get("b3_details") or [],
            args.out,
            sample_size=args.sample_size,
            seed=args.seed,
            blind=args.blind,
        )
        print(json.dumps({"exported_claims": n, "out": str(args.out)}, ensure_ascii=False))
        return 0
    print(json.dumps(score_citation_support_csv(args.csv), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
