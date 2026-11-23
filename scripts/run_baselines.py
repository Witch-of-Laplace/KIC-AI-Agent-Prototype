"""기준선 B0·B1·B2(Mock LLM) 실행 (이슈 #27).

사용: uv run python scripts/run_baselines.py [주총 JSON ...]
인자가 없으면 data/samples/*.json을 쓴다. 라벨은 각 주총의 ground_truth_npx_votes(실제 KIC N-PX)만 쓰고,
없으면 지표 없이 예측만 출력한다. B2는 MockWholeProxyLLM(모두 FOR)이라 성능 값이 아니다.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from kic_proxy_agent.engine.baselines import (
    MockWholeProxyLLM,
    count_unanswered,
    labels_from_meetings,
    predict_all,
    run_baselines,
)
from kic_proxy_agent.schemas import MeetingBundle


def main(argv: list[str]) -> int:
    paths = [Path(p) for p in argv] or sorted((ROOT / "data" / "samples").glob("*.json"))
    meetings = [MeetingBundle.model_validate_json(p.read_text(encoding="utf-8")) for p in paths]
    labels = labels_from_meetings(meetings)
    llm = MockWholeProxyLLM()

    print(
        f"주총 {len(meetings)}건, 안건 {sum(len(m.agendas) for m in meetings)}건, 라벨 {len(labels)}건"
    )
    print("\n[예측] case_id | 정답 | B0 | B1 (tier, against 조항) | B2(mock)")
    preds = predict_all(meetings, llm)
    for i, p0 in enumerate(preds["B0"]):
        p1, p2 = preds["B1"][i], preds["B2"][i]
        gt = labels.get(p0.case_id)
        print(
            f"  {p0.case_id} | {gt.value if gt else '-'} | {p0.vote.value if p0.vote else None} | "
            f"{p1.vote.value} (T{int(p1.tier)}, {','.join(p1.rule_ids) or '-'}) | "
            f"{p2.vote.value if p2.vote else None}"
        )

    if not labels:
        print("\n라벨(ground_truth_npx_votes)이 없어 지표를 계산하지 않았다.")
        return 0

    llm = MockWholeProxyLLM()
    print("\n[지표] 근거 지지율은 기준선이 주장을 만들지 않아 미측정(0/0)")
    for name, m in run_baselines(meetings, labels, llm).items():
        print(
            f"  {name}: 사례 {m.total_cases} · 실제 반대 {m.actual_against_count} · "
            f"포착 {m.against_recall_pct}% · 사람 검토 {m.human_review_rate_pct}% · "
            f"Tier1 {m.tier1_rate_pct}% · 평균 LLM 호출 {m.avg_llm_calls} · "
            f"답 없음 {count_unanswered(preds[name], labels)}건(포착 실패로 집계)"
        )
    print(f"  B2 LLM 호출: 주총 {len(meetings)}건에 {llm.calls}회 (Mock)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
