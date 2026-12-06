"""106곳(batch_eval) $0 pre_tier 분포 · 규칙 발동 빈도 · B3−B2′ 천장 사전 진단 CLI (#150)."""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from eval import benchmark as bm
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import MeetingBundle, VoteChoice


def diagnose_pre_tier(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    rule_engine: RuleEngine | None = None,
    base_rate: float = 0.0969,
) -> dict[str, Any]:
    """LLM 호출 0회로 사전 Tier 분포, 규칙별 발동 빈도, B3−B2′ 이론 상한을 산출한다."""
    eng = rule_engine or RuleEngine()
    tiers_by_vote: dict[str, Counter[int]] = {"against": Counter(), "for": Counter()}
    rules_by_vote: dict[str, Counter[str]] = {"against": Counter(), "for": Counter()}
    cases: list[bm.EvalCase] = []
    for m in meetings:
        qg = run_quality_gate(m)
        for a in m.agendas:
            cid = f"{m.meeting_id}:{a.agenda_id}"
            if cid not in labels:
                continue
            gt = labels[cid]
            key = "against" if gt == VoteChoice.AGAINST else "for"
            pre = eng.evaluate_pre_tier(m, a, qg)
            tiers_by_vote[key][int(pre.pre_tier)] += 1
            for rid in dict.fromkeys(pre.triggered_rule_ids):
                rules_by_vote[key][rid] += 1
            cases.append(bm.EvalCase(cid, gt, pre.pre_tier, VoteChoice.FOR, llm_calls=0))
    n_ag = sum(tiers_by_vote["against"].values())
    ag_t12 = tiers_by_vote["against"][1] + tiers_by_vote["against"][2]
    ag_t12_pct = round(ag_t12 / n_ag * 100.0, 2) if n_ag else 0.0
    all_rules = sorted(set(rules_by_vote["against"]) | set(rules_by_vote["for"]))
    return {
        "total_cases": len(cases),
        "actual_against": n_ag,
        "actual_for": sum(tiers_by_vote["for"].values()),
        "pre_tier_by_vote": {
            k: {f"tier_{t}": c[t] for t in (1, 2, 3)} for k, c in tiers_by_vote.items()
        },
        "against_already_tier1_or_2_pct": ag_t12_pct,
        "b3_minus_b2_prime_tier_or_vote_ceiling_pp": round(100.0 - ag_t12_pct, 2),
        "base_rate_adjusted": bm.compute_base_rate_adjusted_metrics(
            cases, actual_against_base_rate=base_rate
        ),
        "rule_triggers": {
            rid: {"against": rules_by_vote["against"][rid], "for": rules_by_vote["for"][rid]}
            for rid in all_rules
        },
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="batch_eval $0 사전 Tier 분포 진단 CLI")
    ap.add_argument("--batch-dir", type=Path, required=True)
    ap.add_argument("--targets", type=Path, default=None)
    ap.add_argument("--base-rate", type=float, default=0.0969)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)
    mtgs, labels = bm.load_real_eval_dataset(args.batch_dir, args.targets)
    report = diagnose_pre_tier(mtgs, labels, base_rate=args.base_rate)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
