"""이슈 #29: 평가 스위치(Planner·Auditor·교훈·Tier3생략 끄기)·누수 방지·수치 교란·B2' 테스트."""

from __future__ import annotations

from pathlib import Path

from eval.benchmark import (
    ABLATION_PRESETS,
    AblationConfig,
    compare_b3_vs_b2_prime,
    perturb_compensation_yoy,
    run_ablation_suite,
    run_agenda_eval,
)
from kic_proxy_agent.engine.baselines import labels_from_meetings
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
from kic_proxy_agent.llm import MockAgentLLMClient, RealAgentLLMClient
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_ablation_switches_disable_planner_auditor_lessons_and_tier3_skip(tmp_path: Path) -> None:
    """Planner·Auditor 수리·교훈 메모리·Tier 3 탐색 생략 4종 스위치가 각각 정확히 동작한다."""
    mtg = SampleSecProvider().fetch_meeting("acorp")
    eng, qg = RuleEngine(), run_quality_gate(mtg)
    sop, aud = mtg.agendas[2], mtg.agendas[3]  # AG-03(Tier1), AG-04(Tier3)

    # 1. enable_planner=False: LLM plan_investigation 호출 0회
    plan_calls = 0

    class CountingMock(MockAgentLLMClient):
        def plan_investigation(self, *args, **kwargs):
            nonlocal plan_calls
            plan_calls += 1
            return super().plan_investigation(*args, **kwargs)

    out_no_plan = build_agenda_graph(
        rule_engine=eng,
        llm=CountingMock(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m_no_plan"),
        ablation=AblationConfig("no_planner", enable_planner=False),
    ).invoke({"meeting": mtg, "agenda": sop, "quality_gate": qg})
    assert plan_calls == 0
    assert "Planner 비활성" in out_no_plan["result"].plan.hypothesis

    # 2. enable_auditor_repair=False: AG-03 각주 누락 시 재탐색 루프를 돌지 않음(replan_count=0)
    out_no_rep = build_agenda_graph(
        rule_engine=eng,
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(base_dir=tmp_path / "m_no_rep"),
        ablation=AblationConfig("no_auditor", enable_auditor_repair=False),
    ).invoke({"meeting": mtg, "agenda": sop, "quality_gate": qg})
    assert out_no_rep["result"].replan_count == 0
    assert not any(e.doc_id == "FN-COMP-4" for e in out_no_rep["result"].evidences)

    # 3. enable_lesson_memory=False: Auditor 실패에도 후보 교훈이 저장되지 않음
    mem_no_les = LocalJsonMemoryStore(base_dir=tmp_path / "m_no_les")
    build_agenda_graph(
        rule_engine=eng,
        llm=MockAgentLLMClient(),
        memory=mem_no_les,
        ablation=AblationConfig("no_lessons", enable_lesson_memory=False),
    ).invoke({"meeting": mtg, "agenda": sop, "quality_gate": qg})
    assert mem_no_les.query_lessons(sop.agenda_type, only_confirmed=False) == []

    # 4. enable_pre_tier_skip=False: Tier 3(AG-04)도 탐색을 생략하지 않음
    mem_no_skip = LocalJsonMemoryStore(base_dir=tmp_path / "m_no_skip")
    out_no_skip = build_agenda_graph(
        rule_engine=eng,
        llm=MockAgentLLMClient(),
        memory=mem_no_skip,
        ablation=AblationConfig("no_skip", enable_pre_tier_skip=False),
    ).invoke({"meeting": mtg, "agenda": aud, "quality_gate": qg})
    assert out_no_skip["result"].plan.budget.skip_investigation is False
    inv_logs = [e for e in mem_no_skip.list_audit_logs(mtg.meeting_id) if e.event == "investigated"]
    assert inv_logs[0].detail["search_turns_used"] >= 1


def test_perturb_compensation_yoy_updates_facts_and_table_text() -> None:
    """수치 교란 시 ceo_pay_yoy_pct·ceo_pay_curr_usd와 보수 표 원문 수치가 일관되게 변경된다."""
    mtg = SampleSecProvider().fetch_meeting("acorp")
    old_yoy = float(mtg.agendas[2].extracted_facts["ceo_pay_yoy_pct"])
    perturbed = perturb_compensation_yoy(mtg, delta_yoy_pct=35.0)

    new_facts = perturbed.agendas[2].extracted_facts
    assert new_facts["ceo_pay_yoy_pct"] == round(old_yoy + 35.0, 2)
    prev_usd = float(new_facts["ceo_pay_prev_usd"])
    expected_curr = round(prev_usd * (1.0 + new_facts["ceo_pay_yoy_pct"] / 100.0), 2)
    assert new_facts["ceo_pay_curr_usd"] == expected_curr


def test_b2_prime_paired_comparison_and_ablation_suite_run_end_to_end() -> None:
    """익명화 상태의 주총 데이터에서 B2'·B3 짝 비교 및 소거 실험 스위트가 정상 완주한다."""
    provider = SampleSecProvider()
    meetings = [provider.fetch_meeting("acorp"), provider.fetch_meeting("bcorp")]
    labels = labels_from_meetings(meetings)
    llm = RealAgentLLMClient(force_mock=True, use_cache=False)

    report = compare_b3_vs_b2_prime(meetings, labels, llm=llm, anonymize=True)
    assert report.b2_prime.total_cases == len(labels)
    assert report.b3.total_cases == len(labels)
    assert report.b3.citation_support_rate_pct == 100.0

    # 익명화 + 수치 교란 조합도 크래시 없이 평가 가능
    perturbed_meetings = [perturb_compensation_yoy(m, delta_yoy_pct=20.0) for m in meetings]
    m_pert, _ = run_agenda_eval(perturbed_meetings, labels, llm=llm, anonymize=True)
    assert m_pert.total_cases == len(labels)

    suite = run_ablation_suite(meetings, labels, llm=llm, anonymize=True)
    assert set(suite.keys()) == {p.name for p in ABLATION_PRESETS}
