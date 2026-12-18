"""안건 초록 (#260): 무엇을 묻는 안건인지 100자 안팎 한국어로. 찬반 의견은 쓰지 않는다.

실제 LLM 초안에 초록이 있으면 그것을, 없으면 안건 제목·유형·추출된 값으로 문장을 만든다.
값이 없는 항목은 문장에서 뺀다 (지어내지 않는다).
"""

from __future__ import annotations

import re

from ui_text import _num, _usd

from kic_proxy_agent.schemas import AgendaAnalysisResult, AgendaItem, AgendaType, VoteChoice

# 주주제안·정관 변경 제목에서 무엇을 요구하는지 (구체적인 것부터). 제목에 있는 뜻만 옮긴다
_TOPICS: tuple[tuple[str, str], ...] = (
    (r"data cent(er|re)s?.*climate", "데이터센터가 기후 목표에 미치는 영향을 추가로 보고할 것"),
    (r"impact of climate commitments?", "기후 관련 약속이 회사에 미치는 영향을 보고할 것"),
    (r"charitable", "기부·자선 협력에 관한 보고서를 낼 것"),
    (r"independent (board )?chair", "이사회 의장을 독립이사로 둘 것"),
    (r"special (shareholder |stockholder )?meeting", "주주의 임시주총 소집 권한을 개선할 것"),
    (r"written consent", "주주가 서면 동의로 의결할 수 있게 할 것"),
    (r"simple majority|supermajority", "의결 정족수 요건을 낮출 것"),
    (r"proxy access", "주주의 이사 후보 추천 권한을 넓힐 것"),
    (r"elect each director annually|declassif", "모든 이사를 매년 선임할 것"),
    (r"political|lobbying", "정치 기부·로비 활동을 공개할 것"),
    (r"human rights", "인권 관련 정책이나 영향을 보고할 것"),
    (r"artificial intelligence|\bAI\b", "인공지능 관련 위험이나 정책을 보고할 것"),
    (r"climate|emission|greenhouse|net.zero", "기후·온실가스 관련 목표나 현황을 보고할 것"),
    (r"diversity|\bDEI\b|pay (gap|equity)", "다양성·임금 형평 관련 현황을 보고할 것"),
    (r"severance|golden parachute", "퇴직 보상에 주주 승인을 받을 것"),
)


# 그만두거나 되돌리라는 제안은 위 문장과 뜻이 반대라 원문 제목만 보여 준다
_REVERSE = re.compile(
    r"\b(ceas|abolish|eliminat|rescind|repeal|discontinu|withdraw|end(ing)?\b|stop|reduc|oppos|"
    r"revers|roll ?back|against|anti|risks? of)",
    re.IGNORECASE,
)
_REPORTS = re.compile(r"\b(report|disclos|publish|transparen)", re.IGNORECASE)


def _ask(title: str) -> str | None:
    """제목에서 요구 내용이 분명할 때만 한국어로 옮긴다."""
    if _REVERSE.search(title):
        return None
    for pattern, ask in _TOPICS:
        if re.search(pattern, title, re.IGNORECASE):
            needs_report = "보고" in ask or "공개할" in ask
            return ask if not needs_report or _REPORTS.search(title) else None
    return None


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_OPINION = re.compile(r"해야 합니다|바람직|타당|우려|적절|L[123]-[A-Z]|SEC-")
MAX_WRITTEN = 220


def _values(text: str) -> list[float]:
    return [float(m.replace(",", "")) for m in _NUM.findall(text)]


def _grounded(text: str, res: AgendaAnalysisResult) -> bool:
    """LLM 초록을 그대로 보여도 되는지: 길이, 의견·내부 코드 없음, 숫자가 모두 안건 데이터에 있음."""
    if len(text) > MAX_WRITTEN or _OPINION.search(text):
        return False
    a = res.agenda
    source = " ".join(
        [a.title, str(a.extracted_facts), str(a.prior_year_support_pct or "")]
        + [e.snippet for e in res.evidences]
    )
    known = _values(source)
    for token in _NUM.findall(text):
        value = float(token.replace(",", ""))
        half = 0.5 * 10 ** -len(token.partition(".")[2]) + 1e-9
        # $25.1M·2,506만·12.0%처럼 단위를 바꿔 쓴 값도 같은 숫자로 본다
        if not any(
            abs(k / unit - value) <= half for k in known for unit in (1, 1e4, 1e6, 1e8, 0.01)
        ):
            return False
    return True


def _board_line(agenda: AgendaItem) -> str:
    rec = {
        VoteChoice.FOR: "찬성을",
        VoteChoice.AGAINST: "반대를",
        VoteChoice.ABSTAIN: "기권을",
    }.get(agenda.management_rec)
    return f"이사회는 {rec} 권고했습니다." if rec else "이사회 권고는 확인되지 않았습니다."


def _clean_title(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip(" —–-")


def _director(agenda: AgendaItem) -> str:
    f = agenda.extracted_facts
    # "Election of Directors"처럼 후보 이름이 없는 제목에서 "s"를 이름으로 읽지 않는다
    titled = re.match(r"^Election of Director\s*:\s*(\S.*)$", agenda.title.strip())
    name = f.get("director_name") or (titled.group(1).strip() if titled else None)
    roles = []
    if f.get("is_active_ceo") is True:
        roles.append("현직 CEO")
    if f.get("is_independent") is True:
        roles.append("독립이사")
    if f.get("is_comp_committee_chair") is True:
        roles.append("보수위원장")
    elif f.get("is_comp_committee_member") is True:
        roles.append("보수위원")
    out = f"이사 후보 {name}의 선임을 묻는 안건입니다." if name else "이사 선임을 묻는 안건입니다."
    boards = _num(f.get("outside_boards"))
    if roles and boards:
        out += f" {'·'.join(roles)}이며 다른 상장사 {boards:g}곳의 이사를 겸직합니다."
    elif roles:
        out += f" 후보는 {'·'.join(roles)}입니다."
    elif boards:
        out += f" 다른 상장사 {boards:g}곳의 이사를 겸직합니다."
    return out


def _say_on_pay(agenda: AgendaItem) -> str:
    f = agenda.extracted_facts
    out = "경영진 보수에 대해 주주 의견을 묻는 권고 투표입니다."
    curr, yoy = _num(f.get("ceo_pay_curr_usd")), _num(f.get("ceo_pay_yoy_pct"))
    if curr is not None and yoy is not None:
        move = "늘었습니다" if yoy > 0 else "줄었습니다" if yoy < 0 else "같습니다"
        size = f"{abs(yoy):.1f}% " if yoy else ""
        out += f" CEO 총보수는 {_usd(curr)}로 전년보다 {size}{move}."
    prior = _num(agenda.prior_year_support_pct)
    if prior is not None:
        out += f" 작년 찬성률은 {prior:.1f}%였습니다."
    return out


def _auditor(agenda: AgendaItem) -> str:
    f = agenda.extracted_facts
    name = f.get("auditor_name")
    out = (
        f"외부감사인 {name}의 선임을 비준하는 안건입니다."
        if name
        else ("외부감사인 선임을 비준하는 안건입니다.")
    )
    ratio = _num(f.get("non_audit_fee_ratio"))
    if ratio is not None:
        out += f" 전체 보수에서 비감사 업무가 차지하는 비율은 {ratio * 100:.1f}%입니다."
    return out


def _by_title(agenda: AgendaItem) -> str:
    title = _clean_title(agenda.title)
    proposal = agenda.agenda_type == AgendaType.SHAREHOLDER_PROPOSAL
    if proposal and (ask := _ask(title)):
        return f"주주가 낸 제안으로, {ask}을 요구합니다."
    kind = (
        "주주가 낸 제안입니다."
        if proposal
        else (
            "회사 정관을 변경하는 안건입니다."
            if agenda.agenda_type == AgendaType.CHARTER_AMENDMENT
            else "회사가 올린 안건입니다."
        )
    )
    short = title if len(title) <= 70 else title[:70].rstrip() + "…"
    return f"{kind} 원문 제목은 “{short}”입니다."


def agenda_abstract(res: AgendaAnalysisResult) -> str:
    """안건 초록. 이사회 권고까지 붙여 100자 안팎."""
    written = (res.selected_draft.abstract_ko or "").strip()
    if written and _grounded(written, res):
        return written
    agenda = res.agenda
    body = {
        AgendaType.DIRECTOR_ELECTION: _director,
        AgendaType.SAY_ON_PAY: _say_on_pay,
        AgendaType.AUDITOR_RATIFICATION: _auditor,
    }.get(agenda.agenda_type, _by_title)(agenda)
    return f"{body} {_board_line(agenda)}"
