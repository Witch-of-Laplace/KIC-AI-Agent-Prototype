"""Block 4: 품질 게이트 (코드).

파싱 누락, XBRL 숫자 대조 실패, 필수 원문 ID 누락 시 해당 안건을 무조건 Tier 1로 강제한다.
"""

from __future__ import annotations

import re

from kic_proxy_agent.ingest.comp_extract import CompExtraction, peo_name_matches, peo_total
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, XbrlFact
from kic_proxy_agent.schemas import AgendaType, MeetingBundle, QualityGateResult, XBRLReconciliation

XBRL_TOLERANCE_USD = 1000.0  # $1,000 초과 차이면 대조 실패


def _ctx_year(parsed: ParsedDef14A, fact: XbrlFact) -> str | None:
    ctx = parsed.contexts.get(fact.context_ref)
    if ctx is None:
        return None
    return (ctx.end_date or ctx.instant or "")[:4] or None


def _individual(parsed: ParsedDef14A, fact: XbrlFact) -> str | None:
    """context 차원이 ecd:IndividualAxis 하나뿐이면 그 멤버(예: amzn:JassyMember), 아니면 None."""
    ctx = parsed.contexts.get(fact.context_ref)
    if ctx is None or len(ctx.dims) != 1:
        return None
    axis, member = next(iter(ctx.dims.items()))
    return member if axis.endswith(":IndividualAxis") else None


def _member_is(parsed: ParsedDef14A, member: str, row_name: str) -> bool:
    """IndividualAxis 멤버가 SCT 이름 칸의 사람인가.

    같은 멤버 context의 ecd:PeoName 원문 이름으로 맞추고, 그런 사실이 없을 때만 멤버 이름
    (SridharRamaswamyMember → Sridhar Ramaswamy)의 단어로 맞춘다.
    """
    names = [
        f.text
        for f in parsed.facts
        if f.name == "ecd:PeoName" and f.text and _individual(parsed, f) == member
    ]
    if not names:
        local = member.split(":")[-1].removesuffix("Member")
        names = [" ".join(re.findall(r"[A-Z][a-z]+|[a-z]+", local))]
    return any(peo_name_matches(n, row_name) for n in names)


def _fact_for_year(
    parsed: ParsedDef14A, name: str, year: int | None, peo_name: str | None = None
) -> XbrlFact | None:
    """회계연도(context endDate) 기준 ecd 사실 하나. 고를 수 없으면 None (→ missing → Tier 1).

    - PEO가 여럿인 해는 ecd:IndividualAxis 멤버로 구분하고, SCT PEO(peo_name)와 맞는 멤버만 쓴다.
    - 차원 없는 사실은 그해 IndividualAxis 사실이 없을 때만 쓴다.
    - 고른 사실들의 값이 서로 다르면(표가 둘인데 숫자가 다름) 고르지 않는다.
    context를 모르면 사실이 하나일 때만 쓴다.
    """
    facts = [f for f in parsed.facts if f.name == name and f.value is not None]
    if year is None:
        return None
    by_year = [f for f in facts if _ctx_year(parsed, f) == str(year)]
    members = [(f, _individual(parsed, f)) for f in by_year]
    if any(m for _, m in members):
        picked = [f for f, m in members if m and peo_name and _member_is(parsed, m, peo_name)]
    else:
        picked = [f for f in by_year if not parsed.contexts[f.context_ref].dims]
    if picked:
        return picked[0] if len({f.value for f in picked}) == 1 else None
    if len(facts) == 1 and facts[0].context_ref not in parsed.contexts:
        return facts[0]
    return None


def _latest_xbrl_year(parsed: ParsedDef14A, name: str) -> int | None:
    years = [y for f in parsed.facts if f.name == name and (y := _ctx_year(parsed, f))]
    return max((int(y) for y in years if y.isdigit()), default=None)


def reconcile_xbrl(parsed: ParsedDef14A, ex: CompExtraction) -> XBRLReconciliation:
    """SCT에서 추출한 PEO Total과 Inline XBRL ecd:PeoTotalCompAmt(같은 연도·같은 PEO)를 대조한다.

    다음 중 하나면 missing(→ 게이트 1번 검사가 보수 안건을 Tier 1로)이고 이유를 missing_reason에 남긴다:
    SCT·XBRL 값이 없음, 표 추출 신뢰도 low(값이 같아도 표를 믿지 않음), PEO 행 자체의 추출 문제,
    PEO 행 연도가 XBRL의 최근 회계연도가 아님(최근 연도 행이 빠졌을 수 있음).
    """
    peo = peo_total(ex, parsed)
    row = next((r for r in ex.rows if peo is not None and peo in r.values.values()), None)
    year = row.year if row else None
    total = _fact_for_year(parsed, "ecd:PeoTotalCompAmt", year, row.name if row else None)
    cap = _fact_for_year(parsed, "ecd:PeoActuallyPaidCompAmt", year, row.name if row else None)
    sct = peo.amount if peo else None
    xbrl = total.value if total else None
    latest = _latest_xbrl_year(parsed, "ecd:PeoTotalCompAmt")
    reason = None
    if sct is None:
        reason = "SCT 행 없음" if not ex.rows else "SCT에서 PEO Total을 특정 못 함"
    elif xbrl is None:
        reason = f"{year} 회계연도·PEO의 ecd:PeoTotalCompAmt 없음"
    elif ex.confidence != "high":
        reason = "SCT 표 추출 신뢰도 low (값 비교 보류)"
    elif any(i.startswith(f"{row.name} {row.year}:") for i in ex.issues):
        reason = "PEO 행 추출 문제"
    elif year != latest:
        reason = f"PEO 행 연도 {year} ≠ XBRL 최근 회계연도 {latest}"
    if reason:
        status = "missing"
    else:
        status = "mismatch" if abs(sct - xbrl) > XBRL_TOLERANCE_USD else "matched"
    return XBRLReconciliation(
        ceo_total_comp_sct_usd=sct,
        ceo_total_comp_xbrl_usd=xbrl,
        ceo_cap_xbrl_usd=cap.value if cap else None,
        status=status,
        missing_reason=reason,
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
            + (f" — {xbrl.missing_reason}" if xbrl.missing_reason else "")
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
