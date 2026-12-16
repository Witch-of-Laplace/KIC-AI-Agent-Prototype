"""LLM이 쓴 화면 문장이 한국어인지, 번역이 수치를 지켰는지 보는 결정론 검사 (#264)."""

from __future__ import annotations

import re

from pydantic import BaseModel


class KoreanTexts(BaseModel):
    """한국어로 다시 쓴 문장 (입력과 같은 개수·순서)."""

    texts: list[str]


_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def is_korean(text: str) -> bool:
    """한국어 문장인지. 회사·사람 이름은 영어로 두므로 소문자로 시작하는 영어 낱말만 센다.

    영어 문장이 하나라도 섞여 있으면 False.
    """
    if not re.search(r"[가-힣]", text):
        return False
    for sentence in _SENTENCE_END.split(text):
        english = len(re.findall(r"(?<![A-Za-z.])[a-z]{2,}\b", sentence))
        if english >= 3 and english > len(re.findall(r"[가-힣]+", sentence)):
            return False
    return True


# 규칙·안건 번호(L1-DIR-01, AG-13, L3)는 번역에서 우리말로 풀 수 있어 수치로 보지 않는다
_CODES = re.compile(r"\b(?:L\d-[A-Z]+-\d+(?:/\d+)*|RF-[A-Z]+-\d+|AG-\d+|L[1-3])\b")
_NUMBER = re.compile(
    r"(?P<sign>(?<![\w)])[+-])?\$?(?P<value>\d+(?:[.,]\d+)*)"
    r"(?P<scale>(?:\s*(?:trillion|billion|million)|[TBMK])(?![A-Za-z]))?(?P<pct>\s*(?:%|percent))?",
    re.IGNORECASE,
)
_WORDS = {
    0: "zero no",
    1: "one single sole a an january first",
    2: "two both second february",
    3: "three third march",
    4: "four fourth april",
    5: "five fifth may",
    6: "six sixth june",
    7: "seven seventh july",
    8: "eight eighth august",
    9: "nine ninth september",
    10: "ten tenth decade october",
    11: "eleven november",
    12: "twelve december",
}
_WORD_VALUES = {word: str(value) for value, words in _WORDS.items() for word in words.split()}
_DOWN_KO = re.compile(r"^[^\d.]{0,12}?(?:감소|줄|하락|떨어)")
_DOWN_EN = re.compile(
    r"\b(?:fell|fall|down|declin\w*|decreas\w*|drop\w*|lower\w*)\b", re.IGNORECASE
)


def _numbers(text: str) -> tuple[set[str], set[str]]:
    """(단위까지 붙인 수, 음수로 적힌 비율)."""
    text = _CODES.sub(" ", text)
    values, negative = set(), set()
    for m in _NUMBER.finditer(text):
        value = m["value"]
        scale = (m["scale"] or "").strip()[:1].upper()
        values.add(value + scale)
        if m["pct"] and (m["sign"] == "-" or _DOWN_KO.search(text[m.end() :])):
            negative.add(value)
    return values, negative


def numbers_kept(source: str, translated: str) -> bool:
    """번역이 수치·단위·부호를 그대로 지켰는지 (빠지거나 새로 생기면 False).

    one → 1곳, March → 3월처럼 영어 낱말을 숫자로 적은 것은 맞는 번역이다.
    """
    src, src_negative = _numbers(source)
    ko, ko_negative = _numbers(translated)
    spelled = {_WORD_VALUES[w] for w in re.findall(r"[a-z]+", source.lower()) if w in _WORD_VALUES}
    # attendance_below_75 → 75%처럼 낱말에 붙은 수도 원문에 있는 수다
    if not src <= ko or not ko <= src | spelled | set(re.findall(r"\d+", source)):
        return False
    if not src_negative <= ko_negative:
        return False
    return ko_negative <= src_negative or bool(_DOWN_EN.search(source))
