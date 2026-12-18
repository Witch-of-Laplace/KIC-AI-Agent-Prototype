"""승인 화면(블록 12)의 정렬·표시 문구 도우미 (#206). Streamlit 없이 테스트한다.

값은 결과에 있는 것만 옮긴다. 원문·데이터에 없는 숫자나 기준선은 만들지 않는다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date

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


# 내부 코드 → 담당자 말 (#206). 금융 용어(13F·bps·Say-on-Pay·TSR·FOR/AGAINST)는 그대로 둔다
_INTERNAL = (
    (
        re.compile(r"Block\s*11\s*Synthesis\s*주총 단위 일관성 점검 연동 상향"),
        "주총 전체 일관성 점검(안건 연계)에 따라 상향",
    ),
    (re.compile(r"\brule_conflict\b"), "규칙 충돌"),
    (re.compile(r"\bmissing_evidence\b"), "근거 누락"),
    (re.compile(r"\binvalid_citation\b"), "잘못된 인용"),
    (re.compile(r"\bnumeric_error\b"), "수치 오류"),
    (re.compile(r"\bcontradiction\b"), "모순"),
    (re.compile(r"\blow_confidence\b"), "확신도 낮음"),
    (re.compile(r"Block\s*9\s*재검증"), "근거 재검증"),
    (re.compile(r"Block\s*11\s*Synthesis"), "종합 점검"),
    (re.compile(r"Block\s*6\s*재계획"), "조사 계획 다시 세우기"),
    (re.compile(r"\bSynthesis\b"), "종합 점검"),
    (re.compile(r"\bAuditor\b"), "검증 단계"),
    (re.compile(r"KIC Agent 초안"), "Agent 초안"),
    (re.compile(r"관여\s*플래그\s*=\s*True"), "관여 표시 있음"),
    (re.compile(r"관여\s*플래그\s*=\s*False"), "관여 표시 없음"),
    (re.compile(r"관여\s*플래그"), "관여 표시"),
    (re.compile(r"\s*->\s*"), " → "),
    (re.compile(r"Block\s*\d+\s*"), ""),
)


# rules.yaml의 규칙 이름을 문장에 넣을 수 있게 줄인 말 (화면 표시용)
RULE_WORDS = {
    "GATE-001": "자료 품질 확인 실패",
    "RISK-001": "위임장 경쟁",
    "RISK-002": "전년 보수안 찬성률 70% 미만",
    "RISK-003": "전년 보수안 찬성률 70~80%",
    "RISK-004": "보유 비중 기준",
    "RF-COMP-01": "황금낙하산 위험 신호",
    "RF-COMP-02": "세금 대납 위험 신호",
    "RF-COMP-03": "재량 성과급 위험 신호",
    "RF-COMP-04": "옵션 리프라이싱 위험 신호",
    "RF-COMP-05": "비교군 왜곡 위험 신호",
    "RF-COMP-06": "Non-GAAP 지표 위험 신호",
    "L1-DIR-01": "보수위원 책임 기준",
    "L1-DIR-02": "과도한 겸직 기준",
    "L1-DIR-03": "낮은 참석률 기준",
    "L1-DIR-04": "주주권리 보호 기준",
    "L1-DIR-05": "비효율 자본 배분 기준",
    "L1-GOV-01": "시차임기제 폐지 찬성 기준",
    "L1-GOV-02": "단순과반 찬성 기준",
    "L1-COMP-01": "성과·보수 연계 기준",
    "L1-CONTEST-01": "위임장 경쟁 검토 기준",
    "L2-COMP-01": "보수 급증·TSR 부진 기준",
    "L3-DIR-01": "출석률 기준",
    "L3-DIR-02": "겸직 기준",
    "L3-AUD-01": "감사인 기준",
}
_CODE = rf"(?<![\w-])(?:{'|'.join(RULE_WORDS)})(?![A-Za-z0-9-])"
_RULE_CODES = (
    # 앞말이 이미 그 규칙을 설명하면 '(ID)'를 괄호째 뺀다. 다른 앞말은 뜻이 사라지므로 쉬운 말로 남긴다.
    (
        re.compile(rf"(원칙|제고|책임|겸직 수|보너스|구간)\({_CODE}(?:\s*[·,/]\s*{_CODE})*\)"),
        r"\1",
    ),
    (re.compile(rf"(?<=\(){_CODE}:\s*"), ""),
    (re.compile(rf"(?<=원칙)\s+{_CODE}(?=\()"), ""),
    (re.compile(r"(?<![\w-])L1-GOV-0[12](?=\s?원칙)"), "지배구조"),
    (re.compile(r"(?<![\w-])(L\d-[A-Z]+-\d+)\s기준"), r"\1"),
)


def hide_rule_codes(text: str) -> str:
    """한국어 초안 문장의 규칙 ID(L3-DIR-02)를 쉬운 말로 바꾼다. 저장된 원본과 수치는 그대로다."""
    out = str(text)
    if not re.search("[가-힣]", out):
        return out
    for pattern, repl in _RULE_CODES:
        out = pattern.sub(repl, out)
    return re.sub(_CODE, lambda m: RULE_WORDS[m.group()], out)


def rule_label(rule_id: str, titles: dict[str, str]) -> str:
    """'규칙 이름 (ID)'. rules.yaml에 이름이 없는 ID(GATE-001 등)는 RULE_WORDS의 한국어 이름을 쓴다."""
    name = titles.get(rule_id) or RULE_WORDS.get(rule_id)
    return f"{name} ({rule_id})" if name else rule_id


def short_title(title: str) -> str:
    """끝의 괄호 설명을 뺀 짧은 제목: '임원 보수 승인 (Say-on-Pay)' → '임원 보수 승인'."""
    short = re.sub(r"\s*\([^()]*\)\s*$", "", title).strip()
    return short or title


_KEEP_UPPER = {"LLP", "CEO", "CFO", "ESG", "DEI", "AI", "PLC", "LLC", "SEC", "US", "U.S"}
_KNOWN_CASE = {"Pricewaterhousecoopers": "PricewaterhouseCoopers"}
_SMALL = {"of", "the", "to", "and", "on", "in", "as", "a", "an", "for", "by", "our"}


def display_title(title: str) -> str:
    """화면용 제목: 앞뒤 줄표를 떼고, 전부 대문자인 원문 제목만 읽기 쉽게 바꾼다 (낱말은 그대로)."""
    text = re.sub(r"\s+", " ", title).strip(" —–-")
    if not text.isupper():
        return text
    words = []
    for i, w in enumerate(text.split(" ")):
        if w.strip(".,()“”") in _KEEP_UPPER:
            words.append(w)
        elif i and w.lower() in _SMALL:
            words.append(w.lower())
        else:
            # 'COMPANY’S'는 한 낱말로 보아 'Company’s' (아포스트로피 뒤를 대문자로 두지 않는다)
            word = re.sub(r"[A-Z]+(?:['’][A-Z]+)*", lambda m: m.group().capitalize(), w)
            for wrong, right in _KNOWN_CASE.items():
                word = word.replace(wrong, right)
            words.append(word)
    return " ".join(words)


def agenda_label(agenda: AgendaItem) -> str:
    """'안건 2(임원 보수 승인)'."""
    return f"안건 {agenda.proposal_number}({short_title(display_title(agenda.title))})"


def plain_text(text: str, agendas: dict[str, AgendaItem]) -> str:
    """안건 ID(AG-03)를 '안건 2'로, 블록·에이전트 내부 이름을 담당자 말로 바꾼다. 값은 바꾸지 않는다."""
    out = str(text)
    for aid in sorted(agendas, key=len, reverse=True):
        pattern = rf"(?<![A-Za-z0-9_-]){re.escape(aid)}(?![A-Za-z0-9_-])"  # 한글 조사가 붙어도
        out = re.sub(pattern, f"안건 {agendas[aid].proposal_number}", out)
    for pattern, repl in _INTERNAL:
        out = pattern.sub(repl, out)
    return out


def link_sentence(related_ids: list[str], agendas: dict[str, AgendaItem]) -> str:
    """안건 연계 점검 한 문장: '안건 2(임원 보수 승인)에 연계된 안건 1A(이사 선임 — Jane Doe) 검토 필요'.

    괄호 뒤 와/과는 앞말 읽기(숫자·영문)에 따라 달라 틀리기 쉬워, 받침과 무관한 '에'를 쓴다."""
    items = [agendas[i] for i in related_ids if i in agendas]
    if len(items) == 2:
        first, second = items
        return f"{agenda_label(first)}에 연계된 {agenda_label(second)} 검토 필요"
    if items:
        return ", ".join(agenda_label(a) for a in items) + " 연계 검토 필요"
    return "안건 사이 연계 검토 필요"


_VOTE = {"for": "찬성", "against": "반대", "abstain": "기권"}


def draft_headline(res: AgendaAnalysisResult) -> str:
    """카드 머리의 Agent 초안. 판단을 보류했으면 초안 표를 결론처럼 쓰지 않고 기울기로만 보인다."""
    d = res.selected_draft
    vote = _VOTE.get(getattr(d.recommended_vote, "value", d.recommended_vote), "?")
    if res.judgment_deferred:
        return f"Agent **판단 보류** (기울기: {vote}, 확신도 {d.confidence:.2f})"
    return f"Agent 초안 **{vote}** (확신도 {d.confidence:.2f})"


def badge_html(meeting_date: str | None, today: date) -> str:
    """미열람 목록 주총일 옆 배지: 지난 주총은 회색 '지난 주총', 다가오면 'D-n' (오늘은 D-day)."""
    try:
        day = date.fromisoformat(str(meeting_date))
    except ValueError:
        return ""
    left = (day - today).days
    if left < 0:
        return '<span class="dday past">지난 주총</span>'
    return f'<span class="dday">{"D-day" if left == 0 else f"D-{left}"}</span>'
