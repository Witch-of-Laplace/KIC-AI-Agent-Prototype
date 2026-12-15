"""Block 4: 품질 게이트 (코드).

파싱 누락, XBRL 숫자 대조 실패, 필수 원문 ID 누락 시 해당 안건을 무조건 Tier 1로 강제한다.
"""

from __future__ import annotations

import re

from kic_proxy_agent.ingest.comp_extract import (
    XBRL_ROUNDING_CAP,
    XBRL_TOLERANCE_USD,
    CompExtraction,
    SctRow,
    anchor_peo_rows,
    fiscal_year_of,
    peo_name_matches,
    peo_rows,
    xbrl_tolerance,
)
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, XbrlFact
from kic_proxy_agent.schemas import (
    AgendaType,
    MeetingBundle,
    PeoReconciliation,
    QualityGateResult,
    XBRLReconciliation,
)

__all__ = ["XBRL_ROUNDING_CAP", "XBRL_TOLERANCE_USD"]  # 다른 모듈이 여기서 가져다 쓴다

_tolerance = xbrl_tolerance


def _row_issue_owner(issue: str, ex: CompExtraction) -> SctRow | None:
    """'{이름} {연도}: …' 꼴 행 단위 문제의 그 행. 표 단위 문제(머리행·칸 수·연도 없음 등)면 None."""
    return next((r for r in ex.rows if issue.startswith(f"{r.name} {r.year}:")), None)


def _only_other_rows_bad(ex: CompExtraction, peo: SctRow) -> bool:
    """표 신뢰도가 low인 원인이 모두 그 PEO 행이 아닌 행(다른 임원·PEO의 지난 연도)의 행 단위 문제인가.

    표 단위 문제가 하나라도 있으면 행을 잘못 나눴을 수 있으므로 False (#150 결정 1).
    """
    if not ex.issues:
        return False
    owners = [_row_issue_owner(i, ex) for i in ex.issues]
    return all(o is not None and (o.name, o.year) != (peo.name, peo.year) for o in owners)


PEO_TOTAL = "ecd:PeoTotalCompAmt"
PEO_CAP = "ecd:PeoActuallyPaidCompAmt"


def _ctx_year(parsed: ParsedDef14A, fact: XbrlFact) -> str | None:
    ctx = parsed.contexts.get(fact.context_ref)
    if ctx is None:
        return None
    if ctx.end_date:  # 1월 첫 주에 끝나는 52/53주 회계연도는 앞 해 (EXEL)
        year = fiscal_year_of(ctx.end_date)
        return str(year) if year else None
    return (ctx.instant or "")[:4] or None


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
        names = [" ".join(re.findall(r"[A-Z][a-z]+|[a-z]+", local)), *_linked_names(parsed, member)]
    return any(peo_name_matches(n, row_name) for n in names)


def _linked_names(parsed: ParsedDef14A, member: str) -> list[str]:
    """이름 없는 멤버(ceg:Peo1Member)를 같은 해 차원 없는 ecd:PeoName에 잇는다 (CEG).

    그해 ecd:PeoTotalCompAmt 멤버가 이 멤버 하나뿐이고, 같은 해 차원 없는 PeoTotalCompAmt 값이
    모두 이 멤버 값과 같고, 그해 차원 없는 PeoName이 하나일 때만 그 이름을 이 멤버의 이름으로 본다.
    """
    out = []
    years = {_ctx_year(parsed, f) for f in parsed.facts if _individual(parsed, f) == member}
    for year in sorted(y for y in years if y and y.isdigit()):
        if _year_members(parsed, PEO_TOTAL, int(year)) != [member]:
            continue
        facts = [f for f in parsed.facts if f.name == PEO_TOTAL and _ctx_year(parsed, f) == year]
        plain = {f.value for f in facts if _no_dims(parsed, f)}
        mine = {f.value for f in facts if _individual(parsed, f) == member}
        peo_names = [
            f.text
            for f in parsed.facts
            if f.name == "ecd:PeoName"
            and f.text
            and _ctx_year(parsed, f) == year
            and _no_dims(parsed, f)
        ]
        if plain and None not in plain and plain == mine and len(set(peo_names)) == 1:
            out.append(peo_names[0])
    return list(dict.fromkeys(out))


def _no_dims(parsed: ParsedDef14A, fact: XbrlFact) -> bool:
    ctx = parsed.contexts.get(fact.context_ref)
    return ctx is not None and not ctx.dims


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


def _year_members(parsed: ParsedDef14A, name: str, year: int | None) -> list[str]:
    """그해 name 사실이 쓴 ecd:IndividualAxis 멤버 (xsi:nil 사실 포함, 원문 순서)."""
    if year is None:
        return []
    members = (
        _individual(parsed, f)
        for f in parsed.facts
        if f.name == name and _ctx_year(parsed, f) == str(year)
    )
    return list(dict.fromkeys(m for m in members if m))


def _peo_members(parsed: ParsedDef14A) -> set[str]:
    """어느 해든 ecd:PeoTotalCompAmt 또는 ecd:PeoName에 쓰인 ecd:IndividualAxis 멤버."""
    return {
        m
        for f in parsed.facts
        if f.name in (PEO_TOTAL, "ecd:PeoName") and (m := _individual(parsed, f))
    }


def _member_facts(parsed: ParsedDef14A, name: str, year: int, member: str) -> list[XbrlFact]:
    """그해 그 멤버의 name 사실 전부 (xsi:nil 포함)."""
    return [
        f
        for f in parsed.facts
        if f.name == name and _ctx_year(parsed, f) == str(year) and _individual(parsed, f) == member
    ]


def _member_fact(parsed: ParsedDef14A, name: str, year: int, member: str) -> XbrlFact | None:
    """그해 그 멤버의 값 있는 사실 하나.

    중복 태그 값이 서로 다르면 고르지 않는다. 단 표마다 반올림만 다른 중복(AFG 11,042,500 /
    11,042,543)은 차이가 허용치 안일 때 첫 사실을 고르고, _check_peo가 중복 값 모두와 대조한다.
    """
    picked = [f for f in _member_facts(parsed, name, year, member) if f.value is not None]
    values = [f.value for f in picked if f.value is not None]
    if not values or max(values) - min(values) > XBRL_TOLERANCE_USD:
        return None
    return picked[0]


def _not_peo_that_year(
    parsed: ParsedDef14A, year: int, member: str, row: SctRow | None, peo_names: set[str]
) -> bool:
    """그해 PEO가 아니었다고 태그된 멤버인가 (전임·후임 PEO를 PVP 표에 0·'N/A'로 둔 공시).

    - 값이 모두 0 (LUV Kelly·OSCR Schlosser): 그 사람 SCT 행이 그해 PEO 행(PeoName·CEO 직함)이 아니면
    - 값이 모두 nil (WDAY Fernandez): 그해 SCT 행 자체가 없을 때만. 행이 있으면 그해 일부를 PEO로
      일했는데 값을 못 읽은 것일 수 있다 (SNOW Slootman) → 대조 불가(missing)로 둔다
    """
    facts = _member_facts(parsed, PEO_TOTAL, year, member)
    if not facts:
        return False
    if all(f.value == 0 for f in facts):
        return row is None or row.name not in peo_names
    return all(f.value is None for f in facts) and row is None


def _member_row(ex: CompExtraction, parsed: ParsedDef14A, year: int, member: str) -> SctRow | None:
    """멤버(PeoName 원문 이름, 없으면 멤버 이름)와 맞는 그해 SCT 행. 없거나 여럿이면 None."""
    rows = [r for r in ex.rows if r.year == year and _member_is(parsed, member, r.name)]
    return rows[0] if len(rows) == 1 else None


def _check_peo(
    parsed: ParsedDef14A,
    ex: CompExtraction,
    row: SctRow,
    total: XbrlFact | None,
    cap: XbrlFact | None,
    latest: int | None,
    member: str | None = None,
    duplicates: list[XbrlFact] | None = None,
) -> PeoReconciliation:
    """PEO 한 명의 대조. 값·표·행·연도 중 하나라도 믿을 수 없으면 missing.

    duplicates: 같은 멤버·연도 중복 사실 값 — 하나라도 SCT와 허용치 넘게 다르면 mismatch.
    """
    tol = _tolerance(total)
    sct_value = row.values.get("total")
    sct = sct_value.amount if sct_value else None
    xbrl = total.value if total else None
    reason = None
    if sct is None:
        reason = "SCT에서 PEO Total을 특정 못 함"
    elif xbrl is None:
        reason = f"{row.year} 회계연도·PEO의 ecd:PeoTotalCompAmt 없음"
    elif any(i.startswith(f"{row.name} {row.year}:") for i in ex.issues):
        reason = "PEO 행 추출 문제"
    elif ex.confidence != "high" and not _only_other_rows_bad(ex, row):
        # 다른 행의 합계 오류만 있으면 PEO 행은 XBRL로 따로 확인한다 (#150 결정 1)
        reason = "SCT 표 추출 신뢰도 low (값 비교 보류)"
    elif row.year != latest:
        reason = f"PEO 행 연도 {row.year} ≠ XBRL 최근 회계연도 {latest}"
    if reason:
        status = "missing"
    else:
        # 중복 사실은 각자 밝힌 정밀도로 대조한다
        pairs = [
            (xbrl, tol),
            *((f.value, _tolerance(f)) for f in duplicates or [] if f.value is not None),
        ]
        far = any(abs(sct - v) > t for v, t in pairs)
        status = "mismatch" if far else "matched"
    return PeoReconciliation(
        name=row.name,
        member=member,
        year=row.year,
        sct_usd=sct,
        xbrl_usd=xbrl,
        cap_xbrl_usd=cap.value if cap else None,
        status=status,
        missing_reason=reason,
        tolerance_usd=tol,
    )


def _peo_checks(
    parsed: ParsedDef14A, ex: CompExtraction
) -> tuple[list[PeoReconciliation], str | None]:
    """대조할 PEO 목록. PEO를 정할 수 없으면 ([], 이유).

    SCT PEO 행(peo_rows)의 최근 연도에 XBRL ecd:PeoTotalCompAmt가 IndividualAxis 멤버로 나뉘어
    있으면 그 멤버 전부가 그해 PEO다(공시 회사가 PEO별로 태그한 값). 멤버마다 SCT 행을 하나씩
    찾아 대조하고, 한 멤버라도 행을 못 찾으면 missing이다. 멤버 사실이 없는 PeoName 행(AMZN
    2025 Bezos — PVP 표 'N/A')은 그해 PEO 보수가 공시되지 않은 사람이라 대조하지 않는다.
    단 그 사람이 어느 해에도 PEO 멤버(PeoTotalCompAmt·PeoName)로 태그되지 않았거나, 그해
    PeoTotalCompAmt에 멤버 아닌 사실이 섞여 있으면 누구 값인지 확인할 수 없으므로 missing이다.
    멤버 구분이 없는 해는 PEO 행이 하나일 때만 대조한다.
    """
    anchors = anchor_peo_rows(ex, parsed)
    if anchors:
        # XBRL PEO 총보수 값으로 행을 정했다: 이름·연도 표기 규칙 없이 대조한다.
        # 연도 정렬은 anchor가 확인했으므로 최근 연도 비교는 그 행 연도로 둔다
        return [
            _check_peo(
                parsed,
                ex,
                a.row,
                a.facts[0],
                _cap_fact(parsed, a.xbrl_year, a.member),
                a.row.year,
                a.member,
                a.facts,
            )
            for a in anchors
        ], None
    rows = peo_rows(ex, parsed)
    if not rows:
        return [], "SCT 행 없음" if not ex.rows else "SCT에서 PEO Total을 특정 못 함"
    year = rows[0].year
    latest = _latest_xbrl_year(parsed, PEO_TOTAL)
    members = _year_members(parsed, PEO_TOTAL, year)
    if not members:
        if len({r.name for r in rows}) != 1:
            return [], f"{year} 회계연도 PEO가 여럿인데 XBRL에 ecd:IndividualAxis 구분 없음"
        row = rows[0]
        total = _fact_for_year(parsed, PEO_TOTAL, year, row.name)
        cap = _fact_for_year(parsed, PEO_CAP, year, row.name)
        return [_check_peo(parsed, ex, row, total, cap, latest)], None
    year_facts = [
        f for f in parsed.facts if f.name == PEO_TOTAL and _ctx_year(parsed, f) == str(year)
    ]
    member_values = {f.value for f in year_facts if _individual(parsed, f)}
    if any(
        _individual(parsed, f) is None and f.value is not None and f.value not in member_values
        for f in year_facts
    ):
        # 멤버 사실과 멤버 아닌 사실이 섞인 해: 어느 PEO 값인지 모르는 사실을 버리지 않는다.
        # 멤버 사실 값을 그대로 되풀이한 멤버 아닌 사실(BMRN·QSR·CARG PVP 표 합계 열)은 정보가 같다
        return (
            [],
            f"{year} 회계연도 ecd:PeoTotalCompAmt에 IndividualAxis 멤버 아닌 사실이 섞여 있음",
        )
    known = _peo_members(parsed)
    for r in rows:
        if any(_member_is(parsed, m, r.name) for m in members):
            continue
        if not any(_member_is(parsed, m, r.name) for m in known):
            # 그해 멤버 사실이 없는 사람은 회사가 PEO별로 태그한 사람(다른 해 멤버 사실·PeoName)
            # 일 때만 '그해 값 미공시(N/A)'로 보고 대조에서 뺀다
            return [], f"{year} 회계연도 PEO {r.name}의 XBRL 멤버 사실을 찾지 못함"
    checks = []
    peo_names = {r.name for r in rows}
    for m in members:
        row = _member_row(ex, parsed, year, m)
        if _not_peo_that_year(parsed, year, m, row, peo_names):
            continue  # 그해 PEO가 아니었다고 태그된 전임·후임 PEO는 대조하지 않는다
        if row is None:
            return [], f"{year} 회계연도 PEO {m}의 SCT 행을 하나로 특정 못 함"
        total = _member_fact(parsed, PEO_TOTAL, year, m)
        cap = _member_fact(parsed, PEO_CAP, year, m)
        dups = [f for f in _member_facts(parsed, PEO_TOTAL, year, m) if f.value is not None]
        checks.append(_check_peo(parsed, ex, row, total, cap, latest, m, dups))
    if not checks:
        return [], f"{year} 회계연도 PEO 멤버 사실이 모두 0·nil"
    return checks, None


def _cap_fact(parsed: ParsedDef14A, year: int, member: str | None) -> XbrlFact | None:
    """그해 그 PEO의 ecd:PeoActuallyPaidCompAmt (멤버 없으면 차원 없는 사실, 값이 엇갈리면 None)."""
    if member is not None:
        return _member_fact(parsed, PEO_CAP, year, member)
    picked = [
        f
        for f in parsed.facts
        if f.name == PEO_CAP
        and f.value is not None
        and _ctx_year(parsed, f) == str(year)
        and _no_dims(parsed, f)
    ]
    return picked[0] if picked and len({f.value for f in picked}) == 1 else None


def reconcile_xbrl(parsed: ParsedDef14A, ex: CompExtraction) -> XBRLReconciliation:
    """SCT에서 추출한 PEO Total과 Inline XBRL ecd:PeoTotalCompAmt(같은 연도·같은 PEO)를 대조한다.

    PEO가 여럿인 해(#85)는 PEO마다 대조해 모두 맞을 때만 matched, 한 명이라도 값이 다르면
    mismatch, 그 밖에 한 명이라도 대조할 수 없으면 missing이다. 다음 중 하나면 그 PEO는 missing
    (→ 게이트 1번 검사가 보수 안건을 Tier 1로)이고 이유를 missing_reason에 남긴다:
    SCT·XBRL 값이 없음, 표 추출 신뢰도 low(값이 같아도 표를 믿지 않음), PEO 행 자체의 추출 문제,
    PEO 행 연도가 XBRL의 최근 회계연도가 아님(최근 연도 행이 빠졌을 수 있음).
    """
    checks, reason = _peo_checks(parsed, ex)
    statuses = {c.status for c in checks}
    if reason or not checks:
        status = "missing"
    elif "mismatch" in statuses:
        status = "mismatch"
    elif "missing" in statuses:
        status = "missing"
        many = len(checks) > 1
        reason = "; ".join(
            f"{c.name}: {c.missing_reason}" if many else str(c.missing_reason)
            for c in checks
            if c.status == "missing"
        )
    else:
        status = "matched"
    one = checks[0] if len(checks) == 1 else None  # PEO가 여럿이면 값 하나를 고르지 않는다
    return XBRLReconciliation(
        ceo_total_comp_sct_usd=one.sct_usd if one else None,
        ceo_total_comp_xbrl_usd=one.xbrl_usd if one else None,
        ceo_cap_xbrl_usd=one.cap_xbrl_usd if one else None,
        status=status,
        missing_reason=reason,
        peo_reconciliations=checks,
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
        one = xbrl.peo_reconciliations[0] if len(xbrl.peo_reconciliations) == 1 else None
        if diff > (
            (one.tolerance_usd if one else None) or XBRL_TOLERANCE_USD
        ):  # $1,000 초과 불일치 시 실패
            xbrl_failed = True
    # PEO별 대조(#85): 한 명이라도 matched가 아니거나 값 차이가 허용치를 넘으면 실패
    for p in xbrl.peo_reconciliations:
        if p.status != "matched" or (
            p.sct_usd is not None
            and p.xbrl_usd is not None
            and abs(p.sct_usd - p.xbrl_usd) > (p.tolerance_usd or XBRL_TOLERANCE_USD)
        ):
            xbrl_failed = True

    if xbrl_failed:
        per_peo = "".join(
            f"; {p.name}={p.status}(SCT={p.sct_usd}, XBRL={p.xbrl_usd})"
            for p in xbrl.peo_reconciliations
            if len(xbrl.peo_reconciliations) > 1
        )
        reasons.append(
            f"[GATE-001] XBRL 보수 숫자 대조 실패 (status={xbrl.status}, "
            f"SCT={xbrl.ceo_total_comp_sct_usd}, XBRL={xbrl.ceo_total_comp_xbrl_usd}{per_peo})"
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
        # 표 신뢰도가 low여도 PEO가 모두 XBRL과 맞았다면(= 원인이 다른 행뿐, _check_peo) 막지 않는다
        if sct.get("confidence") != "high" and (xbrl_failed or not xbrl.peo_reconciliations):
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
