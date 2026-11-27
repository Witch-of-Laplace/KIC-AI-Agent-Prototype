"""8-K Item 5.07 주총 결과 → MeetingVoteResult (전년 Say-on-Pay 지지율 · 이슈 #6).

Item 5.07 구역(다음 Item 9.01·서명 전까지)을 문단·표 행의 줄 목록으로 펴서 차례로 읽는다.
읽는 형식: 머리행(For·Against·Abstain·Broker Non-Votes 변형) 아래 숫자 행, 'For | 123' 세로 행,
'123 votes for' / 'For: 123' 문단. 안건 종류는 숫자 바로 앞 설명(직전 결과 뒤의 글)으로 판단하고,
설명이 서로 다른 안건을 가리키거나 숫자를 확신할 수 없으면 결과를 만들지 않고 skipped에 사유를 남긴다.
첫 칸이 이름인 행(이사 후보별 등)과 빈도 투표(1 Year…)는 건너뛴다.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

from kic_proxy_agent.ingest.edgar_client import EdgarClient
from kic_proxy_agent.ingest.edgar_filings import (
    SUBMISSIONS_BASE,
    SUBMISSIONS_URL,
    download_filing,
    parse_submissions,
)
from kic_proxy_agent.schemas import AgendaType, FormType, MeetingVoteResult, normalize_cik

# 정규화한 머리말(_label) → 필드
_LABELS = {
    "for": "votes_for",
    "affirmative": "votes_for",
    "against": "votes_against",
    "negative": "votes_against",
    "withheld": "votes_against",
    "withhold": "votes_against",
    "abstain": "abstentions",
    "abstained": "abstentions",
    "abstentions": "abstentions",
    "abstaining": "abstentions",
    "withholding": "votes_against",
    "abstention": "abstentions",
    "broker non": "broker_non_votes",  # 끝의 votes는 _label이 뗀다
    "non": "broker_non_votes",
    "bnv": "broker_non_votes",
    "total": "_total",  # 합계 열: 결과로 남기지 않고 검산에만 쓴다
}
_ZERO = {"-", "—", "–", "0"}  # 원문 표의 대시 = 0표
_NONE = {"n/a", "na", "none", "not applicable"}  # 브로커 미투표에만 0으로 인정
_DATE = re.compile(
    r"(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+\d{1,2},\s+\d{4}"
)
_SOP = re.compile(
    r"executive compensation(?! plan)|executive officers?['’]?s?\s+compensation"
    r"|compensation\s+(?:\S+\s+){0,8}?named\s+executive"
    r"|named\s+executive\s+officers?['’]?\s+compensation|say[- ]on[- ]pay"
    r"|compensation\s+of\s+(?:\S+\s+){0,3}?NEOs?\b",
    re.IGNORECASE,
)
_ADVISORY = re.compile(r"advisory|non-binding|say[- ]on[- ]pay", re.IGNORECASE)
_SHP = re.compile(
    r"(share|stock)holder proposal|proposal (submitted|presented) by (a )?(share|stock)holder",
    re.IGNORECASE,
)
# 빈도·주주제안은 설명 어디에 있든 먼저 본다 (보수 관련이어도 say-on-pay가 아님)
_WHOLE: list[tuple[re.Pattern[str], AgendaType | None]] = [
    (re.compile(r"frequency", re.IGNORECASE), None),
    (_SHP, AgendaType.SHAREHOLDER_PROPOSAL),
]
# 나머지는 설명의 첫 문장(안건 제목)만 위에서부터 본다. 보상 계획 승인은 say-on-pay가 아니다
_HEAD: list[tuple[re.Pattern[str], AgendaType | None]] = [
    (
        re.compile(r"(incentive|stock|equity|award|purchase|compensation) plan", re.IGNORECASE),
        AgendaType.OTHER,
    ),
    (_SOP, AgendaType.SAY_ON_PAY),
    (
        re.compile(
            r"ratif\w*.*(auditor|accounting firm|accountants)|(auditor|accounting firm|accountants).*ratified"
            r"|appoint\w*.*auditors?\b",
            re.IGNORECASE,
        ),
        AgendaType.AUDITOR_RATIFICATION,
    ),
    (
        re.compile(
            r"election of directors|\belect\w*\s+(?:\S+\s+){0,3}?(directors?|nominees?)\b",
            re.IGNORECASE,
        ),
        AgendaType.DIRECTOR_ELECTION,
    ),
]
# 문장 끝: 소문자·괄호 뒤 마침표/콜론 + 대문자 ('Proposal 3.'처럼 숫자 뒤 마침표는 끝이 아님)
_SENTENCE = re.compile(r"(?<=[a-z)][.:])\s+(?=[A-Z“\"])")
_PCT = re.compile(r"\d{1,3}\.\d+")  # 표 안 비율 칸 (99.37)
# 값 행 첫 칸의 결과 표시 ('Approved'): 이름이 아니므로 설명은 앞 글에서 찾는다
_STATUS = re.compile(r"(not\s+)?(approved|passed|carried|adopted|ratified|failed)", re.IGNORECASE)
_BLOCK_TAGS = {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "h5", "h6"}
_END = re.compile(r"^\s*(item\s*9\.01|signatures?\b)", re.IGNORECASE)
# 문단 서술형: '123 votes for' / 'For: 123'
_NUM = r"(\d{1,3}(?:,\d{3})+|\d+)"
_WORD = (
    r"(votes?\s+(?:cast\s+)?(?:for|against|withheld)|affirmative\s+votes?|negative\s+votes?"
    r"|shares\s*(?:\([^)]*\)\s*)?(?:were\s+)?(?:counted\s+as\s+)?(?:voted|cast)\s+(?:for|against)"
    r"|shares\s+(?:for|against)\s+the\s+proposal|shares\s+abstaining"
    r"|(?:votes?|shares)\s+in\s+favor|shares\s+against"  # '123 shares in favor, 45 shares against'
    r"|abstentions?|broker\s+non-votes?|(?:for|against)(?=\s*[;,]|\s+and\b))"  # '123 for; 45 against'
)
_NUM_WORD = re.compile(rf"{_NUM}\s+{_WORD}\b", re.IGNORECASE)
_WORD_NUM = re.compile(
    r"\b(for(?:\s+approval)?|against|withheld|abstain(?:ed|s)?|abstentions?|broker non-votes?)"
    r"\s*[:\-–—]\s*" + _NUM + r"(?![\d,.%])",
    re.IGNORECASE,
)
_COVER_DATE = re.compile(r'name="dei:DocumentPeriodEndDate"[^>]*>(.*?)</ix:nonNumeric>', re.DOTALL)
_NO_BROKER = re.compile(r"(no|were not any|there were no)\s+broker non-votes?", re.IGNORECASE)


class _Blocks(HTMLParser):
    """본문을 순서대로 ('text', 문단) / ('table', [[셀]]) 블록으로 나눈다 (중첩 표는 바깥 표에 편다)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, object]] = []
        self._text: list[str] = []
        self._rows: list[list[str]] | None = None
        self._depth = 0

    def handle_starttag(self, tag: str, attrs: object) -> None:
        if tag == "table":
            if self._depth == 0:
                self._flush()
                self._rows = []
            self._depth += 1
        elif tag == "tr" and self._rows is not None:
            self._rows.append([])
        elif tag in ("td", "th") and self._rows:
            self._rows[-1].append("")
        elif tag in _BLOCK_TAGS and self._rows is None:
            self._flush()
        elif tag in _BLOCK_TAGS and self._rows and self._rows[-1]:
            self._rows[-1][-1] += " "

    def handle_endtag(self, tag: str) -> None:
        if tag == "table" and self._depth:
            self._depth -= 1
            if self._depth == 0 and self._rows is not None:
                self.blocks.append(("table", self._rows))
                self._rows = None
        elif tag in _BLOCK_TAGS and self._rows is None:
            self._flush()

    def handle_data(self, data: str) -> None:
        if self._rows and self._rows[-1]:
            self._rows[-1][-1] += data
        elif self._rows is None:
            self._text.append(data)

    def _flush(self) -> None:
        text = " ".join("".join(self._text).split())
        if text:
            self.blocks.append(("text", text))
        self._text = []

    def close(self) -> None:
        super().close()
        self._flush()


def _cells(row: list[str]) -> list[str]:
    """빈 칸과 '%'·')'·'$' 같은 장식 칸을 뺀 셀."""
    cells = (" ".join(x.replace("\N{ZERO WIDTH SPACE}", " ").split()) for x in row)
    return [c for c in cells if c and not re.fullmatch(r"[%$)(*†‡]+", c)]


def _label(cell: str) -> str | None:
    """머리말 셀 → 필드 이름 (모르면 None). 'Votes For'·'Broker Non- Votes'·'FOR' 등 변형 흡수."""
    t = re.sub(r"[-–—]", " ", cell.lower()).replace("nonvote", "non vote")
    t = re.sub(r"\(\d+\)|[^a-z ]", " ", t)
    t = " ".join(t.split())
    t = re.sub(r"^(number of |total )?(votes? |shares )?(to |cast |voted )?", "", t)
    t = re.sub(r"\s+(votes?|cast|approval)$", "", t).replace("brokernon", "broker non")
    return None if "%" in cell or "percent" in t else _LABELS.get(t)


def _number(cell: str, fld: str | None = None) -> int | None:
    """표 숫자 셀 → 정수. 콤마·각주 표시((1)·*)는 지우고, 그 밖의 글이 섞이면 None."""
    t = re.sub(r"\(\d\)|[*†‡]|\s", "", cell.replace("$", "")).replace(",", "")
    if t in _ZERO:
        return 0
    if fld == "broker_non_votes" and cell.strip().lower() in _NONE:
        return 0
    return int(t) if t.isdigit() else None


_AMBIGUOUS = "ambiguous"


def _kind(text: str) -> AgendaType | str | None:
    """설명 → 안건 종류 (None = 빈도 투표, _AMBIGUOUS = 제목 한 문장에 여러 안건).

    say-on-pay는 제목에 자문 투표 표시까지 있어야 한다.
    """
    for pattern, kind in _WHOLE:
        if pattern.search(text):
            return kind
    head = _SENTENCE.split(text, maxsplit=1)[0]
    found = [kind for pattern, kind in _HEAD if pattern.search(head)]
    if not found or found[0] is AgendaType.OTHER:
        return AgendaType.OTHER  # 보상 계획 승인 등
    if len(found) > 1:
        return _AMBIGUOUS  # '(1) elected directors, (2) approved compensation…' 같은 요약 문장
    if found[0] is AgendaType.SAY_ON_PAY and not _ADVISORY.search(head):
        return AgendaType.OTHER  # 자문 투표 표시 없는 보수 문구는 확신 못 함
    return found[0]


@dataclass
class VoteResults:
    results: list[MeetingVoteResult] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)  # "accession 위치: 사유"


@dataclass
class _Row:
    cells: list[str]
    loc: str  # "Item 5.07 table[n]" 또는 "Item 5.07 text[n]"
    idx: int  # 표 안 행 번호 (문단은 0)
    is_text: bool


def _section(blocks: list[tuple[str, object]]) -> list[_Row]:
    """Item 5.07부터 Item 9.01·서명 전까지(여러 번이면 모두)를 줄 목록으로 (표 번호는 문서 전체 기준)."""
    rows: list[_Row] = []
    started = False
    table_no = text_no = 0
    for kind, block in blocks:
        if kind == "text":
            lines = [_Row([str(block)], f"Item 5.07 text[{text_no}]", 0, True)]
            text_no += 1
        else:
            loc = f"Item 5.07 table[{table_no}]"
            table_no += 1
            cells = [c for r in block if (c := _cells(r))]  # type: ignore[union-attr]
            lines = [_Row(c, loc, i, False) for i, c in enumerate(cells)]
        for line in lines:
            joined = " ".join(line.cells)
            if not started:
                started = "5.07" in joined
            elif _END.match(joined):
                started = False  # 목차의 'Item 5.07 … Item 9.01'일 수 있어 뒤의 5.07을 다시 찾는다
            if started:
                rows.append(line)
    return rows


def _word_field(word: str) -> str:
    w = word.lower()
    if "broker" in w:
        return "broker_non_votes"
    if "abstain" in w or "abstention" in w:
        return "abstentions"
    if "against" in w or "withheld" in w or "negative" in w:
        return "votes_against"
    return "votes_for"


def _text_counts(text: str) -> tuple[dict[str, int], int]:
    """문단 서술형 결과('123 votes for', 'For: 123')와 첫 숫자 위치. 같은 항목이 두 번이면 비운다."""
    found = [(_word_field(m.group(2)), m.group(1), m.start()) for m in _NUM_WORD.finditer(text)]
    found += [(_word_field(m.group(1)), m.group(2), m.start()) for m in _WORD_NUM.finditer(text)]
    counts = {f: int(n.replace(",", "")) for f, n, _ in found}
    if len(counts) != len(found):
        return {}, 0
    if "broker_non_votes" not in counts and _NO_BROKER.search(text) and (found or len(text) < 120):
        counts["broker_non_votes"] = 0
    return counts, min((i for _, _, i in found), default=0)


def _is_freq(cells: list[str]) -> bool:
    years = re.compile(r"(every\s+)?(1|2|3|one|two|three)\s+years?", re.IGNORECASE)
    return sum(bool(years.fullmatch(c)) for c in cells) >= 2


_NUMERAL = r"(?:\d{1,2}[a-z]?|[ivx]{1,4}|one|two|three|four|five|six|seven|eight|nine|ten)"
# 안건 제목 표시: 줄 머리의 'Proposal 2'·'Item 3'·'2.'·'(b)'·'IV.', 줄 중간의 'Proposal 4:'
_TITLE = re.compile(
    rf"^\W{{0,3}}(?:(?:agenda\s+)?(?:proposal|item|resolution)\s*(?:no\.?\s*)?#?\s*{_NUMERAL}\b"
    r"|\(?(?:\d{1,2}[a-z]?|[a-h]|[ivx]{1,4})[.)]\s)",
    re.IGNORECASE,
)
_MID_TITLE = re.compile(rf"\bProposal\s+(?:No\.\s*)?#?{_NUMERAL}\s*[:.–—-]", re.IGNORECASE)


def _from_title(desc: list[str]) -> tuple[list[str], bool]:
    """설명 줄에서 마지막 안건 제목부터만 남긴다. 앞 안건의 맺음말('Based on the votes…')을 떼어 낸다.

    두 번째 값은 제목을 찾았는지.
    """
    for i in range(len(desc) - 1, -1, -1):
        if _TITLE.match(desc[i]):
            return desc[i:], True
        if mid := list(_MID_TITLE.finditer(desc[i])):
            return [desc[i][mid[-1].start() :], *desc[i + 1 :]], True
    return desc, False


class _Reader:
    """줄을 차례로 읽으며 설명(ctx)·머리행·세로 항목을 모아 결과를 만든다."""

    def __init__(self, cik: str, acc: str, date: str, skipped: list[str]) -> None:
        self.cik, self.acc, self.date, self.skipped = cik, acc, date, skipped
        self.results: list[MeetingVoteResult] = []
        self.ctx: list[str] = []  # 직전 결과 뒤의 설명 줄
        self.header: list[str] | None = None  # 현재 표의 머리행 필드 (["freq"] = 빈도 표)
        self.table = ""
        self.last_header: list[str] | None = None  # 문서에서 마지막으로 본 머리행
        self.named = 0  # 현재 표의 이름 행 수 (이사 후보 등)
        self.labeled: list[tuple[dict[str, int], str, list[str]]] = []  # 첫 칸이 안건 아닌 값 행
        self.vertical: dict[str, int] = {}
        self.vertical_loc = ""
        self.title_kinds: set[AgendaType | str | None] = set()  # 마지막 안건 제목의 종류

    def skip(self, loc: str, reason: str) -> None:
        entry = f"{self.acc} {loc}: {reason}"
        if entry not in self.skipped:
            self.skipped.append(entry)

    def emit(self, counts: dict[str, int], loc: str, desc: list[str] | None = None) -> None:
        desc, titled = _from_title(self.ctx if desc is None else desc)
        text = " ".join(desc)
        kinds = {_kind(t) for t in desc}
        kinds.discard(AgendaType.OTHER)
        self.ctx = []
        if titled:
            self.title_kinds = kinds
        elif self.title_kinds == {AgendaType.DIRECTOR_ELECTION}:
            kinds = {AgendaType.DIRECTOR_ELECTION}  # 'Name / FOR: n' 문단: 다음 제목까지 이사 선임
        if kinds == {AgendaType.DIRECTOR_ELECTION}:
            # 후보별 결과는 표의 이름 행처럼 만들지 않는다 (say-on-pay 지지율에 필요 없음)
            self.skip(loc, f"이사 후보별 결과 (설명: {text[:60]})")
        elif len(kinds) > 1 or _AMBIGUOUS in kinds:
            self.skip(loc, f"안건 분류 애매 (설명: {text[:80]})")
        elif None in kinds:
            self.skip(loc, "빈도 투표 표")
        elif "votes_for" not in counts or "votes_against" not in counts:
            self.skip(loc, f"For/Against 없음 {sorted(counts)}")
        elif (total := counts.pop("_total", None)) is not None and total not in (
            sum(counts.values()),
            sum(counts.values()) - counts.get("broker_non_votes", 0),
        ):
            self.skip(loc, f"합계 열 {total}과 항목 합이 다름")
        else:
            self.results.append(
                MeetingVoteResult(
                    cik=self.cik,
                    meeting_date=self.date,
                    agenda_type=kinds.pop() if kinds else AgendaType.OTHER,  # type: ignore[arg-type]
                    proposal_desc=text[:300],
                    source_accession_number=self.acc,
                    source_section=loc,
                    **counts,
                )
            )

    def flush_vertical(self) -> None:
        if self.vertical:
            counts, self.vertical = self.vertical, {}
            self.emit(counts, self.vertical_loc)

    def add_vertical(self, counts: dict[str, int], loc: str) -> None:
        if set(counts) & set(self.vertical):
            self.flush_vertical()
        if not self.vertical:
            self.vertical_loc = loc
        self.vertical.update(counts)

    def end_table(self) -> None:
        if not self.table:
            return
        kinds = {_kind(t) for t in self.labeled[0][2]} if len(self.labeled) == 1 else set()
        if not self.named and kinds - {AgendaType.OTHER, AgendaType.DIRECTOR_ELECTION}:
            self.emit(
                *self.labeled[0]
            )  # 값 행 하나뿐인 표: 첫 칸('2024 Executive Compensation')+앞 글
        elif self.labeled or self.named:
            n = len(self.labeled) + self.named
            self.skip(self.table, f"이름 행 {n}개 (이사 후보별 등)")
        self.header, self.named, self.table, self.labeled = None, 0, "", []

    def row(self, line: _Row) -> None:
        if line.is_text:
            self.end_table()
            self.text(line.cells[0], line.loc)
            return
        if self.table != line.loc:
            self.end_table()
            self.table = line.loc
        cells = line.cells
        if _is_freq(cells):
            self.flush_vertical()
            self.header, self.ctx = ["freq"], []
            self.skip(line.loc, "빈도 투표 표")
            return
        fields = [_label(c) for c in cells if "%" not in c and "percent" not in c.lower()]
        lead = next((i for i, f in enumerate(fields) if f), len(fields))
        if len(fields) - lead >= 2 and lead <= 2 and None not in fields[lead:]:
            self.flush_vertical()  # 머리행: 앞 칸은 'Nominee'·'Term' 같은 열 이름일 수 있다
            self.header = [f for f in fields if f]  # type: ignore[misc]
            if len(set(self.header)) < len(self.header):
                # 'Against'와 'Withheld'가 함께 있으면 어느 쪽이 반대인지 확신 못 한다
                self.skip(line.loc, f"머리행 항목 중복 {cells}")
                self.header, self.ctx = ["dup"], []
            else:
                self.last_header = self.header
            return
        pairs = [c for c in cells if "%" not in c]
        keys = [_label(c) for c in pairs[::2]]
        nums = [_number(c, f) for c, f in zip(pairs[1::2], keys, strict=False)]
        if (
            pairs
            and len(pairs) % 2 == 0
            and None not in keys + nums
            and len(set(keys)) == len(keys)
        ):
            # 세로 표: 'For | 123 | 95%' 또는 'For: | 1 | Against: | 2'
            self.add_vertical(dict(zip(keys, nums, strict=True)), line.loc)  # type: ignore[arg-type]
            return
        if not self.header and _text_counts(" ".join(cells))[0]:
            self.text(" ".join(cells), line.loc)  # '• | 123 votes for' 같은 서술형 행은 문단처럼
            return
        self.flush_vertical()
        if self.header in (["freq"], ["dup"]):
            return
        values = [c for c in cells if "%" not in c and not _PCT.fullmatch(c)]  # 비율 열은 버린다
        prev = self.last_header
        if (
            not self.header
            and prev
            and len(values) == len(prev)
            and all(_number(c, f) is not None for c, f in zip(values, prev, strict=True))
        ):
            self.header = prev  # 머리행 없는 숫자만 행: 같은 열 수의 앞 머리행을 쓴다
        if self.header and len(values) >= len(self.header):
            k = len(self.header)
            nums = [_number(c, f) for c, f in zip(values[-k:], self.header, strict=True)]
            if None not in nums:
                counts = dict(zip(self.header, nums, strict=True))
                label = " ".join(values[:-k])
                loc = f"{line.loc} row[{line.idx}]"
                if not label or _STATUS.fullmatch(label):
                    self.emit(counts, line.loc)  # type: ignore[arg-type]
                elif _kind(label) is AgendaType.DIRECTOR_ELECTION:
                    self.named += 1
                    self.ctx = []
                elif _kind(label) is AgendaType.OTHER:
                    # 이름 행일 수 있다: 표가 끝날 때 값 행이 이것 하나면 앞 글과 함께 결과로
                    self.labeled.append((counts, loc, [*self.ctx, label]))  # type: ignore[arg-type]
                    self.ctx = []
                else:
                    self.emit(counts, loc, desc=[label])  # type: ignore[arg-type]
                return
        if sum(_number(c) is not None for c in values) >= 2:
            self.skip(line.loc, f"값 행 해석 불가 {cells[:6]} (머리행 {self.header})")
            self.ctx = []
            return
        if all(_number(c.rstrip("%")) is not None or "%" in c for c in cells):
            return  # 비율·합계만 있는 행
        self.text(" ".join(cells), line.loc)  # '• | 123 votes for' 같은 서술형 행도 문단처럼

    def text(self, text: str, loc: str) -> None:
        counts, first = _text_counts(text)
        if not counts or (set(counts) == {"broker_non_votes"} and not self.vertical):
            self.flush_vertical()
            self.ctx.append(text)
            return
        if set(counts) & set(self.vertical):
            self.flush_vertical()
        if len(text[:first]) > 40:
            self.ctx.append(
                text[:first]
            )  # 한 문단에 설명과 숫자: 'Proposal 2 … received 123 votes for'
        self.add_vertical(counts, loc)

    def close(self) -> None:
        self.end_table()
        self.flush_vertical()


# 주총일이 아닌 날짜: 기준일·회계연도 말·위임장 접수일
_NOT_MEETING_BEFORE = re.compile(
    r"(record\s+date|\bof\s+record\b[^.]{0,60}|(?:year|period)\s+(?:ending|ended)"
    r"|\bfiled\b[^.]{0,100}|\bdated)\W*$",
    re.IGNORECASE,
)
_NOT_MEETING_AFTER = re.compile(r"^\W*(?:\(?the\s+)?[\"“]?record\s+date", re.IGNORECASE)
_HELD = re.compile(r"\b(held|convened)\b", re.IGNORECASE)
_MEETING = re.compile(r"\bmeeting\b", re.IGNORECASE)


def _meeting_date(text: str) -> re.Match[str] | None:
    """본문에서 주총일. 'On May 21, 2025, … held its Annual Meeting'처럼 개최 문장의 날짜를 먼저,
    없으면 첫 날짜. 기준일('May 8, 2025, the record date')·회계연도 말('fiscal year ending
    January 31, 2026')·위임장 접수일('filed … on April 18, 2024')은 주총일로 쓰지 않는다.
    """
    dates = [
        m
        for m in _DATE.finditer(text)
        # 'U.S. Securities and Exchange Commission'의 마침표는 문장 끝이 아니다
        if not _NOT_MEETING_BEFORE.search(
            text[max(0, m.start() - 120) : m.start()].replace("U.S.", "US")
        )
        and not _NOT_MEETING_AFTER.search(text[m.end() : m.end() + 40])
    ]
    for m in dates:
        near = text[max(0, m.start() - 120) : m.end() + 80]
        if _HELD.search(near) and _MEETING.search(near):
            return m
    return dates[0] if dates else None


def parse_item_507(
    html: str, *, cik: str, accession_number: str, skipped: list[str] | None = None
) -> list[MeetingVoteResult]:
    """Item 5.07 결과를 안건별 MeetingVoteResult로. 주총일을 원문에서 못 찾으면 ValueError.

    `skipped`를 주면 읽지 않은 결과의 "accession 위치: 사유"를 덧붙인다.
    """
    skipped = [] if skipped is None else skipped
    parser = _Blocks()
    parser.feed(html)
    parser.close()
    lines = _section(parser.blocks)
    found = _meeting_date(" ".join(" ".join(line.cells) for line in lines))
    if found is None and (cover := _COVER_DATE.search(html)):
        # 본문에 날짜가 없으면 표지의 '보고 사건일'(인라인 XBRL DocumentPeriodEndDate)
        found = _DATE.search(" ".join(unescape(re.sub(r"<[^>]+>", " ", cover.group(1))).split()))
    if found is None:
        raise ValueError("Item 5.07 원문에서 주총일을 찾지 못했습니다")
    date = datetime.strptime(found.group(0), "%B %d, %Y").strftime("%Y-%m-%d")
    reader = _Reader(cik, accession_number, date, skipped)
    for line in lines:
        reader.row(line)
    reader.close()
    return reader.results


def say_on_pay_result(results: list[MeetingVoteResult]) -> MeetingVoteResult | None:
    return next((r for r in results if r.agenda_type is AgendaType.SAY_ON_PAY), None)


def load_vote_results(client: EdgarClient, cik: str, since: str = "2024-01-01") -> VoteResults:
    """회사의 Item 5.07 8-K(submissions `items` 열로 선별)를 받아 결과 표를 파싱한다.

    공시 하나의 형식이 달라 파싱에 실패해도 나머지는 계속 읽고, 실패는 skipped에 남긴다.
    """
    body = client.get(SUBMISSIONS_URL.format(cik=normalize_cik(cik)), use_cache=False)
    raw = json.loads(body)
    recent = raw.get("filings", {}).get("recent", {})
    items = dict(zip(recent.get("accessionNumber", []), recent.get("items", []), strict=False))
    filings = parse_submissions(raw, forms=(FormType.FORM_8K,), since=since).filings
    # recent(최근 약 1,000건)가 since까지 못 덮는 회사(424B2 대량 공시 등)는 오래된 페이지도 본다
    for page in raw.get("filings", {}).get("files", []):
        name = page.get("name")
        if not name or str(page.get("filingTo", "9999")) < since:
            continue
        # 지난 페이지는 바뀌지 않으므로 캐시를 쓴다 (오프라인 재생에도 남는다)
        older = json.loads(client.get(f"{SUBMISSIONS_BASE}{name}"))
        items.update(zip(older.get("accessionNumber", []), older.get("items", []), strict=False))
        filings += parse_submissions(
            {"cik": raw["cik"], "filings": {"recent": older}},
            forms=(FormType.FORM_8K,),
            since=since,
        ).filings
    out = VoteResults()
    for f in sorted(filings, key=lambda f: f.filing_date, reverse=True):
        if "5.07" not in str(items.get(f.accession_number, "")):
            continue
        _, doc = download_filing(client, f)
        html = doc.decode("utf-8", errors="replace")
        try:
            out.results += parse_item_507(
                html, cik=f.cik, accession_number=f.accession_number, skipped=out.skipped
            )
        except ValueError as e:
            out.skipped.append(f"{f.accession_number}: {e}")
    return out
