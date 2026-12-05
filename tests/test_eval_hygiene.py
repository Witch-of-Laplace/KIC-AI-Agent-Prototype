"""평가·에이전트 위생 수정 회귀 테스트 (그룹 1)."""

from __future__ import annotations

from pathlib import Path

from eval import benchmark as bm
from eval import report as er
from eval import support_eval as se
from kic_proxy_agent.engine.quality_gate import run_quality_gate
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.graph import agenda_graph as ag_mod
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.real_client import (
    DEFAULT_MAX_SNIPPET_CHARS,
    DEFAULT_MAX_TABLE_SNIPPET_CHARS,
    _enforce_plan_budget,
)
from kic_proxy_agent.schemas import (
    AgendaType,
    DocumentChunk,
    InvestigationPlan,
    LessonMemory,
    MeetingBundle,
    SearchBudget,
    Tier,
    VoteChoice,
)
from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
from kic_proxy_agent.tools.sec_ingest import SampleSecProvider


def test_b1_plus_anonymize_excerpts_and_unread_citations() -> None:
    ac = SampleSecProvider().fetch_meeting("acorp").model_copy(update={"cik": "0000320193"})
    sop = next(a for a in ac.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    f = {"ceo_pay_yoy_pct": 35.0, "company_tsr_pct": 5.0, "peer_median_tsr_pct": 15.0}
    u1 = {"detected_red_flags": [], "prior_year_support_pct": 92.0, "extracted_facts": f}
    s1 = sop.model_copy(update=u1)
    m1 = ac.model_copy(update={"agendas": [s1], "prior_kic_votes": []})
    lbl1 = {f"{m1.meeting_id}:{s1.agenda_id}": VoteChoice.AGAINST}
    assert bm.run_b1_plus([m1], lbl1)[1][0].predicted_vote == VoteChoice.AGAINST

    tid = "SEC-SCT-2025-TABLE-1"
    tbl = DocumentChunk(
        doc_id=tid, section="SCT 2025", page=10, kind="table", text="CIK 320193 /data/320193/a.htm"
    )
    sct_f = {"sct": {"confidence": "high", "doc_ids": [tid]}}
    s2 = sop.model_copy(update={"source_doc_ids": [tid], "extracted_facts": sct_f})
    raw = ac.model_copy(update={"documents": [tbl], "agendas": [s2]})
    anon = bm.anonymize_meeting_for_eval(raw)
    assert anon.agendas[0].extracted_facts["sct"]["doc_ids"] == ["SEC-SCT-20XX-TABLE-1"]
    assert run_quality_gate(anon).passed and "320193" not in anon.documents[0].text
    assert bm.audit_anonymization_leaks(raw, anon) == []

    dt = DocumentChunk(
        doc_id="SEC-COMP-TABLE-1", section="SCT", page=42, kind="table", text="R " * 2200
    )
    ds = DocumentChunk(
        doc_id="SEC-COMP-RESP-1",
        section="CD&A",
        page=38,
        kind="section",
        text="A. " * 900 + "clawback gross-up " + "B. " * 300,
    )
    du = DocumentChunk(doc_id="SEC-UNREAD-99", section="Other", page=99, kind="section", text="U.")
    rest = [d for d in ac.documents if d.doc_id not in {dt.doc_id, ds.doc_id}]
    s3 = sop.model_copy(update={"source_doc_ids": [dt.doc_id, ds.doc_id]})
    m3 = ac.model_copy(update={"documents": [dt, ds, du, *rest], "agendas": [s3]})
    lbl3 = {f"{m3.meeting_id}:{sop.agenda_id}": VoteChoice.FOR}
    det: list[dict] = []
    bm.run_agenda_eval([m3], lbl3, llm=MockAgentLLMClient(), anonymize=False, details_out=det)
    assert 1200 < len(det[0]["evidences"][dt.doc_id]) <= DEFAULT_MAX_TABLE_SNIPPET_CHARS
    assert 1200 < len(det[0]["evidences"][ds.doc_id]) <= DEFAULT_MAX_SNIPPET_CHARS

    class _Bad(MockAgentLLMClient):
        def draft_votes(self, *a, **kw):
            out = super().draft_votes(*a, **kw)
            return [
                d.model_copy(
                    update={
                        "claims": [d.claims[0].model_copy(update={"evidence_ids": [du.doc_id]})]
                    }
                )
                for d in out
            ]

    _, cs = bm.run_agenda_eval([m3], lbl3, llm=_Bad(), ablation=bm.B2_PRIME_CONFIG, anonymize=False)
    assert cs[0].supported_claims == 0


def test_planner_lessons_rules_cache_and_report_metrics(tmp_path: Path, monkeypatch) -> None:
    eng, mem = RuleEngine(), LocalJsonMemoryStore(base_dir=tmp_path / "mem")
    for lid, ok in (("LES-NO", False), ("LES-OK", True)):
        lm = LessonMemory(
            lesson_id=lid,
            agenda_type=AgendaType.SAY_ON_PAY,
            trigger="auditor_failure",
            lesson_text=lid,
            confirmed_by_human=ok,
        )
        mem.save_lesson(lm)
    seen: list[list[str]] = []

    class _Spy(MockAgentLLMClient):
        def plan_investigation(self, *a, **kw):
            seen.append([x.lesson_id for x in (a[5] if len(a) > 5 else kw["lessons"])])
            p = super().plan_investigation(*a, **kw)
            return p.model_copy(update={"mapped_rule_ids": [*p.mapped_rule_ids, "L9-FAKE"]})

    builds, orig = 0, ag_mod.ReadOnlyToolkit

    def _cnt(*a, **kw):
        nonlocal builds
        builds += 1
        return orig(*a, **kw)

    monkeypatch.setattr(ag_mod, "ReadOnlyToolkit", _cnt)
    ac = SampleSecProvider().fetch_meeting("acorp")
    sop = next(a for a in ac.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    g = ag_mod.build_agenda_graph(rule_engine=eng, llm=_Spy(), memory=mem)
    out = g.invoke({"meeting": ac, "agenda": sop, "quality_gate": run_quality_gate(ac)})
    assert all("LES-NO" not in x for x in seen) and any("LES-OK" in x for x in seen)
    assert "L9-FAKE" not in out["result"].plan.mapped_rule_ids and builds == 1
    bgt = SearchBudget(max_search_turns=2, draft_samples=1, skip_investigation=False)
    pl = InvestigationPlan(
        agenda_id=sop.agenda_id,
        hypothesis="h",
        planned_queries=["q"],
        mapped_rule_ids=["L1-COMP-01", "L9-X"],
        budget=bgt,
    )
    enf = _enforce_plan_budget(pl, sop, bgt, eng.map_rules_for_agenda(AgendaType.SAY_ON_PAY))
    assert "L9-X" not in enf.mapped_rule_ids and "L1-COMP-01" in enf.mapped_rule_ids

    cs = [
        bm.EvalCase("c1", VoteChoice.AGAINST, Tier.TIER_1, VoteChoice.AGAINST),
        bm.EvalCase("c2", VoteChoice.AGAINST, Tier.TIER_2, VoteChoice.FOR),
        bm.EvalCase("c3", VoteChoice.FOR, Tier.TIER_2, VoteChoice.FOR),
        bm.EvalCase("c4", VoteChoice.FOR, Tier.TIER_3, VoteChoice.FOR),
    ]
    assert bm.compute_vote_metrics(cs)["vote_against_recall_pct"] == 50.0
    br = bm.compute_base_rate_adjusted_metrics(cs, actual_against_base_rate=0.10)
    assert br["expected_human_review_rate_pct"] == 55.0 and br["expected_tier1_rate_pct"] == 5.0
    csv_p = tmp_path / "s.csv"
    csv_p.write_text(
        "rater_a_supported,rater_b_supported\n1,1\n1,1\n1,1\n1,1\n1,0\n", encoding="utf-8-sig"
    )
    sc = se.score_citation_support_csv(csv_p)
    assert sc["cohens_kappa"] == 0.0 and sc["pabak"] == 0.6

    paths = sorted(Path("data/samples").glob("*.json"))
    base = [MeetingBundle.model_validate_json(p.read_text(encoding="utf-8")) for p in paths]
    mtgs, lbl = [], {}
    for i, v in enumerate(
        (VoteChoice.AGAINST, VoteChoice.FOR, VoteChoice.AGAINST, VoteChoice.FOR), 1
    ):
        m = base[0 if v == VoteChoice.AGAINST else 1].model_copy(
            update={"meeting_id": f"M{i}", "cik": f"000000000{i}"}
        )
        mtgs.append(m)
        aid = next(a for a in m.agendas if a.agenda_type == AgendaType.SAY_ON_PAY).agenda_id
        lbl[f"{m.meeting_id}:{aid}"] = v
    p = er.run_eval_report(
        mtgs, lbl, llm=MockAgentLLMClient(), b2_limit=2, include_ablations=False, perturb_limit=2
    )
    assert (
        p["b3_on_b2_subset"]["total_cases"] == 2
        and p["base_rate_adjusted_b3"]["base_rate_pct"] == 9.69
    )
    assert p["perturbation_sensitivity"]["directions"] == {"up": 1, "down": 1}
    md = er.render_markdown_report(p)
    assert "동일 2곳 짝 비교" in md and "실제 보수 반대 기저율" in md and "양방향" in md
