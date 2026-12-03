"""Block 7 섹션·각주 하이브리드 검색기 단위 테스트 (이슈 #18)."""

from __future__ import annotations

from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import DocumentChunk, MeetingBundle
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit, evaluate_recall_at_k


def _make_meeting(docs: list[DocumentChunk]) -> MeetingBundle:
    return MeetingBundle(
        meeting_id="MTG-RET-1",
        company_name="Gamma Corp",
        ticker="GMC",
        cik="0009999999",
        meeting_date="2026-05-15",
        filing_url="https://www.sec.gov/Archives/edgar/data/9999999/def14a.htm",
        filing_hash="sha256:test-retrieval",
        collected_at="2026-05-01T00:00:00Z",
        kic_holding_weight_bps=18.0,
        agendas=[],
        documents=docs,
    )


def test_bm25_and_footnote_anchor_ranks_exact_footnote_first() -> None:
    """'Footnote 4' 질의 시 일반 섹션보다 정확한 각주(FN-COMP-4)가 최상단에 온다."""
    docs = [
        DocumentChunk(
            doc_id="SEC-OVERVIEW-1",
            section="Executive Summary",
            page=3,
            kind="section",
            text="Compensation overview discusses general stock awards and footnotes across sections.",
        ),
        DocumentChunk(
            doc_id="TBL-COMP-1",
            section="Summary Compensation Table",
            page=41,
            kind="table",
            text="CEO Stock Awards $14.2M (See Footnote 4). Bonus $2.0M (See Footnote 2).",
        ),
        DocumentChunk(
            doc_id="FN-COMP-2",
            section="Summary Compensation Table - Footnote 2",
            page=42,
            kind="footnote",
            text="Footnote 2 describes annual cash bonus targets tied to revenue.",
        ),
        DocumentChunk(
            doc_id="FN-COMP-4",
            section="Summary Compensation Table - Footnote 4",
            page=43,
            kind="footnote",
            text=(
                "Footnote 4: Includes a $7.5M one-time special retention award granted "
                "for acquisition integration, 100% performance-vested over 3 years."
            ),
        ),
    ]
    toolkit = ReadOnlyToolkit(_make_meeting(docs), RuleEngine())

    hits = toolkit.search_sections_and_footnotes("Footnote 4 one-time retention", top_k=3)
    assert hits, "검색 결과가 비어 있으면 안 됩니다"
    assert hits[0].doc_id == "FN-COMP-4"


def test_hybrid_char_ngram_handles_hyphen_and_morphology_variants() -> None:
    """하이픈·어미 변형('say-on-pay' vs 'Say on Pay', 'gross-ups' vs 'gross up')도 매칭된다."""
    docs = [
        DocumentChunk(
            doc_id="SEC-RESP-1",
            section="Shareholder Engagement Response",
            page=18,
            kind="section",
            text=(
                "Following the 2025 Say on Pay advisory vote, the Compensation Committee "
                "eliminated all excise tax gross-ups effective January 2026."
            ),
        ),
        DocumentChunk(
            doc_id="SEC-AUDIT-1",
            section="Audit Committee Report",
            page=60,
            kind="section",
            text="Independent registered public accounting firm fees and ratification.",
        ),
    ]
    toolkit = ReadOnlyToolkit(_make_meeting(docs), RuleEngine())

    hits = toolkit.search_sections_and_footnotes("say-on-pay excise grossup", top_k=2)
    assert hits
    assert hits[0].doc_id == "SEC-RESP-1"


def test_optional_dense_scorer_fuses_with_bm25_via_rrf() -> None:
    """외부 dense_scorer(예: pgvector 코사인 유사도)가 주입되면 어휘 미스매치도 RRF로 포착한다."""
    docs = [
        DocumentChunk(
            doc_id="FN-DIR-ATT",
            section="Board Attendance Footnote 3",
            page=24,
            kind="footnote",
            text="Ms. Lee missed three meetings due to scheduled medical surgery.",
        ),
        DocumentChunk(
            doc_id="SEC-MISC",
            section="General Meeting Logistics",
            page=2,
            kind="section",
            text="Shareholders may attend the virtual annual meeting online.",
        ),
    ]

    def fake_pgvector_scorer(query: str, doc: DocumentChunk) -> float:
        return 0.96 if ("hospitalization" in query and doc.doc_id == "FN-DIR-ATT") else 0.05

    toolkit = ReadOnlyToolkit(_make_meeting(docs), RuleEngine(), dense_scorer=fake_pgvector_scorer)
    hits = toolkit.search_sections_and_footnotes("director hospitalization excuse", top_k=2)
    assert hits
    assert hits[0].doc_id == "FN-DIR-ATT"


def test_evaluate_recall_at_k_computes_exact_rate_and_misses() -> None:
    """각주 질의 세트 Recall@5 평가 유틸이 적중률과 누락 질의를 정확히 보고한다."""
    docs = [
        DocumentChunk(
            doc_id="FN-COMP-4",
            section="Summary Compensation Table - Footnote 4",
            page=43,
            kind="footnote",
            text="Footnote 4: One-time performance retention grant $7.5M.",
        ),
        DocumentChunk(
            doc_id="FN-DIR-1",
            section="Director Attendance Footnote 1",
            page=19,
            kind="footnote",
            text="Footnote 1: Attended 68% of meetings due to planned surgery.",
        ),
    ]
    toolkit = ReadOnlyToolkit(_make_meeting(docs), RuleEngine())
    query_set = [
        ("Footnote 4 one-time retention", {"FN-COMP-4"}),
        ("attendance surgery footnote", {"FN-DIR-1"}),
        ("unrelated poison pill charter", {"NON-EXISTENT"}),
    ]

    report = evaluate_recall_at_k(toolkit, query_set, k=5)
    assert report.total_queries == 3
    assert report.hits == 2
    assert report.k == 5
    assert report.recall_at_k_pct == 66.67
    assert len(report.missed_queries) == 1
    assert report.missed_queries[0] == "unrelated poison pill charter"


def test_domain_synonym_expansion_recovers_recoupment_stockholder_and_280g() -> None:
    """보수·지배구조 동의어(clawback↔recoupment, gross-up↔280G, shareholder↔stockholder)를 포착한다."""
    docs = [
        DocumentChunk(
            doc_id="SEC-RECOUP",
            section="Incentive Recoupment Policy",
            page=20,
            kind="section",
            text="The Board enforces executive compensation recoupment and recovery upon restatement.",
        ),
        DocumentChunk(
            doc_id="SEC-280G",
            section="Change-in-Control Tax Treatment",
            page=31,
            kind="section",
            text="No Section 280G parachute tax reimbursements are provided upon termination.",
        ),
        DocumentChunk(
            doc_id="SEC-OUTREACH",
            section="Stockholder Outreach",
            page=12,
            kind="section",
            text="Extensive stockholder outreach followed the advisory vote on executive pay.",
        ),
        DocumentChunk(
            doc_id="SEC-EXACT-CLAWBACK",
            section="Clawback Summary",
            page=21,
            kind="section",
            text="Our clawback policy applies to all named executive officers.",
        ),
    ]
    tk = ReadOnlyToolkit(_make_meeting(docs), RuleEngine())
    # 원문 정확 일치가 동의어보다 우선하되, 동의어 문서도 상위 2건 안에 회수된다
    cb_hits = [h.doc_id for h in tk.search_sections_and_footnotes("clawback policy", top_k=2)]
    assert cb_hits[0] == "SEC-EXACT-CLAWBACK" and "SEC-RECOUP" in cb_hits
    assert tk.search_sections_and_footnotes("excise gross-up", top_k=2)[0].doc_id == "SEC-280G"
    assert (
        tk.search_sections_and_footnotes("shareholder outreach", top_k=2)[0].doc_id
        == "SEC-OUTREACH"
    )
