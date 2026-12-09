"""이슈 #31(포착률·B3−B2′·검토량) & #32(소거·확신도 보정·검토량-포착 곡선) 통합 평가 리포트 CLI."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from eval import benchmark as bm
from kic_proxy_agent.llm.runtime import ModelRole, estimate_cost
from kic_proxy_agent.schemas import MeetingBundle, Tier, VoteChoice


def _caught(c: bm.EvalCase) -> bool:
    return c.predicted_tier in (Tier.TIER_1, Tier.TIER_2) or c.predicted_vote == VoteChoice.AGAINST


def _llm_mode(llm: Any) -> str:
    fn = getattr(llm, "has_live_backend", None)
    if not callable(fn):
        return "custom"
    cl, gp = bool(fn(ModelRole.CLAUDE)), bool(fn(ModelRole.GPT))
    return "live" if (cl and gp) else ("partial_live" if (cl or gp) else "mock")


def _slice_cost(tracker: Any, start: int, end: int, n_meetings: int) -> dict[str, Any]:
    if tracker is None:
        return {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "avg_input_tokens_per_meeting": 0.0,
            "avg_output_tokens_per_meeting": 0.0,
            "billed_krw": 0.0,
            "uncached_krw": 0.0,
            "avg_per_meeting_krw": 0.0,
        }
    recs = tracker.records()[start:end]

    def _uncached_krw(r: Any) -> float:
        rep = getattr(r, "reported_cost_usd", None)
        if rep is not None:
            return round(float(rep) * tracker.usd_to_krw, 4)
        return estimate_cost(
            r.model,
            r.input_tokens,
            r.output_tokens,
            pricing=tracker.pricing,
            usd_to_krw=tracker.usd_to_krw,
        )[1]

    non_mock = [r for r in recs if r.provider != "mock"]
    in_tok = sum(r.input_tokens for r in non_mock)
    out_tok = sum(r.output_tokens for r in non_mock)
    uncached = sum(_uncached_krw(r) for r in non_mock)
    return {
        "calls": len(recs),
        "live_calls": sum(1 for r in non_mock if not r.cached),
        "cache_hits": sum(1 for r in recs if r.cached),
        "input_tokens": in_tok,
        "output_tokens": out_tok,
        "avg_input_tokens_per_meeting": round(in_tok / n_meetings, 1) if n_meetings else 0.0,
        "avg_output_tokens_per_meeting": round(out_tok / n_meetings, 1) if n_meetings else 0.0,
        "billed_krw": round(sum(r.cost_krw for r in recs), 4),
        "uncached_krw": round(uncached, 4),
        "avg_per_meeting_krw": round(uncached / n_meetings, 2) if n_meetings else 0.0,
    }


def _changed(base: list[bm.EvalCase], other: list[bm.EvalCase]) -> list[str]:
    m = {c.case_id: c for c in base}
    return [
        c.case_id
        for c in other
        if c.case_id in m
        and (c.predicted_vote, c.predicted_tier)
        != (m[c.case_id].predicted_vote, m[c.case_id].predicted_tier)
    ]


def compute_paired_from_cases(
    m_b2p: bm.EvalMetrics,
    cases_b2p: list[bm.EvalCase],
    m_b3: bm.EvalMetrics,
    cases_b3: list[bm.EvalCase],
) -> bm.PairedComparisonReport:
    """이미 실행된 B2'·B3 사례 목록으로 McNemar 짝 비교를 중복 호출 없이 계산한다."""
    m = {c.case_id: c for c in cases_b2p}
    pairs = [
        (c, m[c.case_id])
        for c in cases_b3
        if c.case_id in m and c.ground_truth_kic_vote == VoteChoice.AGAINST
    ]
    b3_only = [c.case_id for c, p in pairs if _caught(c) and not _caught(p)]
    b2p_only = [c.case_id for c, p in pairs if not _caught(c) and _caught(p)]
    return bm.PairedComparisonReport(
        b2_prime=m_b2p,
        b3=m_b3,
        recall_gain_pp=round(m_b3.against_recall_pct - m_b2p.against_recall_pct, 2),
        cost_reduction_pct=bm.estimate_cost_reduction_pct(m_b2p.avg_llm_calls, m_b3.avg_llm_calls),
        paired_flips=_changed(cases_b2p, cases_b3),
        mcnemar_p_value=bm.mcnemar_exact_p_value(len(b3_only), len(b2p_only)),
        b3_only_caught=b3_only,
        b2_prime_only_caught=b2p_only,
    )


def _progress_b2_caller(caller: Any, meetings: list[MeetingBundle], tracker: Any | None) -> Any:
    """B2 통째 입력 실행 시 회사별 진행률·누적 비용을 stderr에 출력하는 래퍼."""
    total, idx = len(meetings), 0

    def _wrapped(prompt: str) -> dict[str, str]:
        nonlocal idx
        m = meetings[idx] if idx < total else None
        idx += 1
        rec_start = len(tracker.records()) if tracker is not None else 0
        out = caller(prompt)
        tag = (m.ticker or m.cik) if m is not None else f"#{idx}"
        if tracker is not None:
            recs = tracker.records()[rec_start:]
            live_n = sum(1 for r in recs if not r.cached and r.provider != "mock")
            cache_n = sum(1 for r in recs if r.cached)
            cum_usd = tracker.summary()["total_cost_usd"]
            print(
                f"[B2 {idx}/{total}] {tag} | calls={len(recs)} (live={live_n}, cache={cache_n}) "
                f"| cum=${cum_usd:.4f}",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(f"[B2 {idx}/{total}] {tag}", file=sys.stderr, flush=True)
        return out

    return _wrapped


def run_eval_report(
    meetings: list[MeetingBundle],
    labels: dict[str, VoteChoice],
    *,
    llm: Any,
    whole_proxy_llm: Any | None = None,
    anonymize: bool = True,
    rule_engine: Any | None = None,
    include_b2: bool = True,
    include_b2_prime: bool = True,
    include_ablations: bool = True,
    include_lesson_ablation: bool = False,
    b2_limit: int | None = None,
    ablation_limit: int | None = None,
    perturb_limit: int = 0,
    delta_yoy_pct: float = 35.0,
    b3_details_out: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """#31·#32 전 항목을 B3→B2'→B2 순으로 단일 패스 실행·집계한다 (B3 결과를 전 지표에 재사용)."""
    from kic_proxy_agent.engine.baselines import (
        MockWholeProxyLLM,
        predict_all,
        predict_b2,
        to_eval_cases,
    )

    tracker = getattr(llm, "cost_tracker", None)
    r0 = len(tracker.records()) if tracker is not None else 0
    mtgs = [
        m for m in meetings if any(f"{m.meeting_id}:{a.agenda_id}" in labels for a in m.agendas)
    ]
    is_live = _llm_mode(llm) != "mock"
    kw = {"llm": llm, "anonymize": anonymize, "rule_engine": rule_engine}
    # 1. 결정론적 기준선(B0·B1·B1+)은 LLM 호출 0회로 즉시 산출
    base_preds = predict_all(mtgs, llm=None, engine=rule_engine)
    baseline_cases: dict[str, list[bm.EvalCase]] = {
        name: to_eval_cases(preds, labels) for name, preds in base_preds.items()
    }
    baselines = {name: bm.compute_metrics(name, cs) for name, cs in baseline_cases.items()}
    baselines["B1+"], baseline_cases["B1+"] = bm.run_b1_plus(mtgs, labels, rule_engine=rule_engine)
    # 2. B3를 가장 먼저 실행해 핵심 지표와 #33 50건 표본 추출을 우선 확보 (#150, #31)
    b0 = len(tracker.records()) if tracker is not None else 0
    b3_details: list[dict[str, Any]] = b3_details_out if b3_details_out is not None else []
    m_b3, cases_b3 = bm.run_agenda_eval(
        mtgs,
        labels,
        ablation=bm.ABLATION_PRESETS[0],
        details_out=b3_details,
        progress_label=("B3" if is_live else None),
        **kw,
    )
    b1 = len(tracker.records()) if tracker is not None else 0
    baselines["B3"] = m_b3
    baseline_cases["B3"] = cases_b3

    # 3. B2' 짝 비교 (선택 생략 가능, 완화안: 1샘플 + Opus 감사 유지)
    paired: bm.PairedComparisonReport | None = None
    if include_b2_prime:
        m_b2p, cases_b2p = bm.run_b2_prime(
            mtgs, labels, progress_label=("B2'" if is_live else None), **kw
        )
        baselines["B2'"] = m_b2p
        baseline_cases["B2'"] = cases_b2p
        paired = compute_paired_from_cases(m_b2p, cases_b2p, m_b3, cases_b3)

    # 4. B2 통째 입력 기준선 (층화 표본 축소 가능, 예: --b2-limit 30; 동일 표본 B3도 0비용 병기)
    b2_mtgs = bm.stratified_meeting_subset(mtgs, labels, b2_limit) if include_b2 else []
    b3_on_b2_subset: dict[str, Any] | None = None
    if include_b2:
        b2_caller = whole_proxy_llm or getattr(llm, "call_whole_proxy", None) or MockWholeProxyLLM()
        if is_live:
            b2_caller = _progress_b2_caller(b2_caller, b2_mtgs, tracker)
        cases_b2 = to_eval_cases(predict_b2(b2_mtgs, b2_caller), labels)
        baselines["B2"] = bm.compute_metrics("B2", cases_b2)
        baseline_cases["B2"] = cases_b2
        if 0 < len(b2_mtgs) < len(mtgs):
            b2_ids = {f"{m.meeting_id}:{a.agenda_id}" for m in b2_mtgs for a in m.agendas}
            sub_b3 = [c for c in cases_b3 if c.case_id in b2_ids]
            b3_on_b2_subset = {
                **asdict(bm.compute_metrics("B3 (B2 표본)", sub_b3)),
                **bm.compute_vote_metrics(sub_b3),
            }

    # 5. 소거 실험 (층화 표본 지정 시 B3_full 기준도 동일 부분표본에서 0비용 재집계해 짝 비교 유지)
    ab_mtgs = (
        bm.stratified_meeting_subset(mtgs, labels, ablation_limit) if include_ablations else []
    )
    if include_ablations and len(ab_mtgs) < len(mtgs):
        ab_ids = {f"{m.meeting_id}:{a.agenda_id}" for m in ab_mtgs for a in m.agendas}
        ab_b3_m = bm.compute_metrics("B3_full", [c for c in cases_b3 if c.case_id in ab_ids])
    else:
        ab_b3_m = m_b3
    ablations: dict[str, dict[str, Any]] = {
        "B3_full": {**asdict(ab_b3_m), "delta_recall_pp": 0.0, "delta_review_pp": 0.0}
    }
    ab_presets = (
        [
            cfg
            for cfg in bm.ABLATION_PRESETS[1:]
            if include_lesson_ablation or cfg.name != "B3_no_lessons"
        ]
        if include_ablations
        else []
    )
    for cfg in ab_presets:
        am, _ = bm.run_agenda_eval(
            ab_mtgs,
            labels,
            ablation=cfg,
            progress_label=(f"ablation:{cfg.name}" if is_live else None),
            **kw,
        )
        ablations[cfg.name] = {
            **asdict(am),
            "delta_recall_pp": round(am.against_recall_pct - ab_b3_m.against_recall_pct, 2),
            "delta_review_pp": round(am.human_review_rate_pct - ab_b3_m.human_review_rate_pct, 2),
        }

    pert_summary: dict[str, Any] | None = None
    if perturb_limit > 0 and mtgs:
        pert_pool = [m for m in mtgs if bm.is_perturbable_meeting(m)]
        p_src = bm.stratified_meeting_subset(pert_pool, labels, perturb_limit)
        mag = abs(delta_yoy_pct)
        p_mtgs: list[MeetingBundle] = []
        n_up, n_down = 0, 0
        for m in p_src:
            has_ag = any(
                labels.get(f"{m.meeting_id}:{a.agenda_id}") == VoteChoice.AGAINST for a in m.agendas
            )
            step = -mag if has_ag else mag
            n_down += int(has_ag)
            n_up += int(not has_ag)
            p_mtgs.append(bm.perturb_compensation_yoy(m, delta_yoy_pct=step))
        pert_m, pert_cases = bm.run_agenda_eval(
            p_mtgs, labels, progress_label=("perturb" if is_live else None), **kw
        )
        chg = _changed(cases_b3, pert_cases)
        n_pt = len(pert_cases)
        pert_summary = {
            "delta_yoy_pct": delta_yoy_pct,
            "bidirectional": True,
            "directions": {"up": n_up, "down": n_down},
            "skipped_unperturbable_meetings": len(mtgs) - len(pert_pool),
            "tested_cases": n_pt,
            "changed_cases": len(chg),
            "change_rate_pct": round(len(chg) / n_pt * 100.0, 2) if n_pt else 0.0,
            "changed_ids": chg,
            "metrics": asdict(pert_m),
        }

    r1 = len(tracker.records()) if tracker is not None else 0
    missed = [
        d["case_id"]
        for d, c in zip(b3_details, cases_b3)
        if c.ground_truth_kic_vote == VoteChoice.AGAINST and not _caught(c)
    ]
    over_rev = [
        d["case_id"]
        for d, c in zip(b3_details, cases_b3)
        if c.ground_truth_kic_vote == VoteChoice.FOR
        and c.predicted_tier in (Tier.TIER_1, Tier.TIER_2)
    ]
    vote_metrics = {name: bm.compute_vote_metrics(cs) for name, cs in baseline_cases.items()}
    base_rate_adjusted_all = {
        name: bm.compute_base_rate_adjusted_metrics(cs) for name, cs in baseline_cases.items()
    }
    ag_total = m_b3.actual_against_count
    ag_caught = sum(_caught(c) for c in cases_b3 if c.ground_truth_kic_vote == VoteChoice.AGAINST)
    base_rate_b3 = {
        **base_rate_adjusted_all.get("B3", bm.compute_base_rate_adjusted_metrics(cases_b3)),
        "against_recall_ci95_pct": bm.wilson_ci_pct(ag_caught, ag_total),
    }
    paired_dict = asdict(paired) if paired is not None else None
    if paired_dict is not None and "B2'" in vote_metrics and "B3" in vote_metrics:
        paired_dict["vote_recall_gain_pp"] = round(
            vote_metrics["B3"]["vote_against_recall_pct"]
            - vote_metrics["B2'"]["vote_against_recall_pct"],
            2,
        )
        by_b2p = {c.case_id: c for c in baseline_cases["B2'"]}
        v_pairs = [
            (c, by_b2p[c.case_id])
            for c in cases_b3
            if c.case_id in by_b2p and c.ground_truth_kic_vote == VoteChoice.AGAINST
        ]
        v_b3_only = [
            c.case_id
            for c, p in v_pairs
            if c.predicted_vote == VoteChoice.AGAINST and p.predicted_vote != VoteChoice.AGAINST
        ]
        v_b2p_only = [
            c.case_id
            for c, p in v_pairs
            if c.predicted_vote != VoteChoice.AGAINST and p.predicted_vote == VoteChoice.AGAINST
        ]
        paired_dict["vote_mcnemar_p_value"] = bm.mcnemar_exact_p_value(
            len(v_b3_only), len(v_b2p_only)
        )
        paired_dict["vote_b3_only_caught"] = v_b3_only
        paired_dict["vote_b2_prime_only_caught"] = v_b2p_only
    if paired_dict is not None and "B2'" in baselines and "B3" in baselines:
        paired_dict["review_rate_diff_pp"] = round(
            baselines["B3"].human_review_rate_pct - baselines["B2'"].human_review_rate_pct,
            2,
        )
        paired_dict["citation_support_gain_pp"] = round(
            baselines["B3"].citation_support_rate_pct - baselines["B2'"].citation_support_rate_pct,
            2,
        )
    pre_tier_skip_red = (
        bm.estimate_cost_reduction_pct(
            ablations["B3_no_pre_tier_skip"]["avg_llm_calls"],
            ablations["B3_full"]["avg_llm_calls"],
        )
        if "B3_no_pre_tier_skip" in ablations
        else None
    )
    lesson_ablation_note = (
        "B3_no_lessons는 단일 시즌 일괄 평가에서 미확정 교훈 자동 주입 차단 불변식(only_confirmed=True) "
        "준수로 B3_full과 동일(교훈 0건)하므로 배치 소거에서 제외하고 단위·전이 테스트로 분리 검증"
        if (include_ablations and not include_lesson_ablation)
        else None
    )
    return {
        "meta": {
            "llm_mode": _llm_mode(llm),
            "anonymize": anonymize,
            "meetings": len(mtgs),
            "labeled_cases": len(cases_b3),
            "stages": {
                "b2": include_b2,
                "b2_meetings": len(b2_mtgs),
                "b2_prime": include_b2_prime,
                "ablations": include_ablations,
                "lesson_ablation": bool(include_ablations and include_lesson_ablation),
                "ablation_meetings": len(ab_mtgs),
            },
        },
        "targets": {
            "against_recall_ge_90": m_b3.against_recall_pct >= 90.0,
            "b3_minus_b2_prime_ge_10pp": (
                paired.recall_gain_pp >= 10.0 if paired is not None else None
            ),
            "human_review_le_60": m_b3.human_review_rate_pct <= 60.0,
            "tier1_le_20": m_b3.tier1_rate_pct <= 20.0,
        },
        "baselines": {k: asdict(v) for k, v in baselines.items()},
        "baseline_vote_metrics": vote_metrics,
        "base_rate_adjusted_baselines": base_rate_adjusted_all,
        "b3_on_b2_subset": b3_on_b2_subset,
        "base_rate_adjusted_b3": base_rate_b3,
        "paired_b3_vs_b2_prime": paired_dict,
        "pre_tier_skip_call_reduction_pct": pre_tier_skip_red,
        "ablations": ablations,
        "lesson_ablation_note": lesson_ablation_note,
        "calibration": asdict(bm.compute_confidence_calibration(cases_b3)),
        "review_recall_curve": [asdict(p) for p in bm.compute_review_recall_curve(cases_b3)],
        "error_analysis": {
            "missed_against_count": len(missed),
            "missed_against_ids": missed,
            "over_reviewed_for_count": len(over_rev),
            "over_reviewed_for_ids": over_rev,
            "replan_triggered_count": sum(1 for d in b3_details if d["replan_count"] > 0),
            "deferred_count": sum(1 for d in b3_details if d["judgment_deferred"]),
            "quality_gate_failed_count": sum(1 for d in b3_details if not d["quality_gate_passed"]),
        },
        "perturbation_sensitivity": pert_summary,
        "cost_summary": {
            "b3_only": _slice_cost(tracker, b0, b1, len(mtgs)),
            "entire_run": _slice_cost(tracker, r0, r1, len(mtgs)),
        },
        "b3_details": b3_details,
    }


def render_markdown_report(payload: dict[str, Any]) -> str:
    """#31·#32 평가 결과 JSON을 한글 마크다운 리포트로 렌더링한다."""
    meta, tgt, paired = payload["meta"], payload["targets"], payload.get("paired_b3_vs_b2_prime")
    cal, err = payload["calibration"], payload["error_analysis"]
    stages = meta.get("stages") or {}
    b3_cost, pf = payload["cost_summary"]["b3_only"], {True: "PASS", False: "FAIL", None: "SKIP"}
    vote_m = payload.get("baseline_vote_metrics") or {}
    vote_gap = (
        f" · 순수 투표 격차: **{paired['vote_recall_gain_pp']:+.2f}%p**"
        if paired is not None and paired.get("vote_recall_gain_pp") is not None
        else ""
    )
    rev_gap = (
        f" · 검토량 차이: **{paired['review_rate_diff_pp']:+.2f}%p**"
        if paired is not None and paired.get("review_rate_diff_pp") is not None
        else ""
    )
    cite_gap = (
        f" · 인용 근거율 차이: **{paired['citation_support_gain_pp']:+.2f}%p**"
        if paired is not None and paired.get("citation_support_gain_pp") is not None
        else ""
    )
    paired_line = (
        f"- 포착률 격차: **{paired['recall_gain_pp']:+.2f}%p** (McNemar `p = {paired['mcnemar_p_value']}`){vote_gap}{rev_gap}{cite_gap} · 호출 절감률: **{paired['cost_reduction_pct']}%** · B3 단독 `{len(paired['b3_only_caught'])}`건 · B2′ 단독 `{len(paired['b2_prime_only_caught'])}`건"
        if paired is not None
        else "- B2′ 짝 비교: 생략됨 (`--only-b3` 모드)"
    )
    b2_n, ab_n = stages.get("b2_meetings"), stages.get("ablation_meetings")
    b3_b2_sub = payload.get("b3_on_b2_subset")
    b2_note: list[str] = []
    if b2_n and b2_n < meta["meetings"]:
        b2_note.append(
            f"- *참고*: `B2`는 350k자 통째 입력 비용 제약상 층화 표본 `{b2_n}`곳에서 측정"
        )
        if b3_b2_sub:
            b2_note.append(
                f"- *동일 {b2_n}곳 짝 비교*: `B3 (B2 표본)` 포착 `{b3_b2_sub['against_recall_pct']}%` · 투표 포착 `{b3_b2_sub['vote_against_recall_pct']}%` · 투표 F1 `{b3_b2_sub['vote_against_f1_pct']}%` · 검토 `{b3_b2_sub['human_review_rate_pct']}%`"
            )
    br = payload.get("base_rate_adjusted_b3") or {}
    br_note = (
        [
            f"- 2026 KIC 실제 보수 반대 기저율(`{br['base_rate_pct']}%`) 가중 환산: 사람 검토 **{br['expected_human_review_rate_pct']}%** (찬성 `{br['for_review_rate_pct']}%` / 반대 `{br['against_review_rate_pct']}%`) · Tier 1 **{br['expected_tier1_rate_pct']}%**"
        ]
        if br.get("base_rate_pct")
        else []
    )
    ab_hdr = (
        f"## 3. 소거 실험 (층화 {ab_n}곳 기준, #32)"
        if ab_n and ab_n < meta["meetings"]
        else "## 3. 소거 실험 (#32)"
    )

    def _base_row(n: str, m: dict[str, Any]) -> str:
        vm = vote_m.get(n) or {}
        v_rec = vm.get("vote_against_recall_pct", "-")
        v_f1 = vm.get("vote_against_f1_pct", "-")
        return f"| {n} | {m['total_cases']} | {m['actual_against_count']} | {m['against_recall_pct']} | {v_rec} | {v_f1} | {m['human_review_rate_pct']} | {m['tier1_rate_pct']} | {m['avg_llm_calls']} | {m['avg_cost_krw']} |"

    lines = [
        "# KIC 의결권 Agent 평가 리포트 (#31 · #32)",
        f"- 실행 모드: `{meta['llm_mode']}` · 익명화: `{meta['anonymize']}` · 주총 `{meta['meetings']}`건 · 보수 안건 `{meta['labeled_cases']}`건",
        f"- 목표 점검: 포착 ≥90% **{pf[tgt['against_recall_ge_90']]}** · B3−B2′ ≥+10%p **{pf[tgt['b3_minus_b2_prime_ge_10pp']]}** · 검토 ≤60% **{pf[tgt['human_review_le_60']]}** · Tier 1 ≤20% **{pf[tgt['tier1_le_20']]}**",
        "",
        "## 1. 5대 기준선 비교 (#31)",
        "| 기준선 | 사례 | 실제 반대 | 포착률(%) | 투표 포착(%) | 투표 F1(%) | 사람 검토(%) | Tier 1(%) | 평균 호출 | 평균 비용(원) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        *(
            _base_row(n, m)
            for n in ("B0", "B1", "B1+", "B2", "B2'", "B3")
            if (m := payload["baselines"].get(n))
        ),
        *b2_note,
        "",
        "## 2. B3 vs B2′ 짝 비교 · 오류 · 비용 (#31 · #33)",
        paired_line,
        *br_note,
        f"- 오류 요약: 반대 미포착 `{err['missed_against_count']}`건 · 찬성 과잉 검토 `{err['over_reviewed_for_count']}`건 · 재계획 `{err['replan_triggered_count']}`건 · 판단 보류 `{err['deferred_count']}`건",
        f"- B3 단독 비용: 호출 `{b3_cost['calls']}`회 · 비캐시 환산 `{b3_cost['uncached_krw']}`원 (주총당 평균 `{b3_cost['avg_per_meeting_krw']}`원)"
        + (
            f" · 평균 토큰 입력 `{b3_cost.get('avg_input_tokens_per_meeting', 0.0):,.1f}` / 출력 `{b3_cost.get('avg_output_tokens_per_meeting', 0.0):,.1f}`"
            if (b3_cost.get("input_tokens") or b3_cost.get("output_tokens"))
            else ""
        ),
        "",
        ab_hdr,
        "| 구성 | 포착률(%) | Δ포착(%p) | 사람 검토(%) | Δ검토(%p) | 평균 호출 |",
        "|---|---:|---:|---:|---:|---:|",
        *(
            f"| {n} | {a['against_recall_pct']} | {a['delta_recall_pp']:+.2f} | {a['human_review_rate_pct']} | {a['delta_review_pp']:+.2f} | {a['avg_llm_calls']} |"
            for n, a in payload["ablations"].items()
        ),
        *(
            [f"- *참고*: {payload['lesson_ablation_note']}"]
            if payload.get("lesson_ablation_note")
            else []
        ),
        "",
        f"## 4. 확신도 보정 (ECE=`{cal['ece']}`, 평균 확신도=`{cal['mean_confidence']}`, 정확도=`{cal['overall_accuracy']}`) (#32)",
        "| 구간 | 건수 | 평균 확신도 | 실측 정확도 | Gap |",
        "|---|---:|---:|---:|---:|",
        *(
            f"| [{b['lower']:.1f}, {b['upper']:.1f}) | {b['count']} | {b['mean_confidence']:.4f} | {b['empirical_accuracy']:.4f} | {b['gap']:.4f} |"
            for b in cal["bins"]
        ),
        "",
        "## 5. 검토량–포착 곡선 (#32)",
        "| 임계치(τ) | 사람 검토(%) | 반대 포착률(%) | 검토 건수 | 포착 건수 |",
        "|---:|---:|---:|---:|---:|",
        *(
            f"| {p['confidence_threshold']:.2f} | {p['human_review_rate_pct']} | {p['against_recall_pct']} | {p['reviewed_count']} | {p['caught_against_count']} |"
            for p in payload["review_recall_curve"]
        ),
    ]
    if ps := payload.get("perturbation_sensitivity"):
        ps_hdr = (
            f"## 6. 수치 교란 민감도 (양방향 ΔYoY=±{abs(ps['delta_yoy_pct']):.1f}%p)"
            if ps.get("bidirectional")
            else f"## 6. 수치 교란 민감도 (ΔYoY={ps['delta_yoy_pct']:+.1f}%p)"
        )
        lines += [
            "",
            ps_hdr,
            f"- 검증 `{ps['tested_cases']}`건 중 판정·Tier 변화 `{ps['changed_cases']}`건 (`{ps['change_rate_pct']}%`)",
        ]
    return "\n".join(lines) + "\n"


def _write_text(path: Path | None, text: str) -> None:
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """#31·#32 통합 평가 리포트 CLI (`run` / `render`)."""
    from kic_proxy_agent.llm import RealAgentLLMClient

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="KIC #31·#32 통합 평가 리포트 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("run")
    for flag in ("--batch-dir", "--targets", "--out", "--md-out"):
        pr.add_argument(flag, type=Path, required=(flag == "--batch-dir"), default=None)
    pr.add_argument("--limit", type=int, default=None)
    pr.add_argument("--live", action="store_true")
    pr.add_argument("--only-b3", action="store_true", help="B0·B1·B1+·B3만 실행 (B2·B2'·소거 생략)")
    pr.add_argument("--skip-b2", action="store_true", help="B2 통째 입력 기준선 생략")
    pr.add_argument("--b2-limit", type=int, default=None, help="B2 통째 입력 층화 표본 수 (예: 30)")
    pr.add_argument(
        "--ablation-limit",
        type=int,
        default=None,
        help="소거 실험(기본 3종, -Lessons 제외) 층화 표본 수 (예: 40)",
    )
    pr.add_argument(
        "--include-lesson-ablation",
        action="store_true",
        help="단일 시즌 배치에서 B3_no_lessons 소거도 함께 실행 (기본 생략)",
    )
    pr.add_argument("--no-ablations", action="store_true")
    pr.add_argument("--perturb-limit", type=int, default=0)
    pr.add_argument("--delta-yoy", type=float, default=35.0)
    p_ren = sub.add_parser("render")
    p_ren.add_argument("--in", dest="in_json", type=Path, required=True)
    p_ren.add_argument("--md-out", type=Path, default=None)
    args = ap.parse_args(argv)
    if args.cmd == "render":
        payload = json.loads(args.in_json.read_text(encoding="utf-8"))
    else:
        from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError

        mtgs, labels = bm.load_real_eval_dataset(args.batch_dir, args.targets, limit=args.limit)
        llm = RealAgentLLMClient(
            force_mock=not args.live, use_cache=args.live, load_dotenv=args.live
        )
        partial_b3: list[dict[str, Any]] = []
        try:
            payload = run_eval_report(
                mtgs,
                labels,
                llm=llm,
                include_b2=not (args.skip_b2 or args.only_b3),
                include_b2_prime=not args.only_b3,
                include_ablations=not (args.no_ablations or args.only_b3),
                include_lesson_ablation=args.include_lesson_ablation,
                b2_limit=args.b2_limit,
                ablation_limit=args.ablation_limit,
                perturb_limit=args.perturb_limit,
                delta_yoy_pct=args.delta_yoy,
                b3_details_out=partial_b3,
            )
        except ClaudeCLIQuotaError as exc:
            sm = llm.cost_tracker.summary()
            saved_note = ""
            if args.out is not None and partial_b3:
                partial_path = args.out.with_suffix(".partial_b3.json")
                _write_text(
                    partial_path,
                    json.dumps(
                        {
                            "partial": True,
                            "completed_b3_cases": len(partial_b3),
                            "elapsed_cost_summary": _slice_cost(
                                llm.cost_tracker,
                                0,
                                len(llm.cost_tracker.records()),
                                len(partial_b3),
                            ),
                            "b3_details": partial_b3,
                        },
                        ensure_ascii=False,
                        indent=2,
                    ),
                )
                saved_note = f"완료된 B3 {len(partial_b3)}건 스냅샷 저장: {partial_path}\n"
            print(
                f"[한도 중단] Claude 구독 사용량 한도 도달: {exc}\n"
                f"누적 호출 {sm['total_calls']}회 (live {sm['live_calls']}, cache {sm['cache_hits']}) · "
                f"신규 정가 환산 ${sm['total_cost_usd']:.4f} ({sm['total_cost_krw']:,.0f}원)\n"
                f"{saved_note}"
                "이미 완료된 호출은 data/cache/llm/에 캐시되었습니다. "
                "한도 초기화 후 동일 명령을 재실행하면 캐시 히트로 이어서 진행됩니다.",
                file=sys.stderr,
            )
            return 2
        _write_text(args.out, json.dumps(payload, ensure_ascii=False, indent=2))
    md = render_markdown_report(payload)
    _write_text(args.md_out, md)
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
