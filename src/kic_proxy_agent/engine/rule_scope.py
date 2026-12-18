"""안건에 실제로 해당하는 규칙만 고른다 (#35).

규칙집의 L1-GOV-01(시차임기제 폐지)·L1-GOV-02(단순과반)는 주제가 정해진 규칙이라 안건 유형만으로는
붙이지 않는다. 위임장 경쟁 규칙은 위임장 경쟁 주총에서만, 게이트·위험 규칙은 사전 분류에서 걸렸을 때만 맞다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

from kic_proxy_agent.schemas import AgendaItem, AgendaType

_TOPIC = {
    "L1-GOV-01": re.compile(
        r"(de)?classif(y|ied|ication)\s+(of\s+)?(the\s+)?board|classified\s+board|stagger|annual(ly)?\s+elect"
        r"|directors?\s+annually|시차\s*임기",
        re.IGNORECASE,
    ),
    "L1-GOV-02": re.compile(r"majority|과반|초다수", re.IGNORECASE),
}
_CONTEST = {"RISK-001", "L1-CONTEST-01"}
_TRIGGER_ONLY = ("GATE-", "RISK-")
# 주식보상안·CEO 성과보상안은 '기타'로 분류되므로 보수 규칙을 함께 볼 수 있다
_PAY_TITLE = re.compile(
    r"compensat|incentive|equity\s+(incentive|plan)|stock\s+(plan|incentive|option|purchase|award)|award|보수|성과",
    re.IGNORECASE,
)


def _type_fits(rule_type: str, agenda: AgendaItem) -> bool:
    if rule_type == agenda.agenda_type.value:
        return True
    return (
        rule_type == AgendaType.SAY_ON_PAY.value
        and agenda.agenda_type == AgendaType.OTHER
        and bool(_PAY_TITLE.search(agenda.title))
    )


def rule_fits_topic(rule_id: str, title: str) -> bool:
    """주제가 정해진 규칙이면 안건 제목이 그 주제인지, 아니면 True."""
    pattern = _TOPIC.get(rule_id)
    return pattern is None or bool(pattern.search(title))


def applicable_rule_ids(
    rule_ids: Iterable[str],
    *,
    agenda: AgendaItem,
    is_proxy_contest: bool,
    triggered: Iterable[str] = (),
    rule_types: Mapping[str, str] | None = None,
) -> list[str]:
    """rule_ids 가운데 이 안건에 맞는 것만 순서대로 (저장된 예전 결과도 화면에서 걸러진다)."""
    fired = set(triggered)
    types = rule_types or {}
    out = []
    for rid in dict.fromkeys(rule_ids):
        if rid in _CONTEST:
            ok = is_proxy_contest
        elif rid in _TOPIC:
            ok = rule_fits_topic(rid, agenda.title)
        elif rid.startswith(_TRIGGER_ONLY):
            ok = rid in fired
        elif rid.startswith("RF-COMP-"):
            ok = _type_fits(AgendaType.SAY_ON_PAY.value, agenda)
        else:
            ok = rid not in types or _type_fits(types[rid], agenda)
        if ok:
            out.append(rid)
    return out
