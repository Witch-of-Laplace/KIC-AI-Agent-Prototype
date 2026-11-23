"""Block 5 보조 — 보수 레드 플래그 6종 원문 탐지기 (기획서 p.6, 결정론적, LLM·네트워크 없음).

위임장 설명서 섹션 원문(str)에서 문장 단위로 패턴을 찾고, 같은 문장 안에서 매치 앞에
부정 표현(no/not/prohibit/eliminated 등)이 있으면 제외한다. 결과는 원문 위치(문자 오프셋)와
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
_COMP_CONTEXT = r"(?:bonus|incentive|award|payout|vesting|PSU|performance share|compensation)"

# flag_id -> 원문 패턴 (문장 안에서 검색)
FLAG_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    "RF-COMP-01": [
        re.compile(r"\bgolden parachutes?\b", _I),
        re.compile(r"\b(?:modified )?single[- ]trigger\b", _I),
        re.compile(r"\bwalk[- ]away (?:right|provision)s?\b", _I),
    ],
    "RF-COMP-02": [
        re.compile(r"\b(?:excise[- ]tax|280G|4999)\b[^.;]{0,60}?\bgross[- ]?ups?\b", _I),
        re.compile(r"\bgross[- ]?ups?\b[^.;]{0,60}?\b(?:excise[- ]tax|280G|4999)\b", _I),
    ],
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
    "RF-COMP-05": [
        re.compile(r"\b(?:added|removed|replaced|changed|revised)\b[^.;]{0,80}?\bpeer group\b", _I),
        re.compile(r"\bpeer group\b[^.;]{0,80}?\b(?:added|removed|replaced|changed|revised)\b", _I),
        re.compile(r"\b(?:75th|90th) percentile\b[^.;]{0,80}?\bpeer", _I),
        re.compile(r"\bpeer[^.;]{0,80}?\b(?:75th|90th) percentile\b", _I),
    ],
    "RF-COMP-06": [
        re.compile(rf"\bnon[- ]GAAP\b[^.;]{{0,80}}?\b{_COMP_CONTEXT}", _I),
        re.compile(rf"\b{_COMP_CONTEXT}[^.;]{{0,80}}?\bnon[- ]GAAP\b", _I),
        re.compile(
            rf"\badjusted (?:EBITDA|EPS|earnings|operating income|net income)\b"
            rf"[^.;]{{0,80}}?\b{_COMP_CONTEXT}",
            _I,
        ),
        re.compile(
            rf"\b{_COMP_CONTEXT}[^.;]{{0,80}}?"
            rf"\badjusted (?:EBITDA|EPS|earnings|operating income|net income)\b",
            _I,
        ),
    ],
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
# 문장 = 공백·줄끝 앞의 마침표까지 ("2.1 million"·"U.S."의 점은 문장 경계가 아님)
_SENTENCE = re.compile(r"(?:[^.;!?\n]|[.;!?](?=[^\s]))+[.;!?]?")
_SNIPPET_MAX = 200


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
            for pattern in patterns:
                m = pattern.search(sentence)
                if m and not _NEGATION.search(sentence[: m.start()]):
                    snippet = sentence.strip()[:_SNIPPET_MAX]
                    hits.append(
                        _make_hit(
                            rules[flag_id], snippet, sent.start() + m.start(), doc_id, section
                        )
                    )
                    break
    for flag_id, key in FACT_KEYS.items():
        if flag_id in rules and (facts or {}).get(key):
            hits.append(_make_hit(rules[flag_id], f"facts[{key!r}]=True", None, doc_id, section))
    hits.sort(key=lambda h: (h.offset if h.offset is not None else len(text), h.flag_id))
    return hits


def detected_flag_ids(hits: list[RedFlagHit]) -> list[str]:
    """AgendaItem.detected_red_flags에 넣을 중복 없는 flag_id 목록."""
    return sorted({h.flag_id for h in hits})
