"""Block 4: 품질 게이트 (코드).

파싱 누락, XBRL 숫자 대조 실패, 필수 원문 ID 누락 시 해당 안건을 무조건 Tier 1로 강제한다.
"""

from __future__ import annotations

from kic_proxy_agent.ingest.comp_extract import CompExtraction, peo_total
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, XbrlFact
from kic_proxy_agent.schemas import AgendaType, MeetingBundle, QualityGateResult, XBRLReconciliation

XBRL_TOLERANCE_USD = 1000.0  # $1,000 초과 차이면 대조 실패


def _fact_for_year(parsed: ParsedDef14A, name: str, year: int | None) -> XbrlFact | None:
    """회계연도(context endDate) 기준 ecd 사실. context를 모르면 사실이 하나일 때만 쓴다."""
    facts = [f for f in parsed.facts if f.name == name and f.value is not None]
    if year is None:
        return None
    by_year = [
        f
        for f in facts
        if (ctx := parsed.contexts.get(f.context_ref))
        and (ctx.end_date or ctx.instant or "")[:4] == str(year)
        and not ctx.dims
    ]
    if by_year:
        return by_year[0]
    if len(facts) == 1 and facts[0].context_ref not in parsed.contexts:
        return facts[0]
    return None


def reconcile_xbrl(parsed: ParsedDef14A, ex: CompExtraction) -> XBRLReconciliation:
    """SCT에서 추출한 PEO Total과 Inline XBRL ecd:PeoTotalCompAmt(같은 연도)를 대조한다."""
    peo = peo_total(ex, parsed)
    row = next((r for r in ex.rows if peo is not None and peo in r.values.values()), None)
    year = row.year if row else None
    total = _fact_for_year(parsed, "ecd:PeoTotalCompAmt", year)
    cap = _fact_for_year(parsed, "ecd:PeoActuallyPaidCompAmt", year)
    sct = peo.amount if peo else None
    xbrl = total.value if total else None
    if sct is None or xbrl is None or ex.confidence != "high":
        # 추출 신뢰도가 낮으면 대조 결과를 믿지 않는다 → 게이트 1번 검사가 보수 안건을 Tier 1로
        status = "missing"
    else:
        status = "mismatch" if abs(sct - xbrl) > XBRL_TOLERANCE_USD else "matched"
    return XBRLReconciliation(
        ceo_total_comp_sct_usd=sct,
        ceo_total_comp_xbrl_usd=xbrl,
        ceo_cap_xbrl_usd=cap.value if cap else None,
        status=status,
    )


def run_quality_gate(meeting: MeetingBundle) -> QualityGateResult:
    """수집·추출 결과의 정합성을 검증하고 실패 안건을 Tier 1 강제 목록에 등록한다."""
    reasons: list[str] = []
    forced_tier1: list[str] = []
    valid_doc_ids = {doc.doc_id for doc in meeting.documents}

    # 1. XBRL 숫자 대조 실패 체크 (보수 안건)
    xbrl = meeting.xbrl_reconciliation
    xbrl_failed = xbrl.status != "matched"
    if (
        not xbrl_failed
        and xbrl.ceo_total_comp_sct_usd is not None
        and xbrl.ceo_total_comp_xbrl_usd is not None
    ):
        diff = abs(xbrl.ceo_total_comp_sct_usd - xbrl.ceo_total_comp_xbrl_usd)
        if diff > XBRL_TOLERANCE_USD:  # $1,000 초과 불일치 시 실패
            xbrl_failed = True

    if xbrl_failed:
        reasons.append(
            f"[GATE-001] XBRL 보수 숫자 대조 실패 (status={xbrl.status}, "
            f"SCT={xbrl.ceo_total_comp_sct_usd}, XBRL={xbrl.ceo_total_comp_xbrl_usd})"
        )
        for agenda in meeting.agendas:
            if agenda.agenda_type == AgendaType.SAY_ON_PAY:
                forced_tier1.append(agenda.agenda_id)

    # 2. 안건별 원문 위치(source_doc_ids) 유효성 체크
    for agenda in meeting.agendas:
        if not agenda.source_doc_ids:
            reasons.append(f"[GATE-001] {agenda.agenda_id}: 연결된 원문 위치 없음")
            forced_tier1.append(agenda.agenda_id)
            continue
        missing_ids = [d for d in agenda.source_doc_ids if d not in valid_doc_ids]
        if missing_ids:
            reasons.append(
                f"[GATE-001] {agenda.agenda_id}: 존재하지 않는 원문 ID 참조 {missing_ids}"
            )
            forced_tier1.append(agenda.agenda_id)

    # 3. 보수 표 추출(#13) 신뢰도·인용 원문 ID 검사 (extracted_facts["sct"]가 있는 안건만)
    for agenda in meeting.agendas:
        sct = agenda.extracted_facts.get("sct")
        if not isinstance(sct, dict):
            continue
        if sct.get("confidence") != "high":
            reasons.append(
                f"[GATE-001] {agenda.agenda_id}: 보수 표 추출 신뢰도 낮음 {sct.get('issues')}"
            )
            forced_tier1.append(agenda.agenda_id)
        cited = sct.get("doc_ids") or []
        missing = [d for d in cited if d not in valid_doc_ids]
        if not cited or missing:
            reasons.append(f"[GATE-001] {agenda.agenda_id}: 보수 표 원문 ID 누락 {missing}")
            forced_tier1.append(agenda.agenda_id)

    dedup_forced = sorted(set(forced_tier1))
    return QualityGateResult(
        passed=(len(reasons) == 0),
        reasons=reasons,
        forced_tier1_agenda_ids=dedup_forced,
    )
