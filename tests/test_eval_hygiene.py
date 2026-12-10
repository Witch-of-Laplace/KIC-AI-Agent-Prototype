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
    AuditFailureType,
    AuditResult,
    DocumentChunk,
    InvestigationPlan,
    LessonMemory,
    MeetingBundle,
    RepairAction,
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


def test_pr1_cli_quota_extract_json_cache_uncached_cost_and_eval_guards(tmp_path: Path) -> None:
    from types import SimpleNamespace

    import pytest

    from eval.l2_calibrator import extract_pvp_xbrl_series
    from kic_proxy_agent.ingest.def14a_parser import parse_def14a
    from kic_proxy_agent.llm import ModelRole, RealAgentLLMClient
    from kic_proxy_agent.llm import claude_cli as cc
    from kic_proxy_agent.llm.runtime import RawLLMResponse, is_retryable_llm_error

    # 1. claude_cli plain-text stdout/stderr quota detection + string status_code
    def _plain_quota(*_a, **_kw):
        return SimpleNamespace(returncode=1, stdout=b"You've hit your limit", stderr=b"")

    with pytest.raises(cc.ClaudeCLIQuotaError) as q_exc:
        cc.claude_cli_caller(executable="x", runner=_plain_quota)("sonnet", "s", "u", 0.0, 10)
    assert not is_retryable_llm_error(q_exc.value)
    with pytest.raises(cc.ClaudeCLIError) as s_exc:
        cc.parse_cli_output('{"is_error": true, "api_error_status": "400", "result": "bad"}', "m")
    assert s_exc.value.status_code == 400 and not is_retryable_llm_error(s_exc.value)

    # 2. extract_json rejects broken JSON before caching and heals poisoned cache
    seq = iter(["not-json-at-all", '{"AG-01": "for"}'])
    cli = RealAgentLLMClient(
        cache_dir=tmp_path / "c",
        callers={ModelRole.MINI: lambda m, *_a: RawLLMResponse(next(seq), m, 10, 5)},
    )
    with pytest.raises(ValueError):
        cli.extract_json("sys", "usr")
    assert cli.extract_json("sys", "usr") == {"AG-01": "for"}
    assert cli.extract_json("sys", "usr") == {"AG-01": "for"}
    assert cli.cost_tracker.summary()["cache_hits"] == 1

    # 3. Cached run_agenda_eval preserves uncached avg_cost_krw + diagnostic b3_details
    ac = SampleSecProvider().fetch_meeting("acorp")
    sop = next(a for a in ac.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    lbl = {f"{ac.meeting_id}:{sop.agenda_id}": VoteChoice.AGAINST}
    mock = MockAgentLLMClient()

    def _live_cl(m: str, sp: str, *_a):
        if "InvestigationPlan" in sp:
            eng = RuleEngine()
            pre = eng.evaluate_pre_tier(ac, sop, run_quality_gate(ac))
            bgt = eng.get_search_budget(pre.pre_tier)
            obj = mock.plan_investigation(sop, pre, [], bgt, [], [])
        else:
            bgt = SearchBudget(max_search_turns=0, draft_samples=1, skip_investigation=True)
            pl = InvestigationPlan(agenda_id=sop.agenda_id, hypothesis="h", budget=bgt)
            obj = mock.draft_votes(sop, pl, [], [], [], [])[0]
        return RawLLMResponse(obj.model_dump_json(), m, 1000, 200, cost_usd=0.05)

    def _live_gp(m: str, *_a):
        res = AuditResult(
            passed=True,
            failure_type=AuditFailureType.NONE,
            repair_action=RepairAction.ACCEPT,
            confidence=0.9,
            notes="ok",
        )
        return RawLLMResponse(res.model_dump_json(), m, 500, 100, cost_usd=0.04)

    live_llm = RealAgentLLMClient(
        cache_dir=tmp_path / "lc",
        usd_to_krw=1000.0,
        callers={ModelRole.CLAUDE: _live_cl, ModelRole.GPT: _live_gp},
    )
    m1, _ = bm.run_agenda_eval([ac], lbl, llm=live_llm, anonymize=False)
    det2: list[dict] = []
    m2, _ = bm.run_agenda_eval([ac], lbl, llm=live_llm, anonymize=False, details_out=det2)
    assert m1.avg_cost_krw > 0 and m2.avg_cost_krw == pytest.approx(m1.avg_cost_krw)
    assert "pre_tier" in det2[0] and "audit_failure_type" in det2[0]

    # 4. Perturb clamp, left-digit boundary %, support_eval --blind + invalid count, 52/53w FY
    t_doc = ac.documents[0].model_copy(update={"doc_id": "D1", "text": "Ratio 15.0% and +5.00%"})
    t_ag = sop.model_copy(
        update={
            "source_doc_ids": ["D1"],
            "extracted_facts": {
                "ceo_pay_prev_usd": 1_000_000.0,
                "ceo_pay_curr_usd": 1_050_000.0,
                "ceo_pay_yoy_pct": 5.0,
            },
        }
    )
    t_mtg = ac.model_copy(update={"documents": [t_doc], "agendas": [t_ag]})
    pt = bm.perturb_compensation_yoy(t_mtg, delta_yoy_pct=-150.0)
    assert pt.agendas[0].extracted_facts["ceo_pay_yoy_pct"] == -100.0
    assert "15.0%" in pt.documents[0].text and "-100.0%" in pt.documents[0].text

    b_csv = tmp_path / "blind.csv"
    se.export_citation_support_sample(det2, b_csv, blind=True)
    assert "[BLINDED]" in b_csv.read_text(encoding="utf-8-sig")
    s_csv = tmp_path / "bad.csv"
    s_csv.write_text("rater_a_supported,rater_b_supported\n1,1\n1,\n1,maybe\n", encoding="utf-8")
    sc2 = se.score_citation_support_csv(s_csv)
    assert (sc2["total_rows"], sc2["unlabeled_rows"], sc2["invalid_rows"]) == (3, 1, 1)

    xbrl_html = (
        '<html xmlns:ix="http://www.xbrl.org/2013/inlineXBRL" '
        'xmlns:xbrli="http://www.xbrl.org/2003/instance">'
        '<xbrli:context id="c24"><xbrli:period><xbrli:startDate>2023-12-30</xbrli:startDate>'
        "<xbrli:endDate>2024-12-28</xbrli:endDate></xbrli:period></xbrli:context>"
        '<xbrli:context id="c25"><xbrli:period><xbrli:startDate>2024-12-29</xbrli:startDate>'
        "<xbrli:endDate>2026-01-02</xbrli:endDate></xbrli:period></xbrli:context>"
        '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="c24">100</ix:nonFraction>'
        '<ix:nonFraction name="ecd:PeoTotalCompAmt" contextRef="c25">130</ix:nonFraction>'
        '<ix:nonFraction name="ecd:TotalShareholderRtnAmt" contextRef="c25">110</ix:nonFraction>'
        '<ix:nonFraction name="ecd:PeerGroupTotalShareholderRtnAmt" contextRef="c25">120</ix:nonFraction>'
        "</html>"
    )
    snaps = extract_pvp_xbrl_series(parse_def14a(xbrl_html))
    assert len(snaps) == 1 and snaps[0].fiscal_year == 2025


def test_pr2_proposal_scoped_retrieval_governance_window_and_auditor_hygiene(
    tmp_path: Path,
) -> None:
    from kic_proxy_agent.llm.real_client import _wrap_evidences
    from kic_proxy_agent.schemas import (
        AgendaItem,
        EvidenceItem,
        QualityGateResult,
        XBRLReconciliation,
    )
    from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit, extract_proposal_anchor

    eng = RuleEngine()
    ac = SampleSecProvider().fetch_meeting("acorp")

    # 1. Proposal-scoped retrieval isolates Proposal 10 from Proposal 11 bleed while keeping default untouched
    docs = [
        DocumentChunk(
            doc_id="SEC-PROP-10",
            section="Proposal 10: Shareholder Proposal on Supermajority",
            page=80,
            kind="section",
            text="Shareholder proposal bylaws voting threshold board recommends against.",
        ),
        DocumentChunk(
            doc_id="FN-SEC-PROP-10-1",
            section="Footnote 1 to Proposal 10",
            page=81,
            kind="footnote",
            text="Footnote 1 details supermajority charter provisions.",
        ),
        DocumentChunk(
            doc_id="SEC-PROP-11",
            section="Proposal 11: Shareholder Proposal on Special Meeting",
            page=85,
            kind="section",
            text=(
                "Shareholder proposal bylaws voting threshold board recommends against "
                "shareholder proposal bylaws threshold."
            ),
        ),
        DocumentChunk(
            doc_id="FN-SEC-PROP-11-1",
            section="Footnote 1 to Proposal 11",
            page=86,
            kind="footnote",
            text="Footnote 1 details special meeting ownership threshold bylaws.",
        ),
    ]
    m_multi = ac.model_copy(update={"documents": docs})
    tk = ReadOnlyToolkit(m_multi, eng)
    assert extract_proposal_anchor(["SEC-PROP-10"]) == "PROP-10"
    scoped = tk.search_sections_and_footnotes(
        "Footnote 1 shareholder proposal bylaws threshold",
        top_k=2,
        anchor_proposal_prefix="PROP-10",
    )
    assert [e.doc_id for e in scoped] == ["FN-SEC-PROP-10-1", "SEC-PROP-10"]
    cross = tk.search_sections_and_footnotes(
        "Proposal 11 Footnote 1 threshold", top_k=1, anchor_proposal_prefix="PROP-10"
    )
    assert cross[0].doc_id == "FN-SEC-PROP-11-1"

    # 2. Governance windowing captures late opposition statement without changing SAY_ON_PAY bytes
    long_prop = (
        "Proposal 9 intro "
        + ("background narrative text " * 140)
        + " Statement in Opposition: The Board of Directors recommends a vote AGAINST this supermajority proposal."
    )
    ev = EvidenceItem(
        doc_id="SEC-PROP-9", section="Proposal 9", page=70, kind="section", snippet=long_prop
    )
    w_gov = _wrap_evidences(
        [ev], max_snippet_chars=2500, agenda_type=AgendaType.SHAREHOLDER_PROPOSAL
    )
    assert "Statement in Opposition" in w_gov[0]["content"]
    long_cda = (
        "CD&A overview "
        + ("routine narrative filler " * 140)
        + " Statement in Opposition and special retention award clawback gross-up."
    )
    ev_sop = EvidenceItem(
        doc_id="SEC-CDA", section="CD&A", page=30, kind="section", snippet=long_cda
    )
    assert _wrap_evidences([ev_sop], agenda_type=AgendaType.SAY_ON_PAY) == _wrap_evidences(
        [ev_sop], agenda_type=None
    )

    # 3. max_replan=1 (gate failure) normalizes repair_action to ESCALATE_TIER1; multi-agenda lessons don't collide
    class _AlwaysReplanLLM(MockAgentLLMClient):
        def audit_draft(self, *args, **kwargs):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.MISSING_EVIDENCE,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.5,
                notes="need footnote",
                missing_queries=["Footnote 1"],
            )

    mem_gate = LocalJsonMemoryStore(base_dir=tmp_path / "gate")
    sop = next(a for a in ac.agendas if a.agenda_type == AgendaType.SAY_ON_PAY)
    bad_qg = QualityGateResult(
        meeting_id=ac.meeting_id,
        passed=False,
        xbrl_reconciliation=XBRLReconciliation(status="missing"),
        forced_tier1_agenda_ids=[sop.agenda_id],
    )
    g_gate = ag_mod.build_agenda_graph(rule_engine=eng, llm=_AlwaysReplanLLM(), memory=mem_gate)
    res_gate = g_gate.invoke({"meeting": ac, "agenda": sop, "quality_gate": bad_qg})["result"]
    assert res_gate.replan_count == 1
    assert res_gate.audit.repair_action == RepairAction.ESCALATE_TIER1
    assert len(mem_gate.query_lessons(AgendaType.SAY_ON_PAY, only_confirmed=False)) == 1

    mem_multi = LocalJsonMemoryStore(base_dir=tmp_path / "multi")
    g_multi = ag_mod.build_agenda_graph(rule_engine=eng, llm=_AlwaysReplanLLM(), memory=mem_multi)
    qg_ok = run_quality_gate(ac)
    created: list[list[str]] = []
    for k in (1, 2, 3):
        ag_p = AgendaItem(
            agenda_id=f"AG-P{k}",
            proposal_number=str(k + 5),
            agenda_type=AgendaType.SHAREHOLDER_PROPOSAL,
            title=f"Shareholder Proposal {k}",
            source_doc_ids=[ac.documents[0].doc_id],
        )
        st = g_multi.invoke({"meeting": ac, "agenda": ag_p, "quality_gate": qg_ok})
        created.append(st["created_lesson_ids"])
    all_ls = mem_multi.query_lessons(AgendaType.SHAREHOLDER_PROPOSAL, only_confirmed=False)
    assert len({ls.lesson_id for ls in all_ls}) == 3
    assert len({cid[0] for cid in created}) == 3


def test_scoped_chrome_footer_filter_and_replan_preserves_cited_evidence(tmp_path: Path) -> None:
    from kic_proxy_agent.schemas import AgendaItem, Claim
    from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit

    eng = RuleEngine()
    ac = SampleSecProvider().fetch_meeting("acorp")

    # 1. Scoped search drops running proxy footers, repeated 1-line chrome, and empty chunks; unscoped stays intact
    docs = [
        DocumentChunk(
            doc_id="SEC-PROP-5-EMPTY",
            section="Proposal 5: Share Repurchases Metrics",
            page=140,
            kind="section",
            text="   ",
        ),
        DocumentChunk(
            doc_id="SEC-PROP-5-FT-1",
            section="Proposal 5: Share Repurchases Metrics",
            page=140,
            kind="table",
            text="140 |  | 2025 Proxy Statement",
        ),
        *[
            DocumentChunk(
                doc_id=f"SEC-PROP-5-REP-{i}",
                section="Proposal 5: Share Repurchases Metrics",
                page=140 + i,
                kind="table",
                text=f"{140 + i} | Acme Corporation",
            )
            for i in range(3)
        ],
        DocumentChunk(
            doc_id="SEC-PROP-5-BODY",
            section="Proposal 5: Share Repurchases Metrics",
            page=144,
            kind="table",
            text="Board statement in opposition: share repurchases do not distort executive metrics.",
        ),
    ]
    tk = ReadOnlyToolkit(ac.model_copy(update={"documents": docs}), eng)
    scoped_ids = [
        e.doc_id
        for e in tk.search_sections_and_footnotes(
            "share repurchases metrics", top_k=2, anchor_proposal_prefix="PROP-5"
        )
    ]
    assert scoped_ids == ["SEC-PROP-5-BODY"]
    unscoped_ids = [
        e.doc_id for e in tk.search_sections_and_footnotes("2025 Proxy Statement", top_k=2)
    ]
    assert "SEC-PROP-5-FT-1" not in unscoped_ids

    # 2. Non-SAY_ON_PAY replan preserves previously cited non-source doc while admitting >=1 new hit
    replan_docs = [
        DocumentChunk(
            doc_id="SEC-PROP-4", section="Proposal 4", page=1, kind="section", text="Plan"
        ),
        *[
            DocumentChunk(
                doc_id=f"SEC-PROP-4-OLD-{i}",
                section=f"Proposal 4 Old {i}",
                page=i + 2,
                kind="table",
                text=f"old alpha{i} governance equity plan details table row {i}",
            )
            for i in range(4)
        ],
        *[
            DocumentChunk(
                doc_id=f"SEC-PROP-4-NEW-{i}",
                section=f"Proposal 4 New {i}",
                page=i + 10,
                kind="table",
                text=f"new dilution overhang burnrate zebra{i} reserve increase {i}",
            )
            for i in range(2)
        ],
    ]
    m_rep = ac.model_copy(update={"documents": replan_docs})
    ag_other = AgendaItem(
        agenda_id="AG-4",
        proposal_number="4",
        agenda_type=AgendaType.OTHER,
        title="2021 Equity Plan",
        source_doc_ids=["SEC-PROP-4"],
    )
    seen_ev_ids: list[list[str]] = []

    class _ReplanSpyLLM(MockAgentLLMClient):
        def plan_investigation(self, *args, **kw):
            qs = (
                ["alpha0 alpha1", "alpha2 alpha3"]
                if not kw.get("missing_queries")
                else ["zebra0 dilution", "zebra1 burnrate"]
            )
            return (
                super().plan_investigation(*args, **kw).model_copy(update={"planned_queries": qs})
            )

        def draft_votes(self, *args, **kw):
            ids = [e.doc_id for e in kw["evidences"]]
            seen_ev_ids.append(ids)
            cited = "SEC-PROP-4-OLD-3" if "SEC-PROP-4-OLD-3" in ids else "SEC-PROP-4"
            return [
                d.model_copy(
                    update={
                        "claims": [
                            Claim(statement="c", evidence_ids=[cited], rule_ids=["L1-GOV-01"])
                        ]
                    }
                )
                for d in super().draft_votes(*args, **kw)
            ]

        def audit_draft(self, *args, **kw):
            if len(seen_ev_ids) == 1:
                return AuditResult(
                    passed=False,
                    failure_type=AuditFailureType.MISSING_EVIDENCE,
                    repair_action=RepairAction.REPLAN_SEARCH,
                    confidence=0.6,
                    notes="need dilution",
                    missing_queries=["zebra0"],
                )
            return AuditResult(passed=True, confidence=0.85, notes="ok")

    mem = LocalJsonMemoryStore(base_dir=tmp_path / "replan_cited")
    g = ag_mod.build_agenda_graph(rule_engine=eng, llm=_ReplanSpyLLM(), memory=mem)
    g.invoke({"meeting": m_rep, "agenda": ag_other, "quality_gate": run_quality_gate(m_rep)})
    assert len(seen_ev_ids) == 2
    assert "SEC-PROP-4-OLD-3" in seen_ev_ids[1]
    assert any(d.startswith("SEC-PROP-4-NEW-") for d in seen_ev_ids[1])
    assert len(seen_ev_ids[1]) <= 5  # 1 source + TIER_2 extra_cap(4)


def test_report_tokens_partial_save_and_hygiene_fixes(tmp_path, monkeypatch) -> None:
    """_slice_cost 토큰 집계, 한도 중단 부분 저장, section TOC 필터, 0건 재탐색 정규화, Mock 빈 출처 회피."""
    import json

    from eval import report as rep_mod
    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.engine.tier_engine import RuleEngine
    from kic_proxy_agent.graph import agenda_graph as ag_mod
    from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.llm.runtime import CostTracker
    from kic_proxy_agent.schemas import (
        AgendaItem,
        AgendaType,
        AuditFailureType,
        AuditResult,
        DocumentChunk,
        EvidenceItem,
        InvestigationPlan,
        MeetingBundle,
        RepairAction,
        SearchBudget,
        VoteChoice,
        VoteDraft,
    )
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore
    from kic_proxy_agent.tools.retrieval import _chrome_signature

    # 1. _slice_cost: mock 제외, live + cached non-mock 토큰 합계·평균 집계
    tr = CostTracker()
    tr.record("claude", "claude_cli", "sonnet", "plan", 1000, 200, cached=False, cost_usd=0.01)
    tr.record("claude", "claude_cli", "sonnet", "draft", 3000, 600, cached=True, cost_usd=0.03)
    tr.record("claude", "mock", "mock", "audit", 9999, 9999, cached=False)
    sl = rep_mod._slice_cost(tr, 0, 3, 2)
    assert sl["input_tokens"] == 4000 and sl["output_tokens"] == 800
    assert sl["avg_input_tokens_per_meeting"] == 2000.0
    assert sl["avg_output_tokens_per_meeting"] == 400.0
    assert rep_mod._slice_cost(None, 0, 0, 1)["input_tokens"] == 0

    # 2. eval.report.main: 한도 중단 시 완료된 B3 스냅샷(.partial_b3.json) 기록
    out_json = tmp_path / "r.json"
    monkeypatch.setattr(rep_mod.bm, "load_real_eval_dataset", lambda *a, **kw: ([], {}))

    def _boom(*a, **kw):
        kw["b3_details_out"].append({"case_id": "MTG:AG-1", "predicted_vote": "against"})
        raise ClaudeCLIQuotaError("limit reached")

    monkeypatch.setattr(rep_mod, "run_eval_report", _boom)
    rc = rep_mod.main(["run", "--batch-dir", str(tmp_path), "--only-b3", "--out", str(out_json)])
    assert rc == 2
    snap = json.loads(out_json.with_suffix(".partial_b3.json").read_text(encoding="utf-8"))
    assert snap["partial"] is True and snap["completed_b3_cases"] == 1

    # 3. _chrome_signature: 짧은 section 'Table of Contents'는 제거, 일반 section 제목은 유지
    toc = DocumentChunk(doc_id="S-1", section="P", page=1, text="Table of Contents", kind="section")
    hdr = DocumentChunk(doc_id="S-2", section="P", page=1, text="Executive Summary", kind="section")
    assert _chrome_signature(toc) == "table of contents"
    assert _chrome_signature(hdr) is None

    # 4. node_finalize_tier: 재탐색 신규 근거 0건 단락 시 repair_action을 ESCALATE_TIER1로 정규화
    ag_o = AgendaItem(
        agenda_id="AG-1",
        proposal_number="4",
        title="Plan",
        agenda_type=AgendaType.OTHER,
        source_doc_ids=["SEC-PROP-4"],
    )
    mtg = MeetingBundle(
        meeting_id="MTG-Z",
        cik="0000000002",
        company_name="Z Corp",
        ticker="ZCRP",
        meeting_date="2026-05-01",
        filing_url="https://example.com",
        filing_hash="z",
        collected_at="2026-04-01T00:00:00Z",
        documents=[
            DocumentChunk(
                doc_id="SEC-PROP-4", section="P4", page=1, text="Plan text body", kind="section"
            )
        ],
        agendas=[ag_o],
    )

    class _ZeroNewLLM(MockAgentLLMClient):
        def plan_investigation(self, *args, **kw):
            return (
                super()
                .plan_investigation(*args, **kw)
                .model_copy(update={"planned_queries": ["nonexistenttokenxyz"]})
            )

        def draft_votes(self, *args, **kw):
            return [
                VoteDraft(
                    agenda_id="AG-1",
                    recommended_vote=VoteChoice.FOR,
                    confidence=0.6,
                    summary="ok",
                    claims=[],
                    counter_argument="c",
                )
            ]

        def audit_draft(self, *args, **kw):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.MISSING_EVIDENCE,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.55,
                notes="missing",
                missing_queries=["nonexistenttokenxyz"],
            )

    mem = LocalJsonMemoryStore(base_dir=tmp_path / "zero_new")
    res = ag_mod.build_agenda_graph(rule_engine=RuleEngine(), llm=_ZeroNewLLM(), memory=mem).invoke(
        {"meeting": mtg, "agenda": ag_o, "quality_gate": run_quality_gate(mtg)}
    )["result"]
    assert res.audit.repair_action == RepairAction.ESCALATE_TIER1

    # 5. MockAgentLLMClient.draft_votes: 비보수 안건에서 빈 source_doc_id 건너뛰기
    ag_aud = AgendaItem(
        agenda_id="AG-2",
        proposal_number="3",
        title="Ratify Auditor",
        agenda_type=AgendaType.AUDITOR_RATIFICATION,
        source_doc_ids=["SEC-PROP-3", "SEC-AUDIT-FEES-TABLE-1"],
    )
    evs = [
        EvidenceItem(
            doc_id="SEC-PROP-3", section="P3", page=1, snippet="   ", kind="section", score=1.0
        ),
        EvidenceItem(
            doc_id="SEC-AUDIT-FEES-TABLE-1",
            section="Fees",
            page=2,
            snippet="Audit fees $17.4M",
            kind="table",
            score=1.0,
        ),
    ]
    plan = InvestigationPlan(
        agenda_id="AG-2",
        hypothesis="h",
        required_evidence=[],
        planned_queries=[],
        mapped_rule_ids=["L3-AUD-01"],
        budget=SearchBudget(max_search_turns=0, draft_samples=1, skip_investigation=True),
    )
    draft = MockAgentLLMClient().draft_votes(ag_aud, plan, evs, [], [], [])[0]
    assert draft.claims[0].evidence_ids == ["SEC-AUDIT-FEES-TABLE-1"]


def test_replan_guards_sop_cited_and_routine_tier3_auditor(tmp_path: Path, monkeypatch) -> None:
    """#150: SAY_ON_PAY 인용 보존, RULE_CONFLICT·중복 질의 즉시 보류, 일상 Tier 3 Sonnet 옵트인."""
    import json

    from kic_proxy_agent.engine.quality_gate import run_quality_gate
    from kic_proxy_agent.graph import agenda_graph as ag_mod
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.llm.real_client import RealAgentLLMClient
    from kic_proxy_agent.llm.runtime import ModelRole, RawLLMResponse
    from kic_proxy_agent.schemas import (
        AgendaItem,
        AgendaType,
        AuditFailureType,
        AuditResult,
        Claim,
        EvidenceItem,
        MeetingBundle,
        RepairAction,
        VoteChoice,
        VoteDraft,
    )
    from kic_proxy_agent.tools.memory import LocalJsonMemoryStore

    eng = RuleEngine()
    docs = [
        DocumentChunk(doc_id="SEC-PROP-2", section="P2", page=1, text="Say on pay", kind="section"),
        *[
            DocumentChunk(
                doc_id=f"SEC-OLD-{i}",
                section=f"Old {i}",
                page=10 + i,
                text=f"alpha{i} promotion option award",
                kind="section",
            )
            for i in range(4)
        ],
        *[
            DocumentChunk(
                doc_id=f"SEC-NEW-{i}",
                section=f"New {i}",
                page=20 + i,
                text=f"beta{i} cumulative shareholder return",
                kind="section",
            )
            for i in range(4)
        ],
    ]
    ag_sop = AgendaItem(
        agenda_id="AG-SOP",
        proposal_number="2",
        title="Say on Pay",
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=["SEC-PROP-2"],
        detected_red_flags=["RF-COMP-03"],
    )
    mtg = MeetingBundle(
        meeting_id="MTG-G",
        cik="0000000003",
        company_name="G Corp",
        ticker="GCRP",
        meeting_date="2026-05-01",
        filing_url="https://example.com",
        filing_hash="g",
        collected_at="2026-04-01T00:00:00Z",
        documents=docs,
        agendas=[ag_sop],
    )

    # 1. SAY_ON_PAY replan preserves Pass 1 cited doc + duplicate missing_queries halts at replan_count=1
    seen_evs: list[set[str]] = []

    class _SopDupLLM(MockAgentLLMClient):
        def plan_investigation(self, *a, replan_reason=None, **kw):
            qs = ["beta0 beta1"] if replan_reason else ["alpha0 alpha1"]
            return (
                super()
                .plan_investigation(*a, replan_reason=replan_reason, **kw)
                .model_copy(update={"planned_queries": qs})
            )

        def draft_votes(self, agenda, plan, evidences, *a, **kw):
            ids = {e.doc_id for e in evidences}
            seen_evs.append(ids)
            cite = ["SEC-OLD-0"] if "SEC-OLD-0" in ids else ["SEC-PROP-2"]
            return [
                VoteDraft(
                    agenda_id=agenda.agenda_id,
                    recommended_vote=VoteChoice.AGAINST,
                    confidence=0.7,
                    summary="s",
                    claims=[Claim(statement="c", evidence_ids=cite, rule_ids=["RF-COMP-03"])],
                    counter_argument="ca",
                )
            ]

        def audit_draft(self, *a, **kw):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.MISSING_EVIDENCE,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.6,
                notes="still missing",
                missing_queries=["  BETA0   beta1 "],
            )

    r_dup = ag_mod.build_agenda_graph(
        rule_engine=eng, llm=_SopDupLLM(), memory=LocalJsonMemoryStore(base_dir=tmp_path / "dup")
    ).invoke({"meeting": mtg, "agenda": ag_sop, "quality_gate": run_quality_gate(mtg)})["result"]
    assert len(seen_evs) == 2 and "SEC-OLD-0" in seen_evs[1]
    assert r_dup.replan_count == 1 and r_dup.audit.repair_action == RepairAction.ESCALATE_TIER1

    # 2. RULE_CONFLICT skips replan immediately (replan_count=0)
    class _ConflictLLM(_SopDupLLM):
        def audit_draft(self, *a, **kw):
            return AuditResult(
                passed=False,
                failure_type=AuditFailureType.RULE_CONFLICT,
                repair_action=RepairAction.REPLAN_SEARCH,
                confidence=0.55,
                notes="conflict",
                missing_queries=["other query"],
            )

    r_cf = ag_mod.build_agenda_graph(
        rule_engine=eng, llm=_ConflictLLM(), memory=LocalJsonMemoryStore(base_dir=tmp_path / "cf")
    ).invoke({"meeting": mtg, "agenda": ag_sop, "quality_gate": run_quality_gate(mtg)})["result"]
    assert r_cf.replan_count == 0 and r_cf.audit.repair_action == RepairAction.ESCALATE_TIER1

    # 3. KIC_ROUTINE_TIER3_AUDITOR=sonnet routes routine_tier3=True to CLAUDE and hinted/False to GPT
    used_roles: list[ModelRole] = []
    ok_json = json.dumps(
        {
            "passed": True,
            "failure_type": "none",
            "repair_action": "accept",
            "confidence": 0.9,
            "notes": "ok",
        }
    )

    def _mk_caller(role: ModelRole):
        def _call(sp, up, model, temp, max_tok):
            used_roles.append(role)
            return RawLLMResponse(
                text=ok_json, model=model, input_tokens=10, output_tokens=5, provider="test"
            )

        return _call

    monkeypatch.setenv("KIC_ROUTINE_TIER3_AUDITOR", "sonnet")
    real_llm = RealAgentLLMClient(
        use_cache=False,
        callers={
            ModelRole.CLAUDE: _mk_caller(ModelRole.CLAUDE),
            ModelRole.GPT: _mk_caller(ModelRole.GPT),
        },
    )
    ag_dir = AgendaItem(
        agenda_id="AG-DIR",
        proposal_number="1A",
        title="Director",
        agenda_type=AgendaType.DIRECTOR_ELECTION,
        source_doc_ids=["SEC-PROP-2"],
    )
    mtg_dir = mtg.model_copy(update={"agendas": [ag_dir]})
    ag_mod.build_agenda_graph(
        rule_engine=eng, llm=real_llm, memory=LocalJsonMemoryStore(base_dir=tmp_path / "rt3")
    )
    d_for = VoteDraft(
        agenda_id="AG-DIR",
        recommended_vote=VoteChoice.FOR,
        confidence=0.9,
        summary="ok",
        claims=[Claim(statement="ok", evidence_ids=["SEC-PROP-2"], rule_ids=["L1-DIR-01"])],
        counter_argument="none",
    )
    ev = [
        EvidenceItem(
            doc_id="SEC-PROP-2",
            section="P2",
            page=1,
            snippet="Say on pay",
            kind="section",
            score=1.0,
        )
    ]
    real_llm.audit_draft(ag_dir, d_for, ev, {"SEC-PROP-2"}, {"L1-DIR-01"}, 0, routine_tier3=True)
    real_llm.audit_draft(ag_dir, d_for, ev, {"SEC-PROP-2"}, {"L1-DIR-01"}, 0, routine_tier3=False)
    monkeypatch.delenv("KIC_ROUTINE_TIER3_AUDITOR")
    default_llm = RealAgentLLMClient(
        use_cache=False,
        callers={
            ModelRole.CLAUDE: _mk_caller(ModelRole.CLAUDE),
            ModelRole.GPT: _mk_caller(ModelRole.GPT),
        },
    )
    default_llm.audit_draft(ag_dir, d_for, ev, {"SEC-PROP-2"}, {"L1-DIR-01"}, 0, routine_tier3=True)
    assert used_roles == [ModelRole.CLAUDE, ModelRole.GPT, ModelRole.GPT]
    flags_seen: list[bool] = []

    class _FlagSpyLLM(MockAgentLLMClient):
        supports_routine_tier3_auditor = True

        def audit_draft(self, *a, routine_tier3=False, **kw):
            flags_seen.append(routine_tier3)
            return AuditResult(passed=True, confidence=0.9, notes="ok")

    ag_mod.build_agenda_graph(
        rule_engine=eng, llm=_FlagSpyLLM(), memory=LocalJsonMemoryStore(base_dir=tmp_path / "rt3a")
    ).invoke({"meeting": mtg_dir, "agenda": ag_dir, "quality_gate": run_quality_gate(mtg_dir)})
    ag_mod.build_agenda_graph(
        rule_engine=eng, llm=_FlagSpyLLM(), memory=LocalJsonMemoryStore(base_dir=tmp_path / "rt3b")
    ).invoke({"meeting": mtg, "agenda": ag_sop, "quality_gate": run_quality_gate(mtg)})
    assert flags_seen == [True, False]
