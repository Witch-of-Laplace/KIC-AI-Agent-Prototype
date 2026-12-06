"""이슈 #31(5대 기준선·B3−B2′·오류)·#32(소거·확신도 보정·검토량-포착 곡선) 통합 리포트 단위 테스트."""

from __future__ import annotations

import json
from pathlib import Path

from eval import report as er
from kic_proxy_agent.llm import RealAgentLLMClient
from kic_proxy_agent.schemas import AgendaType, MeetingBundle, VoteChoice


def _sample_dataset() -> tuple[list[MeetingBundle], dict[str, VoteChoice]]:
    mtgs = [
        MeetingBundle.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(Path("data/samples").glob("*.json"))
    ]
    labels = {
        f"{m.meeting_id}:{a.agenda_id}": m.ground_truth_npx_votes[a.agenda_id]
        for m in mtgs
        for a in m.agendas
        if a.agenda_type == AgendaType.SAY_ON_PAY and a.agenda_id in m.ground_truth_npx_votes
    }
    return mtgs, labels


def test_run_eval_report_single_pass_ablation_perturbation_and_markdown() -> None:
    mtgs, labels = _sample_dataset()
    llm = RealAgentLLMClient(force_mock=True, use_cache=False)
    payload = er.run_eval_report(mtgs, labels, llm=llm, include_ablations=True, perturb_limit=2)

    assert payload["meta"]["llm_mode"] == "mock" and payload["meta"]["labeled_cases"] == 2
    assert set(payload["baselines"]) == {"B0", "B1", "B1+", "B2", "B2'", "B3"}
    assert (
        len(payload["ablations"]) == 4
        and "B3_no_lessons" not in payload["ablations"]
        and payload["ablations"]["B3_full"]["delta_recall_pp"] == 0.0
    )
    assert payload["lesson_ablation_note"] and not payload["meta"]["stages"]["lesson_ablation"]
    assert "review_rate_diff_pp" in payload["paired_b3_vs_b2_prime"]
    assert "citation_support_gain_pp" in payload["paired_b3_vs_b2_prime"]
    assert payload["calibration"]["total_cases"] == 2 and len(payload["review_recall_curve"]) == 9
    assert payload["perturbation_sensitivity"]["tested_cases"] == 2
    b3_c, all_c = (
        payload["cost_summary"]["b3_only"]["calls"],
        payload["cost_summary"]["entire_run"]["calls"],
    )
    assert 0 < b3_c < all_c
    md = er.render_markdown_report(payload)
    assert (
        "5대 기준선 비교 (#31)" in md
        and "소거 실험 (#32)" in md
        and "검토량–포착 곡선 (#32)" in md
        and "검토량 차이:" in md
        and "인용 근거율 차이:" in md
        and "B3_no_lessons는 단일 시즌" in md
    )


def test_eval_report_cli_run_and_render(tmp_path: Path) -> None:
    mtgs, _ = _sample_dataset()
    bdir = tmp_path / "batch"
    bdir.mkdir()
    for m in mtgs:
        (bdir / f"{int(m.cik)}_2026.meeting.json").write_text(m.model_dump_json(), encoding="utf-8")
    out_j, out_md, out_md2 = tmp_path / "r.json", tmp_path / "r.md", tmp_path / "r2.md"
    argv = [
        "run",
        "--batch-dir",
        str(bdir),
        "--no-ablations",
        "--out",
        str(out_j),
        "--md-out",
        str(out_md),
    ]
    assert (
        er.main(argv) == 0
        and json.loads(out_j.read_text(encoding="utf-8"))["meta"]["labeled_cases"] == 2
    )
    assert er.main(["render", "--in", str(out_j), "--md-out", str(out_md2)]) == 0
    assert out_md2.read_text(encoding="utf-8") == out_md.read_text(encoding="utf-8")


def test_eval_report_cli_handles_quota_error_cleanly(tmp_path: Path, monkeypatch, capsys) -> None:
    from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError

    mtgs, _ = _sample_dataset()
    bdir = tmp_path / "batch"
    bdir.mkdir()
    for m in mtgs:
        (bdir / f"{int(m.cik)}_2026.meeting.json").write_text(m.model_dump_json(), encoding="utf-8")

    def _boom(*args, **kwargs):
        raise ClaudeCLIQuotaError("You've hit your 5-hour limit")

    monkeypatch.setattr(er, "run_eval_report", _boom)
    rc = er.main(["run", "--batch-dir", str(bdir), "--no-ablations"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "한도 중단" in err and "누적 호출" in err


def test_run_agenda_eval_emits_progress_label_to_stderr(capsys) -> None:
    from eval.benchmark import run_agenda_eval

    mtgs, labels = _sample_dataset()
    llm = RealAgentLLMClient(force_mock=True, use_cache=False)
    run_agenda_eval(mtgs, labels, llm=llm, progress_label="B3")
    err = capsys.readouterr().err
    assert "[B3 1/2]" in err and "[B3 2/2]" in err


def test_eval_report_staged_modes_b3_first_and_long_excerpts(tmp_path: Path, capsys) -> None:
    """--only-b3 / --skip-b2 단계 실행, B3→B2'→B2 순서, B2 진행률, 1200자 발췌를 검증한다."""
    mtgs, _ = _sample_dataset()
    # 긴 원문 조각이 200자에서 잘리지 않고 1200자까지 보존되는지 확인
    long_doc = mtgs[0].documents[0].model_copy(update={"text": "Compensation table row. " * 40})
    mtgs[0] = mtgs[0].model_copy(update={"documents": [long_doc, *mtgs[0].documents[1:]]})

    bdir = tmp_path / "batch"
    bdir.mkdir()
    for m in mtgs:
        (bdir / f"{int(m.cik)}_2026.meeting.json").write_text(m.model_dump_json(), encoding="utf-8")

    out_b3 = tmp_path / "b3.json"
    assert er.main(["run", "--batch-dir", str(bdir), "--only-b3", "--out", str(out_b3)]) == 0
    p_b3 = json.loads(out_b3.read_text(encoding="utf-8"))
    assert set(p_b3["baselines"]) == {"B0", "B1", "B1+", "B3"}
    assert p_b3["paired_b3_vs_b2_prime"] is None
    assert p_b3["targets"]["b3_minus_b2_prime_ge_10pp"] is None
    assert "--only-b3" in er.render_markdown_report(p_b3)
    assert any(len(v) > 250 for d in p_b3["b3_details"] for v in d["evidences"].values())

    out_nob2 = tmp_path / "nob2.json"
    assert (
        er.main(
            ["run", "--batch-dir", str(bdir), "--skip-b2", "--no-ablations", "--out", str(out_nob2)]
        )
        == 0
    )
    p_nob2 = json.loads(out_nob2.read_text(encoding="utf-8"))
    assert set(p_nob2["baselines"]) == {"B0", "B1", "B1+", "B2'", "B3"}
    assert p_nob2["paired_b3_vs_b2_prime"] is not None

    # B2 진행률 래퍼가 회사별 [B2 i/N] 로그를 출력한다
    called: list[str] = []
    wrapped = er._progress_b2_caller(lambda _p: called.append("b2") or {}, mtgs, tracker=None)
    for _ in mtgs:
        wrapped("prompt")
    err = capsys.readouterr().err
    assert len(called) == 2 and "[B2 1/2]" in err and "[B2 2/2]" in err


def test_anonymize_masks_fact_evidence_accession_cik_and_year() -> None:
    """#161 TSR·8-K 5.07 근거 조각의 접수번호(CIK 포함)·연도가 doc_id와 본문에서 모두 마스킹된다."""
    from eval.benchmark import anonymize_meeting_for_eval, audit_anonymization_leaks
    from kic_proxy_agent.schemas import DocumentChunk

    mtgs, _ = _sample_dataset()
    raw = mtgs[0].model_copy(update={"cik": "0000320193"})
    c_tsr = DocumentChunk(
        doc_id="XBRL-PVP-TSR-FY2025",
        section="Pay Versus Performance (FY 2025)",
        page=0,
        kind="table",
        text="Company TSR FY 2025: $150 -> 50.00% (period end 2025-09-27)",
    )
    c_8k = DocumentChunk(
        doc_id="8K-507-SOP-0000320193-25-000010",
        section="8-K Item 5.07 prior Say-on-Pay result (2025-02-25)",
        page=0,
        kind="table",
        text="Form 8-K Item 5.07 (accession 0000320193-25-000010): Support = 91.20%",
    )
    ag0 = raw.agendas[0].model_copy(
        update={"source_doc_ids": [*raw.agendas[0].source_doc_ids, c_tsr.doc_id, c_8k.doc_id]}
    )
    raw = raw.model_copy(
        update={"documents": [*raw.documents, c_tsr, c_8k], "agendas": [ag0, *raw.agendas[1:]]}
    )
    anon = anonymize_meeting_for_eval(raw)
    assert audit_anonymization_leaks(raw, anon) == []
    anon_doc_ids = {d.doc_id for d in anon.documents}
    assert set(anon.agendas[0].source_doc_ids) <= anon_doc_ids
    assert all("0000320193" not in did and "2025" not in did for did in anon_doc_ids)


def test_baseline_efficiency_b1_plus_b2_prime_single_sample_and_stratified_limits(
    tmp_path: Path,
) -> None:
    """#150 합의: B1+(0원), B2' 1샘플 완화안(Opus 감사 유지), B2·소거 층화 표본을 검증한다."""
    from eval import benchmark as bm
    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    base_mtgs, _ = _sample_dataset()
    # 4개 주총(반대 2 + 찬성 2)으로 층화 표본 균형 검증
    mtgs: list[MeetingBundle] = []
    labels: dict[str, VoteChoice] = {}
    for i, v in enumerate(
        (VoteChoice.AGAINST, VoteChoice.FOR, VoteChoice.AGAINST, VoteChoice.FOR), start=1
    ):
        src = base_mtgs[0 if v == VoteChoice.AGAINST else 1]
        m = src.model_copy(update={"meeting_id": f"MTG-S{i}", "cik": f"000000000{i}"})
        mtgs.append(m)
        sop = next(a for a in m.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
        labels[f"{m.meeting_id}:{sop.agenda_id}"] = v

    sub = bm.stratified_meeting_subset(mtgs, labels, 2, seed=42)
    assert len(sub) == 2
    sub_votes = [
        labels[
            f"{m.meeting_id}:{next(a for a in m.agendas if a.agenda_type == AgendaType.SAY_ON_PAY).agenda_id}"
        ]
        for m in sub
    ]
    assert sub_votes.count(VoteChoice.AGAINST) == 1 and sub_votes.count(VoteChoice.FOR) == 1
    assert [m.meeting_id for m in sub] == [
        m.meeting_id for m in bm.stratified_meeting_subset(mtgs, labels, 2, seed=42)
    ]

    # B2' 완화안: Tier 2 안건에서 draft_samples=1로 호출하되 Auditor 1회는 유지
    seen_samples: list[int] = []
    aud_calls = 0

    class _SpyB2P(MockAgentLLMClient):
        def draft_votes(self, *args, **kwargs):
            plan = args[1] if len(args) > 1 else kwargs["plan"]
            seen_samples.append(plan.budget.draft_samples)
            return super().draft_votes(*args, **kwargs)

        def audit_draft(self, *args, **kwargs):
            nonlocal aud_calls
            aud_calls += 1
            return super().audit_draft(*args, **kwargs)

    t2_ag = next(a for a in base_mtgs[1].agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    t2_ag = t2_ag.model_copy(update={"prior_year_support_pct": 75.0})  # 사전 Tier 2
    t2_m = base_mtgs[1].model_copy(update={"agendas": [t2_ag]})
    build_agenda_graph(
        rule_engine=RuleEngine(),
        llm=_SpyB2P(),
        memory=LocalJsonMemoryStore(tmp_path / "b2p"),
        ablation=bm.B2_PRIME_CONFIG,
    ).invoke({"meeting": t2_m, "agenda": t2_ag, "quality_gate": run_quality_gate(t2_m)})
    assert seen_samples == [1] and aud_calls == 1

    # B1+(0원) + --b2-limit 2 + --ablation-limit 2 통합 리포트 확인
    llm = RealAgentLLMClient(force_mock=True, use_cache=False)
    payload = er.run_eval_report(
        mtgs, labels, llm=llm, b2_limit=2, ablation_limit=2, perturb_limit=2
    )
    assert payload["baselines"]["B1+"]["avg_llm_calls"] == 0.0
    assert payload["baselines"]["B2"]["total_cases"] == 2
    assert payload["ablations"]["B3_full"]["total_cases"] == 2
    assert payload["meta"]["stages"]["b2_meetings"] == 2
    assert payload["meta"]["stages"]["ablation_meetings"] == 2
    md = er.render_markdown_report(payload)
    assert "| B1+ |" in md and "층화 표본 `2`곳" in md and "층화 2곳 기준" in md


def test_b2_prime_pre_tier_skip_aligned_and_lesson_ablation_opt_in(tmp_path: Path) -> None:
    """1-A+2-B: B2'는 Tier 3 탐색 생략을 B3와 정렬하고, B3_no_lessons는 opt-in 시에만 실행된다."""
    from eval import benchmark as bm
    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph.agenda_graph import build_agenda_graph
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    assert bm.B2_PRIME_CONFIG.enable_pre_tier_skip is True
    mtgs, labels = _sample_dataset()
    t3_m = mtgs[0]
    t3_ag = next(a for a in t3_m.agendas if a.agenda_type == AgendaType.AUDITOR_RATIFICATION)
    out = build_agenda_graph(
        rule_engine=RuleEngine(),
        llm=MockAgentLLMClient(),
        memory=LocalJsonMemoryStore(tmp_path / "t3"),
        ablation=bm.B2_PRIME_CONFIG,
    ).invoke({"meeting": t3_m, "agenda": t3_ag, "quality_gate": run_quality_gate(t3_m)})
    assert int(out["result"].pre_tier.pre_tier) == 3
    assert out["result"].plan.budget.skip_investigation is True
    assert out["result"].plan.planned_queries == []

    llm = RealAgentLLMClient(force_mock=True, use_cache=False)
    p_opt = er.run_eval_report(
        mtgs, labels, llm=llm, include_ablations=True, include_lesson_ablation=True
    )
    assert len(p_opt["ablations"]) == 5 and "B3_no_lessons" in p_opt["ablations"]
    assert p_opt["lesson_ablation_note"] is None and p_opt["meta"]["stages"]["lesson_ablation"]
