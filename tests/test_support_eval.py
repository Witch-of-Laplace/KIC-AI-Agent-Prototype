"""이슈 #33 근거 지지율 50건 층화 표본 CSV 추출(수식 주입 방지)·Cohen's κ 채점 테스트."""

from __future__ import annotations

import csv
import json
from pathlib import Path

from eval import support_eval as se


def test_export_citation_support_sample_and_formula_guard(tmp_path: Path) -> None:
    details = [
        {
            "case_id": "M1:AG-1",
            "ticker": "AAPL",
            "agenda_id": "AG-1",
            "claims": [
                {
                    "statement": "=SUM(A1:A2) CEO pay +40%",
                    "evidence_ids": ["SEC-SCT-1"],
                    "rule_ids": ["L2-COMP-01"],
                }
            ],
            "evidences": {"SEC-SCT-1": "+40% YoY increase"},
        },
        {
            "case_id": "M2:AG-2",
            "ticker": "MSFT",
            "agenda_id": "AG-2",
            "claims": [
                {
                    "statement": "Golden parachute detected",
                    "evidence_ids": ["FN-1"],
                    "rule_ids": ["RF-COMP-01"],
                }
            ],
            "evidences": {"FN-1": "Single-trigger acceleration"},
        },
    ]
    rep = tmp_path / "rep.json"
    rep.write_text(json.dumps({"b3_details": details}), encoding="utf-8")
    out_csv = tmp_path / "support_50.csv"
    assert (
        se.main(["export", "--report-json", str(rep), "--out", str(out_csv), "--sample-size", "5"])
        == 0
    )
    with out_csv.open(encoding="utf-8-sig", newline="") as f:
        rows = {r["ticker"]: r for r in csv.DictReader(f)}
    assert set(rows) == {"AAPL", "MSFT"}
    assert rows["AAPL"]["cited_doc_ids"] == "SEC-SCT-1"
    assert rows["AAPL"]["statement"].startswith("'=")
    assert (
        rows["AAPL"]["evidence_excerpt"].startswith("'[SEC-SCT-1]")
        or "[SEC-SCT-1]" in rows["AAPL"]["evidence_excerpt"]
    )


def test_score_citation_support_csv_and_kappa(tmp_path: Path) -> None:
    csv_path = tmp_path / "scored.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["rater_a_supported", "rater_b_supported"])
        w.writeheader()
        for a, b in [("yes", "yes")] * 9 + [("yes", "no")]:
            w.writerow({"rater_a_supported": a, "rater_b_supported": b})
    sc = se.score_citation_support_csv(csv_path)
    assert sc["labeled_claims"] == 10 and sc["consensus_support_rate_pct"] == 90.0
    assert sc["meets_target_90pct"] is True and sc["agreement_pct"] == 90.0
    assert se.main(["score", "--csv", str(csv_path)]) == 0
