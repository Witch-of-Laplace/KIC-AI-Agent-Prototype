"""기준선 B0·B1·B2 실행기 테스트 (이슈 #27)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import pytest

from eval.benchmark import EvalMetrics
from kic_proxy_agent.engine.baselines import (
    MockWholeProxyLLM,
    build_whole_proxy_prompt,
    labels_from_meetings,
    predict_b0,
    predict_b1,
    predict_b2,
    run_baselines,
    to_eval_cases,
)
from kic_proxy_agent.schemas import MeetingBundle, Tier, VoteChoice

SAMPLES = sorted((ROOT / "data" / "samples").glob("*.json"))


@pytest.fixture
def meetings() -> list[MeetingBundle]:
    return [MeetingBundle.model_validate_json(p.read_text(encoding="utf-8")) for p in SAMPLES]


def _by_id(preds):
    return {p.case_id: p for p in preds}


def test_b0_equals_management_rec(meetings):
    preds = _by_id(predict_b0(meetings))
    for m in meetings:
        for a in m.agendas:
            assert preds[f"{m.meeting_id}:{a.agenda_id}"].vote == a.management_rec


def test_b0_unknown_management_rec_is_none(meetings):
    raw = meetings[0].model_dump(mode="json")
    del raw["agendas"][0]["management_rec"]
    preds = predict_b0([MeetingBundle.model_validate(raw)])
    assert preds[0].vote is None
    # 빼지 않고 포함한다 (답 없음 = 포착 실패로 집계)
    cases = to_eval_cases(preds, {preds[0].case_id: VoteChoice.FOR})
    assert len(cases) == 1 and cases[0].predicted_vote is None


def test_b1_deterministic_and_no_llm(meetings):
    llm = MockWholeProxyLLM()
    first, second = predict_b1(meetings), predict_b1(meetings)
    assert first == second
    assert llm.calls == 0
    assert all(p.llm_calls == 0 for p in first)
    preds = _by_id(first)
    # A사 John Smith: 참석률 67%·겸직 5곳 -> L1-DIR-02/03, L3-DIR-01/02
    smith = preds["MTG-2026-ACORP-001:AG-02"]
    assert smith.vote == VoteChoice.AGAINST
    assert smith.rule_ids == ["L1-DIR-02", "L1-DIR-03", "L3-DIR-01", "L3-DIR-02"]
    # B사 보수: YoY +50% & TSR 3.1% < 피어 16.5% -> L2-COMP-01
    assert preds["MTG-2026-BCORP-002:BG-02"].rule_ids == ["L2-COMP-01"]
    # #150 결정 3: L2-COMP-01은 조사 힌트 — 반대 권고라 최소 Tier 2
    assert preds["MTG-2026-BCORP-002:BG-02"].tier == Tier.TIER_2
    # 감사인 선임은 against 조항 없음
    assert preds["MTG-2026-ACORP-001:AG-04"].vote == VoteChoice.FOR


def test_b2_calls_llm_once_per_meeting(meetings):
    llm = MockWholeProxyLLM()
    preds = predict_b2(meetings, llm)
    assert llm.calls == len(meetings)
    assert len(preds) == sum(len(m.agendas) for m in meetings)
    assert all(p.vote == VoteChoice.FOR for p in preds)


def test_b2_prompt_has_all_documents_and_no_labels(meetings):
    m = meetings[0]
    prompt = build_whole_proxy_prompt(m)
    for d in m.documents:
        assert f'doc_id="{d.doc_id}"' in prompt
    assert "ground_truth" not in prompt
    assert "PREC-" not in prompt


def test_b2_unparseable_vote_is_none(meetings):
    m = meetings[0]
    preds = predict_b2([m], lambda _prompt: {m.agendas[0].agenda_id: "maybe"})
    assert [p.vote for p in preds] == [None] * len(m.agendas)


def test_run_baselines_feeds_compute_metrics(meetings):
    labels = labels_from_meetings(meetings)
    assert labels == {
        "MTG-2026-ACORP-001:AG-03": VoteChoice.FOR,
        "MTG-2026-BCORP-002:BG-02": VoteChoice.AGAINST,
    }
    llm = MockWholeProxyLLM()
    results = run_baselines(meetings, labels, llm)
    assert llm.calls == len(meetings)  # B2만 호출, B0·B1은 LLM을 쓰지 않음
    assert set(results) == {"B0", "B1", "B2"}
    assert all(isinstance(r, EvalMetrics) and r.total_cases == 2 for r in results.values())
    assert results["B0"].against_recall_pct == 0.0
    assert results["B1"].against_recall_pct == 100.0
    assert "B2" not in run_baselines(meetings, labels)


def test_unanswered_prediction_counts_as_miss_not_excluded() -> None:
    """답 없음(None)을 빼지 않고 포착 실패로 센다 (기준선 간 분모 동일)."""
    from eval.benchmark import compute_metrics
    from kic_proxy_agent.engine.baselines import (
        BaselinePrediction,
        count_unanswered,
        to_eval_cases,
    )
    from kic_proxy_agent.schemas import VoteChoice

    preds = [BaselinePrediction("M:A1", "M", "A1", None, llm_calls=1)]
    labels = {"M:A1": VoteChoice.AGAINST}
    cases = to_eval_cases(preds, labels)
    assert len(cases) == 1
    assert compute_metrics("B2", cases).against_recall_pct == 0.0
    assert count_unanswered(preds, labels) == 1


def test_b2_prompt_is_anonymized_and_tolerates_bad_llm_output(meetings) -> None:
    from kic_proxy_agent.engine.baselines import predict_b2

    prompts: list[str] = []

    def bad_llm(prompt: str):  # dict가 아닌 응답
        prompts.append(prompt)

    preds = predict_b2(meetings, bad_llm)
    assert all(p.vote is None for p in preds)
    for m, prompt in zip(meetings, prompts, strict=True):
        assert m.company_name not in prompt
        assert "[COMPANY_MASKED]" in prompt
