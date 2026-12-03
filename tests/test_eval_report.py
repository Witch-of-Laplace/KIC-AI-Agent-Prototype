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
    assert set(payload["baselines"]) == {"B0", "B1", "B2", "B2'", "B3"}
    assert (
        len(payload["ablations"]) == 5 and payload["ablations"]["B3_full"]["delta_recall_pp"] == 0.0
    )
    assert payload["calibration"]["total_cases"] == 2 and len(payload["review_recall_curve"]) == 9
    assert payload["perturbation_sensitivity"]["tested_cases"] == 2
    b3_c, all_c = (
        payload["cost_summary"]["b3_only"]["calls"],
        payload["cost_summary"]["entire_run"]["calls"],
    )
    assert 0 < b3_c < all_c
    md = er.render_markdown_report(payload)
    assert (
        "5대 기준선 비교 (#31)" in md and "소거 실험 (#32)" in md and "검토량–포착 곡선 (#32)" in md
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
