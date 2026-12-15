"""승인 화면(블록 12)의 정렬·표시 문구 도우미 (#206). Streamlit 없이 테스트한다.

값은 결과에 있는 것만 옮긴다. 원문·데이터에 없는 숫자나 기준선은 만들지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from kic_proxy_agent.engine.tier_engine import RuleThresholds
from kic_proxy_agent.schemas import AgendaAnalysisResult, AgendaItem, AgendaType

_PN = re.compile(r"^\s*(\d+)\s*([A-Za-z]*)")


def proposal_key(proposal_number: str) -> tuple[int, int, str, str]:
    """안건 번호 정렬 키: 1A → 1B → 2 → … → 9 → 10 (문자열 정렬이면 10이 2 앞에 온다).

    숫자로 시작하지 않는 번호는 숫자 번호 뒤에 원래 글자 순서로 둔다.
    """
    m = _PN.match(str(proposal_number))
    if not m:
        return (1, 0, "", str(proposal_number))
    return (0, int(m.group(1)), m.group(2).upper(), str(proposal_number))


def order_results(results: Iterable[AgendaAnalysisResult]) -> list[AgendaAnalysisResult]:
    """안건 번호 순서. 번호가 같으면 안건 ID 순."""
    return sorted(
        results, key=lambda r: (proposal_key(r.agenda.proposal_number), r.agenda.agenda_id)
    )


def anchor_id(agenda_id: str) -> str:
    """빠른 이동용 HTML id (영문·숫자·하이픈만)."""
    return "agenda-" + re.sub(r"[^a-z0-9-]+", "-", agenda_id.lower()).strip("-")


VIEW_FILTERS = ("all", "1", "2", "3", "unsaved")
VIEW_LABEL = {
    "all": "전체",
    "1": "Tier 1만",
    "2": "Tier 2만",
    "3": "Tier 3만",
    "unsaved": "미저장만",
}


def visible(res: AgendaAnalysisResult, view: str, saved: bool) -> bool:
    """상단 필터: 전체 / Tier n만 / 미저장만."""
    if view == "unsaved":
        return not saved
    if view in ("1", "2", "3"):
        return int(res.final_tier) == int(view)
    return True


def _num(value) -> float | None:
    """숫자 값만 쓴다 (bool·문자열 '45%'는 건너뛴다)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _usd(value: float) -> str:
    return f"${value / 1e6:,.1f}M" if abs(value) >= 1e6 else f"${value:,.0f}"


def key_metrics(agenda: AgendaItem, th: RuleThresholds) -> list[dict]:
    """판단을 가르는 수치와 기준선. 결과에 있는 값만, 기준선은 rules.yaml 임계값에서 가져온다.

    각 항목: label, value, baseline(없으면 ""), outside(기준 밖이면 True, 비교할 수 없으면 None).
    """
    f = agenda.extracted_facts
    out: list[dict] = []

    def add(label: str, value: str, baseline: str = "", outside: bool | None = None) -> None:
        out.append({"label": label, "value": value, "baseline": baseline, "outside": outside})

    kind = agenda.agenda_type
    if kind == AgendaType.DIRECTOR_ELECTION:
        boards = _num(f.get("outside_boards"))
        if boards is not None:
            ceo = f.get("is_active_ceo") is True
            limit = th.max_boards_active_ceo if ceo else th.max_boards_non_ceo
            who = "현직 CEO 기준" if ceo else "기준"
            add("다른 상장사 이사 겸직", f"{boards:g}곳", f"{who} {limit}곳 이하", boards > limit)
        att = _num(f.get("attendance_pct"))
        if att is not None:
            add(
                "이사회 출석률",
                f"{att:g}%",
                f"기준 {th.min_attendance_pct:g}% 이상",
                att < th.min_attendance_pct,
            )
        elif f.get("attendance_below_75") is True:
            add(
                "이사회 출석률",
                "75% 미만 (원문 표현)",
                f"기준 {th.min_attendance_pct:g}% 이상",
                True,
            )
    elif kind == AgendaType.SAY_ON_PAY:
        yoy = _num(f.get("ceo_pay_yoy_pct"))
        prev, curr = _num(f.get("ceo_pay_prev_usd")), _num(f.get("ceo_pay_curr_usd"))
        if yoy is not None:
            span = (
                f" ({_usd(prev)} → {_usd(curr)})" if prev is not None and curr is not None else ""
            )
            add(
                "CEO 총보수 전년 대비",
                f"{yoy:+.1f}%{span}",
                f"{th.ceo_pay_yoy_pct:g}% 이상이면서 TSR이 피어보다 낮으면 조사 신호",
                None,
            )
        tsr, peer = _num(f.get("company_tsr_pct")), _num(f.get("peer_median_tsr_pct"))
        if tsr is not None and peer is not None:
            add(
                "TSR (회사 vs 피어 그룹)",
                f"{tsr:g}% vs {peer:g}%",
                "피어 그룹보다 낮으면 부진",
                tsr < peer,
            )
        sop = _num(agenda.prior_year_support_pct)
        if sop is not None:
            add(
                "전년 Say-on-Pay 찬성률",
                f"{sop:g}%",
                # RISK-002·003 (사전 Tier: 조사 범위를 정한다)
                f"{th.say_on_pay_tier1_below_pct:g}% 미만 사전 Tier 1 · "
                f"{th.say_on_pay_tier2_max_pct:g}% 이하 사전 Tier 2",
                sop <= th.say_on_pay_tier2_max_pct,
            )
    elif kind == AgendaType.AUDITOR_RATIFICATION:
        ratio = _num(f.get("non_audit_fee_ratio"))
        # 보수 금액은 원문 표 단위(천 달러 등)가 회사마다 달라 비율만 보인다
        if ratio is not None:
            add(
                "비감사 보수 비율",
                f"{ratio * 100:.1f}%",
                f"기준 {th.max_non_audit_fee_ratio * 100:g}% 이하",
                ratio > th.max_non_audit_fee_ratio,
            )
    return out
