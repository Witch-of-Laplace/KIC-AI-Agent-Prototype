"""Block 5 보조 — 보수 레드 플래그 6종 원문 탐지기 (기획서 p.6, 결정론적, LLM·네트워크 없음).

위임장 설명서 섹션 원문(str)에서 문장 단위로 패턴을 찾고, 매치와 같은 절의 앞뒤 40자 안에
부정 표현(no/not/prohibit/eliminated 등)이 있으면 제외한다. 실원문 15건 점검(#11)에 따라 폐지 문맥
("the removal of single trigger"), 재량·일회성 보상의 정책 일반론("we may provide sign-on bonuses"),
비교군 백분위 분포 설명("the 25th, 50th, and 75th percentiles")도 제외한다. 결과는 원문 위치(문자 오프셋)와
규칙집의 source_id를 함께 돌려준다. 구조화된 사실(facts)의 참 값도 탐지로 인정한다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from kic_proxy_agent.engine.tier_engine import DEFAULT_RULES_PATH

_I = re.IGNORECASE
_COMP = r"bonus|incentive|award|payout|vesting|PSU|performance share|compensation"
_ADJ = r"non[- ]GAAP|adjusted (?:EBITDA|EPS|earnings|operating income|net income)"
_PEER_CHG = r"added|removed|replaced|changed|revised|75th percentile|90th percentile"


def _near(a: str, b: str, gap: int = 80) -> re.Pattern[str]:
    """a와 b가 같은 문장 안에서 gap자 이내로 (순서 무관) 함께 나오는 패턴."""
    w = rf"[^.;]{{0,{gap}}}?"
    return re.compile(rf"\b(?:{a})\w*{w}\b(?:{b})\w*|\b(?:{b})\w*{w}\b(?:{a})\w*", _I)


# flag_id -> 원문 패턴 (문장 안에서 검색)
FLAG_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "RF-COMP-01": [
        re.compile(r"\bgolden parachutes?\b", _I),
        re.compile(r"\b(?:modified )?single[- ]trigger\b", _I),
        re.compile(r"\bwalk[- ]away (?:right|provision)s?\b", _I),
    ],
    "RF-COMP-02": [_near(r"excise[- ]tax|280G|4999", r"gross[- ]?ups?", gap=60)],
    "RF-COMP-03": [
        re.compile(r"\bdiscretionary (?:cash )?(?:bonus|award|payment)(?:es|s)?\b", _I),
        re.compile(
            r"\b(?:special|one[- ]time|one[- ]off|retention|sign[- ]on)"
            r" (?:cash |equity |retention )?(?:bonus|award|grant)(?:es|s)?\b",
            _I,
        ),
        re.compile(r"\b(?:upward|positive) (?:discretion|adjustment)\b", _I),
    ],
    "RF-COMP-04": [
        re.compile(r"\brepric(?:e|ed|es|ing)\b", _I),
        re.compile(r"\b(?:option|underwater option)s? exchange (?:program|offer)\b", _I),
        re.compile(r"\bexchange of underwater (?:stock )?options\b", _I),
    ],
    "RF-COMP-05": [_near(_PEER_CHG, r"peer")],
    "RF-COMP-06": [_near(_ADJ, _COMP)],
}

# flag_id -> 구조화 사실 키 (값이 참이면 탐지)
FACT_KEYS: dict[str, str] = {
    "RF-COMP-01": "single_trigger_cic",
    "RF-COMP-02": "excise_tax_gross_up",
    "RF-COMP-03": "discretionary_bonus",
    "RF-COMP-04": "option_repricing",
    "RF-COMP-05": "peer_group_changed",
    "RF-COMP-06": "non_gaap_incentive_metric",
}

_NEGATION = re.compile(
    r"\b(?:no|not|never|none|neither|nor|prohibit\w*|eliminat\w*|"
    r"does not|do not|did not|will not|may not)\b",
    _I,
)
# 폐지 문맥(#11 실원문 점검): 매치 앞의 "removal of"·"discontinued" 또는 뒤의 "was removed" 류.
# 비교군 변경(RF-COMP-05)은 'removed'가 곧 탐지 대상이라 적용하지 않는다.
_ABOLISH_BEFORE = re.compile(
    r"\b(?:remov(?:al|ed|ing|e)|discontinu\w*|abolish\w*|phas\w* out)\b", _I
)
_ABOLISH_AFTER = re.compile(
    r"^\W*(?:[\w-]+\W+){0,4}?(?:was|were|has been|have been|is|are|been) "
    r"(?:removed|discontinued|abolished|eliminated|phased out)\b",
    _I,
)
# 재량·일회성 보상(RF-COMP-03)의 정책 일반론: 실제 지급이 아니라 "may provide"·"should be"·
# "are reserved for"·원칙 목록·가정("are likely to")을 말하는 문장. 실제 지급 문장은 이 표현이 없다.
_POLICY = re.compile(
    r"\b(?:may(?!\s+\d)|might|could|should|must|typically|likely|principles?|reserved for|"
    r"(?:very )?limited circumstances|an effective means|limit(?:s|ing)? (?:the )?(?:grant|use))\b"
    r"|^\W*(?:special|one[- ]time|retention|sign[- ]on|discretionary) (?:\w+ ){0,2}"
    r"(?:awards|bonuses|grants) (?:are|is) only\b",
    _I,
)
# 실제 지급 표지(금액·연도·과거형 지급 동사)가 있으면 정책 표현이 섞여도 일반론으로 보지 않는다
# (보수적: "must remain employed ... granted in 2025" 같은 실제 지급 문장을 놓치지 않기 위해).
_PAID = re.compile(
    r"\$\s?\d|\b(?:19|20)\d\d\b"
    r"|(?<!\bbe )(?<!\bbeen )\b(?:granted|received|paid|approved|awarded|earned)\b",
    _I,
)
# 백분위 매치(RF-COMP-05)가 25th까지 함께 나열하면 분포를 설명할 뿐 상위 백분위 목표가 아니다.
_PERCENTILE = re.compile(r"\b(?:75|90)th percentile", _I)
_DISTRIBUTION = re.compile(r"\b25th\b", _I)
# 문장 경계 = 뒤에 공백·줄끝이 오는 . ; ! ? 와 줄바꿈. "2.1"처럼 점 바로 뒤에 글자가 오면 경계가
# 아니다. 경칭(Mr./Ms./Mrs./Dr./Messrs.) 뒤에서는 끊지 않는다 — 실원문에서 "Retention bonus for Mr."
# 같은 조각이 근거로 인용되던 문제(#11). 그 밖의 약어("U.S. "·"Inc. ")에서는 여전히 끊긴다.
_SENTENCE = re.compile(r"(?:\b(?:Mr|Mrs|Ms|Dr|Messrs)\.[^\S\n]+|[^.;!?\n]|[.;!?](?=[^\s]))+[.;!?]?")
# 부정 검사 범위 = 매치 앞뒤 40자, 단 쉼표·콜론·but/however 등 절 경계를 넘지 않는다.
_CLAUSE_BREAK = re.compile(
    r"[,:]|\b(?:but|however|although|though|whereas|while|except|because)\b", _I
)
_WINDOW = 40
_SNIPPET_MAX = 200
# 리프라이싱 금지 규정의 폐지(RF-COMP-04, #94): "removal of the repricing prohibition",
# "eliminated the prohibition on repricing", "the ban on repricing was repealed".
_LIFT = r"remov\w*|eliminat\w*|repeal\w*|rescind\w*|rescission|lift\w*|delet\w*|abolish\w*"
_BAN = r"prohibit\w*|bans?|restrict\w*"
_LIFT_BAN = re.compile(rf"\b(?:{_LIFT})\W+(?:[\w-]+\W+){{0,5}}?(?:{_BAN})\b", _I)
_BAN_LIFTED = re.compile(
    rf"\b(?:{_BAN})\b.{{0,60}}?\b(?:was|were|has been|have been|had been|is|are|been) (?:{_LIFT})",
    _I,
)
_LIFT_GUARD = re.compile(
    r"\b(?:not|no|never|cannot|would|could|may|might|must|require\w*|subject to|if|unless)\b", _I
)
_LIFT_WINDOW = 60


@dataclass(frozen=True)
class RedFlagHit:
    """레드 플래그 탐지 1건. offset·evidence는 facts로 탐지되면 None/키 설명이다."""

    flag_id: str
    name: str
    evidence: str
    offset: int | None
    source_id: str
    ref_source_ids: tuple[str, ...] = ()
    doc_id: str | None = None
    section: str | None = None


@lru_cache(maxsize=4)
def load_flag_rules(rules_path: Path = DEFAULT_RULES_PATH) -> dict[str, dict[str, Any]]:
    """rules.yaml의 compensation_red_flags를 flag_id 기준 dict로 읽는다."""
    with rules_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    return {rf["flag_id"]: rf for rf in config.get("compensation_red_flags", [])}


def _make_hit(
    rule: dict[str, Any], evidence: str, offset: int | None, doc_id: str | None, section: str | None
) -> RedFlagHit:
    return RedFlagHit(
        flag_id=rule["flag_id"],
        name=rule.get("name", ""),
        evidence=evidence,
        offset=offset,
        source_id=rule.get("source_id", ""),
        ref_source_ids=tuple(rule.get("ref_source_ids", [])),
        doc_id=doc_id,
        section=section,
    )


def _clause(sentence: str, start: int, end: int, window: int = _WINDOW) -> str:
    """매치 [start, end) 주변 앞뒤 window자, 단 같은 절(_CLAUSE_BREAK) 안쪽만."""
    lo, hi = max(0, start - window), min(len(sentence), end + window)
    for b in _CLAUSE_BREAK.finditer(sentence):
        if b.end() <= start:
            lo = max(lo, b.end())
        elif b.start() >= end:
            hi = min(hi, b.start())
            break
    return sentence[lo:hi]


def _negated(sentence: str, start: int, end: int) -> bool:
    """매치 [start, end) 주변 같은 절 안(앞뒤 _WINDOW자)에 부정 표현이 있는지."""
    return _NEGATION.search(_clause(sentence, start, end)) is not None


def _ban_lifted(sentence: str, start: int, end: int) -> bool:
    """리프라이싱 매치의 같은 절이 금지 규정 자체를 없앴다고 말하는지 (#94).

    "removal of the repricing prohibition"처럼 'prohibit'·'removal'이 부정·폐지 문맥으로 걸러지지만
    사라진 것은 보호 장치이므로 위험이다. 가정·조건("would require", "may not") 표현이 문장 어디에든
    있으면 제외한다 — 실원문 계획 개정 조항은 "subject to stockholder approval if it would (a) …,
    (b) delete … the repricing prohibition"처럼 조건이 쉼표 너머 앞 절에 있다.
    """
    clause = _clause(sentence, start, end, _LIFT_WINDOW)
    return bool(
        (_LIFT_BAN.search(clause) or _BAN_LIFTED.search(clause))
        and not _LIFT_GUARD.search(sentence)
    )


def _abolished(sentence: str, start: int, end: int) -> bool:
    """매치가 같은 절 안에서 폐지·제거 대상으로 서술되는지 ("the removal of single trigger ...")."""
    lo = max(0, start - _WINDOW)
    for b in _CLAUSE_BREAK.finditer(sentence, lo, start):
        lo = max(lo, b.end())
    after = _CLAUSE_BREAK.split(sentence[end : end + _WINDOW], maxsplit=1)[0]
    return bool(_ABOLISH_BEFORE.search(sentence[lo:start]) or _ABOLISH_AFTER.search(after))


def _excluded(flag_id: str, sentence: str, m: re.Match[str]) -> bool:
    """매치가 부정·폐지 문맥이거나, 실제 관행이 아닌 정책 일반론·분포 설명이면 True."""
    if flag_id == "RF-COMP-04" and _ban_lifted(sentence, m.start(), m.end()):
        return False
    if _negated(sentence, m.start(), m.end()):
        return True
    if flag_id == "RF-COMP-05":
        return bool(_PERCENTILE.search(m.group(0)) and _DISTRIBUTION.search(sentence))
    if _abolished(sentence, m.start(), m.end()):
        return True
    return (
        flag_id == "RF-COMP-03"
        and _POLICY.search(sentence) is not None
        and _PAID.search(sentence) is None
    )


def detect_red_flags(
    text: str,
    facts: dict[str, Any] | None = None,
    *,
    doc_id: str | None = None,
    section: str | None = None,
    rules_path: Path = DEFAULT_RULES_PATH,
) -> list[RedFlagHit]:
    """원문 텍스트(+선택 facts)에서 보수 레드 플래그 6종을 탐지한다.

    플래그마다 같은 문장에서는 1건만 기록하고, 결과는 (offset, flag_id) 순으로 정렬한다.
    """
    rules = load_flag_rules(rules_path)
    hits: list[RedFlagHit] = []
    for sent in _SENTENCE.finditer(text):
        sentence = sent.group(0)
        for flag_id, patterns in FLAG_PATTERNS.items():
            if flag_id not in rules:
                continue
            m = next(
                (
                    m
                    for p in patterns
                    for m in p.finditer(sentence)
                    if not _excluded(flag_id, sentence, m)
                ),
                None,
            )
            if m:
                snippet = sentence.strip()[:_SNIPPET_MAX]
                offset = sent.start() + m.start()
                hits.append(_make_hit(rules[flag_id], snippet, offset, doc_id, section))
    for flag_id, key in FACT_KEYS.items():
        if flag_id in rules and (facts or {}).get(key):
            hits.append(_make_hit(rules[flag_id], f"facts[{key!r}]=True", None, doc_id, section))
    hits.sort(key=lambda h: (h.offset if h.offset is not None else len(text), h.flag_id))
    return hits


def detected_flag_ids(hits: list[RedFlagHit]) -> list[str]:
    """AgendaItem.detected_red_flags에 넣을 중복 없는 flag_id 목록."""
    return sorted({h.flag_id for h in hits})
