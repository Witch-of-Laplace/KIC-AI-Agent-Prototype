"""#150: 2024~25 KIC 보수안 투표로 사전 Tier 규칙별 반대/찬성 발동률을 비교한다 (LLM·네트워크 없음).

표본: data/targets/calib_sop_{2024,2025}.csv (평가·파일럿 회사 제외, 반대 전부 + 찬성 무작위 70곳, seed 42).
준비: 표본 CIK로 `ingest vote-results <cik...> --since 2022-01-01`(전년 지지율)을 먼저 받은 뒤
      `python -m kic_proxy_agent.ingest batch data/targets/calib_sop_<연도>.csv
       --out data/cache/batch_train_<연도>`
실행: `uv run python -m scripts.calibrate_red_flags`
"""

from __future__ import annotations

import csv
from pathlib import Path

from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import AgendaType, MeetingBundle

YEARS = (2024, 2025)
MIN_LIFT = 1.25  # 두 해 모두 반대 발동률이 찬성의 이 배수 이상이어야 "가려냄"
RULES = [*(f"RF-COMP-0{i}" for i in range(1, 7)), "L2-COMP-01", "RISK-002", "RISK-003", "GATE-001"]


def fired_by_vote(year: int) -> dict[str, list[set[str]]]:
    """연도별 보수안의 발동 규칙 집합을 KIC 투표(against/for)로 나눈다."""
    with Path(f"data/targets/calib_sop_{year}.csv").open(encoding="utf-8") as f:
        labels = {int(r["cik"]): (r["meeting_date"], r["kic_vote"]) for r in csv.DictReader(f)}
    engine = RuleEngine()
    out: dict[str, list[set[str]]] = {"against": [], "for": []}
    for path in sorted(Path(f"data/cache/batch_train_{year}").glob("*.meeting.json")):
        m = MeetingBundle.model_validate_json(path.read_text(encoding="utf-8"))
        day, vote = labels[int(m.cik)]
        sop = [a for a in m.agendas if a.agenda_type == AgendaType.SAY_ON_PAY]
        # 주총일이 다르거나 보수안이 정확히 1건이 아니면 투표와 짝지을 수 없다
        if (m.meeting_date and m.meeting_date != day) or len(sop) != 1:
            continue
        pre = engine.evaluate_pre_tier(m, sop[0], run_quality_gate(m))
        out[vote].append(set(pre.triggered_rule_ids))
    return out


def main() -> None:
    data = {y: fired_by_vote(y) for y in YEARS}
    print("| 규칙 | " + " | ".join(f"{y} 반대 | {y} 찬성" for y in YEARS) + " | 판정 |")
    print("|---" * (2 * len(YEARS) + 2) + "|")
    for rule in RULES:
        cells, passed, total = [], True, 0
        for y in YEARS:
            hit = {v: sum(rule in s for s in sets) for v, sets in data[y].items()}
            n = {v: len(sets) for v, sets in data[y].items()}
            rate = {v: hit[v] / n[v] if n[v] else 0.0 for v in n}
            cells += [f"{hit[v]}/{n[v]} ({rate[v]:.1%})" for v in ("against", "for")]
            passed &= rate["against"] > 0 and rate["against"] >= MIN_LIFT * rate["for"]
            total += sum(hit.values())
        verdict = "표본 없음" if not total else "가려냄" if passed else "못 가려냄"
        print(f"| {rule} | " + " | ".join(cells) + f" | {verdict} |")


if __name__ == "__main__":
    main()
