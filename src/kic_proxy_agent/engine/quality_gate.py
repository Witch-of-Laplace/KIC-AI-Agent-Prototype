"""Block 4: 품질 게이트 (코드).

파싱 누락, XBRL 숫자 대조 실패, 필수 원문 ID 누락 시 해당 안건을 무조건 Tier 1로 강제한다.
"""

from __future__ import annotations

from kic_proxy_agent.schemas import AgendaType, MeetingBundle, QualityGateResult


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
        if diff > 1000.0:  # $1,000 초과 불일치 시 실패
            xbrl_failed = True

    # 실데이터 경로(새 필드가 채워짐)만: 추출 근거·신뢰도 검사 (#13)
    if xbrl.evidence_doc_ids is not None or xbrl.extraction_confidence is not None:
        evidence = xbrl.evidence_doc_ids or []
        bad = [d for d in evidence if d not in valid_doc_ids]
        if not evidence or bad:
            reasons.append(f"[GATE-001] 보수 추출 원문 ID 누락·불일치 {bad or evidence}")
            xbrl_failed = True
        if xbrl.extraction_confidence not in ("high", "fallback"):
            reasons.append(f"[GATE-001] 보수 표 추출 신뢰도 {xbrl.extraction_confidence}")
            xbrl_failed = True
        if xbrl.ceo_total_comp_sct_usd is None or xbrl.ceo_total_comp_xbrl_usd is None:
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

    dedup_forced = sorted(set(forced_tier1))
    return QualityGateResult(
        passed=(len(reasons) == 0),
        reasons=reasons,
        forced_tier1_agenda_ids=dedup_forced,
    )
