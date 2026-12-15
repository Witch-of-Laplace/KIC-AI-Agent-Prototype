"""DEF 14A 원문 파서 (Block 2 · 이슈 #12).

HTML(Inline XBRL 포함)을 헤딩 기준 섹션·표·각주로 나누고 결정론적 doc_id를 붙인다.
- 섹션: `{prefix}-{KEY}` (예: SEC-SCT, SEC-CDA, SEC-PROP-1). 같은 KEY가 또 나오면 `-2`.
- 표: `{섹션 doc_id}-TABLE-{n}` / 각주: `FN-{표 또는 섹션 doc_id}-{마커}` (마커 (1)→1, *→STAR)
- Inline XBRL ix:nonFraction·ix:nonNumeric: 이름·contextRef·값(scale·sign·format 반영)·원문 위치.
원문에 없는 값은 만들지 않는다 (못 찾으면 None). 표준 라이브러리만 쓴다.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser

from pydantic import BaseModel, Field

from kic_proxy_agent.schemas import DocumentChunk

# (KEY, 표시 이름, 패턴) — 위에서부터 먼저 맞는 것을 쓴다. 안건(Proposal)은 따로 먼저 본다.
CANONICAL_SECTIONS: list[tuple[str, str, re.Pattern[str]]] = [
    ("SCT", "Summary Compensation Table", re.compile(r"summary compensation table")),
    ("PVP", "Pay Versus Performance", re.compile(r"pay\s+versus\s+performance")),
    ("CDA", "Compensation Discussion and Analysis", re.compile(r"compensation discussion")),
    (
        "DIRECTOR-NOMINEES",
        "Director Nominees",
        re.compile(
            r"director nominees|nominees for (election as )?directors?|election of directors"
        ),
    ),
    (
        "BOARD-MEETINGS",
        "Board Meetings and Attendance",
        re.compile(
            r"board meetings|meetings of the board|board.*attendance|attendance.*(board|director)"
        ),
    ),
    (
        "AUDIT-FEES",
        "Audit Fees",
        re.compile(r"audit(or)?s?['’]?\s+fees|fees (paid|billed) to|principal account\w* fees"),
    ),
]
_CANONICAL_KEYS = {key for key, _, _ in CANONICAL_SECTIONS}
# 안건 번호 앞: 목차 번호 "19. "(CPAY), 괄호 "(Item 1)"(EL·TREX), "Proxy Item No. 3"(ITT) (#123)
# 괄호는 번호 바로 뒤에서 닫힐 때만 ("(Item 1 on Proxy Card)"(CHTR)는 안건 헤딩이 아니다)
_PROP_LEAD = (
    r"(?:\d{1,2}\.\s+)?"
    r"(?:\((?=\s*(?:proxy\s+)?(?:proposal|item)\s*(?:no\.?|number|#)?\s*\w+\s*\)))?"
    r"(?:proxy\s+)?(?:proposal|item)\s*(?:no\.?|number|#)?\s*"
)
_PROPOSAL = re.compile(rf"^{_PROP_LEAD}(\d{{1,2}}|[a-z]+)\b", re.IGNORECASE)
_WORDS = (
    "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen twenty"
)
_WORD_NUM = {w: i for i, w in enumerate(_WORDS.split(), 1)}
# 로마 숫자 안건 헤딩 "ITEM II"(THG) — 대문자일 때만 (#123)
_ROMAN = "I II III IV V VI VII VIII IX X XI XII XIII XIV XV"
_ROMAN_NUM = {r: i for i, r in enumerate(_ROMAN.split(), 1)}
_PROP_NUM = rf"(?:proxy\s+)?(?:proposal|item)\s*(?:no\.?|number|#)?\s*(\d{{1,2}}|{_WORDS.replace(' ', '|')})"
# 제목 끝 괄호 번호 "Advisory Vote to Approve Executive Compensation (Item 3)"(EL),
# "ELECTION OF DIRECTORS (PROXY ITEM NO. 1)"(ITT) / 괄호 번호뿐인 줄 "(Item 3)"
PROP_TAIL = re.compile(rf"\(\s*{_PROP_NUM}\s*\)[\s\u200b\ufeff]*$", re.IGNORECASE)
_PAREN_BARE = re.compile(rf"^\(\s*{_PROP_NUM}\s*\)$", re.IGNORECASE)
_FN_DEF = re.compile(r"^\s*(\(\d{1,2}\)|\([a-z]\)|\*{1,3}|†|‡|§)\s*(\S.*)?$", re.DOTALL)
_FN_REF = re.compile(r"\((\d{1,2}|[a-z])\)|\*{1,3}|†|‡|§")
_MEETING = re.compile(
    # "will be held on", "To Be Held on"(AMZN·SNOW), "to be Held on"(TMO) — 월 이름은 대문자 유지
    r"(?:[Ww]ill [Bb]e|[Tt]o [Bb]e) [Hh]eld\s+(?:[Oo]n\s+)?(?:[A-Z][a-z]+day,\s+)?"
    r"([A-Z][a-z]+ \d{1,2}, \d{4})"
    # 주총 문맥일 때만: "annual meeting … will be conducted in an audio-only format on Monday,
    # March 2, 2026"(NDSN). 'meeting' 없이 쓰면 액면분할·실적발표 날짜를 잡는다
    # 문장 끝이 아닌 점(주소 "virtualshareholdermeeting.com/MSFT25")은 건너뛴다 (#30 MSFT·TMO)
    r"|[Mm]eeting(?:[^.]|\.(?=\S)){0,60}?"
    r"(?:will be (?:conducted|hosted)|will take place|[Tt]o [Bb]e [Hh]eld)\b"
    r"(?:[^.]|\.(?=\S)){0,80}?\bon\s+(?:[A-Z][a-z]+day,\s+)?([A-Z][a-z]+ \d{1,2}, \d{4})"
    # 주총 안내 칸 "When: Monday, May 4, 2026"(LLY)·"Date: December 5, 2025"(MSFT).
    # 앞에 단어가 붙은 "Record Date:"·"Grant Date:"(TSLA 2018 보상)는 제외
    r"|(?<![A-Za-z] )(?<![A-Za-z])(?:When|Date)\s*:\s*(?:[A-Z][a-z]+day,\s+)?([A-Z][a-z]+ \d{1,2}, \d{4})"
)
# 보조 주총일(#150): "will be held on" 꼴이 없을 때 시각(9:00 a.m.) 옆 날짜를 센다.
# 안내 칸 "DATE AND TIME May 20, 2026 9:00 a.m."·대문자 월 "APRIL 30, 2026"·"held virtually on" 등.
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_ANY_DATE = re.compile(rf"\b({_MONTHS})\s+(\d{{1,2}})\s*,?\s+(20\d\d)\b", re.IGNORECASE)
_CLOCK = re.compile(r"\b\d{1,2}(?::\d\d)?\s*[ap]\.?\s?m\b\.?|\bnoon\b", re.IGNORECASE)
_LATE_CLOCK = re.compile(r"\b1[01]:59\b")  # 전자투표·등록 마감 시각
_MEETING_WORD = re.compile(r"meeting|date and time|time and date|\bwhen\b|\bdate\b", re.IGNORECASE)
# 주총일이 아닌 날짜: 기준일·발송일·회계연도 말, 위임장·주주제안 마감 (PAYC·AON 실원문)
_NOT_MEETING = re.compile(
    r"record\s+date|close of business|on or about|mail\w*|first (?:sent|made|distributed)"
    r"|dated|filed|as of|ended|through",
    re.IGNORECASE,
)
_DEADLINE = re.compile(
    r"\b(?:received|no later than|at or before|prior to|submit\w*|proposals?|nominations?"
    r"|must be|deadline|vot(?:e|es|ing) (?:by|until)|until)\b",
    re.IGNORECASE,
)
_MAX_HEADING = 150
# 굵지 않은 안건 헤딩(글자 크기·색으로만 구분, 표 첫 행 등): "ITEM 1— ELECTION OF DIRECTORS",
# "PROPOSAL NO. 1: ...", "Proposal 4 – ...". 나머지 글이 제목처럼(소문자 일반 단어가 적게) 보일 때만.
_PROP_HEAD = re.compile(
    rf"^{_PROP_LEAD}(\d{{1,2}}|{_WORDS.replace(' ', '|')})\b\.?\)?"
    r"\s*[:\-–—]*\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)
_PROP_BARE = re.compile(r"^(?:proposal|item)\s*(?:no\.?|number|#)?$", re.IGNORECASE)
# 굵지 않은 SCT·CD&A 헤딩(글자 크기·색·대문자로만 구분): 문단 전체가 제목 그 자체일 때만.
# "2025 Summary Compensation Table", "Fiscal 2025 Summary Compensation Table",
# "COMPENSATION DISCUSSION AND ANALYSIS", "Compensation Discussion and Analysis (“CD&A”)".
_SOFT_HEAD = re.compile(
    r"^(?:(?:(?:(?:fiscal|fy)\s*(?:year\s+)?)?\d{4}\s+)?summary compensation table"
    r"|compensation discussion (?:and|&) analysis(?:\s*\(\s*[\"“”]?cd&a[\"“”]?\s*\))?)$",
    re.IGNORECASE,
)
_SMALL = "a an and as at by for from in into of on or our its the to with regarding re vs"
_SMALL_WORDS = set(_SMALL.split())
_BLOCK_TAGS = {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr"}
_VOID = {"br", "hr", "img", "meta", "link", "input", "col"}
_SKIP = {"head", "script", "style", "title", "ix:header"}
_SYMBOLS = {"*": "STAR", "**": "STAR2", "***": "STAR3", "†": "DAGGER", "‡": "DDAGGER", "§": "S"}


class FootnoteRef(BaseModel):
    marker: str
    footnote_doc_id: str
    row: int | None = None  # 표 안 위치 (섹션 본문이면 None)
    col: int | None = None


class ImageRef(BaseModel):
    src: str
    alt: str = ""
    owner_doc_id: str = ""  # 소속 표 또는 섹션 doc_id
    row: int | None = None  # 표 안 위치 (섹션 본문이면 None)
    col: int | None = None


class Footnote(BaseModel):
    doc_id: str
    marker: str
    owner_doc_id: str  # 각주가 달린 표 또는 섹션
    section: str
    page: int
    text: str


class ParsedTable(BaseModel):
    doc_id: str
    section_doc_id: str
    section: str
    page: int
    rows: list[list[str]]  # 원문 행·열 그대로 (셀 텍스트, 숫자 정규화는 parse_number)
    footnote_refs: list[FootnoteRef] = Field(default_factory=list)
    image_refs: list[ImageRef] = Field(default_factory=list)
    # rows[r][c] 칸이 차지하는 격자 열 [시작, 끝) — colspan·rowspan을 펼친 위치 (rows와 같은 모양)
    grid: list[list[tuple[int, int]]] = Field(default_factory=list)
    caption: str = ""  # 표 바로 앞 문단(최대 3개) 원문 — 굵지 않은 표 제목 확인용


class Section(BaseModel):
    doc_id: str
    key: str
    name: str  # 표시 이름 (DocumentChunk.section)
    heading: str  # 원문 헤딩
    page: int
    text: str
    footnote_refs: list[FootnoteRef] = Field(default_factory=list)
    image_refs: list[ImageRef] = Field(default_factory=list)


class XbrlContext(BaseModel):
    id: str
    start_date: str | None = None
    end_date: str | None = None
    instant: str | None = None
    dims: dict[str, str] = Field(default_factory=dict)


class XbrlFact(BaseModel):
    name: str  # 예: "ecd:PeoTotalCompAmt"
    kind: str  # "nonFraction" | "nonNumeric"
    context_ref: str
    raw_text: str
    value: float | None = None  # nonFraction: scale·sign·format 반영
    text: str | None = None  # nonNumeric 값
    unit_ref: str | None = None
    decimals: str | None = None
    scale: int = 0
    sign: str | None = None
    format: str | None = None
    doc_id: str | None = None  # 원문 위치 (ix:hidden이면 None)
    section: str = ""
    row: int | None = None
    col: int | None = None


def meeting_date_mentions(text: str) -> dict[str, int]:
    """주총 문맥에서 시각과 함께 나온 날짜(ISO)별 등장 횟수. 마감·기준일 날짜는 세지 않는다."""
    t = re.sub(r"[\s\u200b\ufeff\xa0]+", " ", text)
    out: dict[str, int] = {}
    for m in _ANY_DATE.finditer(t):
        try:
            day = datetime.strptime(f"{m[1].title()} {m[2]} {m[3]}", "%B %d %Y").date()
        except ValueError:
            continue
        before, after = t[max(0, m.start() - 60) : m.start()], t[m.end() : m.end() + 45]
        near = before[-35:] + " " + after
        if (
            _NOT_MEETING.search(before[-40:])
            or _DEADLINE.search(t[max(0, m.start() - 140) : m.start()])
            or not _CLOCK.search(near)
            or _LATE_CLOCK.search(near)
            or not _MEETING_WORD.search(t[max(0, m.start() - 150) : m.end() + 60])
        ):
            continue
        key = day.isoformat()
        out[key] = out.get(key, 0) + 1
    return out


class ParsedDef14A(BaseModel):
    sections: list[Section] = Field(default_factory=list)
    tables: list[ParsedTable] = Field(default_factory=list)
    footnotes: list[Footnote] = Field(default_factory=list)
    facts: list[XbrlFact] = Field(default_factory=list)
    contexts: dict[str, XbrlContext] = Field(default_factory=dict)
    meeting_date: str | None = None  # 원문 "will be held on May 14, 2026" → ISO
    # 주총일 후보 전부(오름차순). 접수일 기준 범위 판단은 provider가 한다(다음 해 주총 안내 등)
    meeting_date_candidates: list[str] = Field(default_factory=list)
    # 보조 후보 {날짜: 횟수}: 위 후보가 없을 때만 provider가 쓴다 (#150)
    meeting_date_mentions: dict[str, int] = Field(default_factory=dict)

    def section(self, key: str) -> Section | None:
        return next((s for s in self.sections if s.key == key), None)

    def section_span(self, key: str) -> list[Section]:
        """key 섹션과 그 하위 섹션들: 다음 알려진 섹션(SCT·PVP…)·안건 헤딩 전까지 (굵은 소제목으로
        잘게 나뉜 CD&A 본문을 모은다. 같은 KEY의 반복 헤딩 "CDA-2"는 이어진다)."""
        start = next((i for i, s in enumerate(self.sections) if s.key == key), None)
        if start is None:
            return []
        out = [self.sections[start]]
        for s in self.sections[start + 1 :]:
            base = re.sub(r"-\d+$", "", s.key) if not s.key.startswith("PROP-") else s.key
            if base != key and (base in _CANONICAL_KEYS or base.startswith("PROP-")):
                break
            out.append(s)
        return out

    def tables_in(self, key: str) -> list[ParsedTable]:
        sec = self.section(key)
        return [t for t in self.tables if sec and t.section_doc_id == sec.doc_id]

    def footnote(self, doc_id: str) -> Footnote | None:
        return next((f for f in self.footnotes if f.doc_id == doc_id), None)

    def ecd_facts(self) -> list[XbrlFact]:
        return [f for f in self.facts if f.name.startswith("ecd:")]

    def to_chunks(self) -> list[DocumentChunk]:
        """MeetingBundle.documents 형식 (섹션 → 그 섹션의 표 → 각주 순)."""
        out: list[DocumentChunk] = []
        for s in self.sections:
            out.append(_chunk(s.doc_id, s.name, s.page, "section", s.text))
            owners = {s.doc_id}
            for t in (t for t in self.tables if t.section_doc_id == s.doc_id):
                if is_page_footer(t.rows):
                    continue  # 쪽 꼬리말은 검색 조각으로 두지 않는다 (표 자체는 추출기용으로 남김)
                owners.add(t.doc_id)
                text = "\n".join(" | ".join(r) for r in t.rows)
                out.append(_chunk(t.doc_id, s.name, t.page, "table", text))
            for f in (f for f in self.footnotes if f.owner_doc_id in owners):
                out.append(_chunk(f.doc_id, f.section, f.page, "footnote", f.text))
        return out


def _chunk(doc_id: str, section: str, page: int, kind: str, text: str) -> DocumentChunk:
    return DocumentChunk(doc_id=doc_id, section=section, page=page, kind=kind, text=text)


# --- 숫자 ---------------------------------------------------------------------


def parse_number(text: str) -> float | None:
    """표 셀 숫자 정규화: $·쉼표·%·각주 마커 제거, (123)은 음수, 대시·빈칸은 None."""
    t = re.sub(r"[*†‡§]", "", text)
    t = re.sub(r"(?<=[\d%)])\s*\((?:\d{1,2}|[a-z])\)\s*$", "", t.strip())
    t = t.replace("$", "").replace(",", "").replace("%", "").replace(" ", "").strip()
    neg = t.startswith("(") and t.endswith(")")
    t = t.strip("()")
    if not re.fullmatch(r"-?\d+(\.\d+)?", t):
        return None
    return -float(t) if neg else float(t)


def _ix_value(raw: str, fmt: str | None, scale: int, sign: str | None) -> float | None:
    fmt = (fmt or "").lower()
    if "zerodash" in fmt or "fixed-zero" in fmt:
        num = Decimal(0)
    else:
        t = raw.strip()
        if "comma-decimal" in fmt or "numcommadecimal" in fmt:
            t = t.replace(".", "").replace(" ", "").replace(",", ".")
        t = re.sub(r"[^\d.]", "", t)
        try:
            num = Decimal(t)
        except InvalidOperation:
            return None
    num *= Decimal(10) ** scale
    return float(-num if sign == "-" else num)


# --- 1단계: HTML → 문단·표 목록 ------------------------------------------------


class _Para:
    def __init__(self, page: int) -> None:
        self.page = page
        self.runs: list[tuple[str, bool]] = []
        self.images: list[tuple[str, str]] = []  # (src, alt)
        self.linked = False  # 문서 안 앵커 링크(<a href="#...">) 글자가 있나 — 목차 항목

    @property
    def text(self) -> str:
        return _clean("".join(t for t, _ in self.runs))

    @property
    def all_bold(self) -> bool:
        return all(b for t, b in self.runs if t.strip())


class _Table:
    def __init__(self, page: int) -> None:
        self.page = page
        self.rows: list[list[_Para]] = []
        self.spans: list[list[tuple[int, int]]] = []  # 칸마다 (colspan, rowspan)

    def text_rows(self) -> list[list[str]]:
        rows = [[c.text for c in r] for r in self.rows]
        return [r for r in rows if any(r)]

    def grid(self) -> list[list[tuple[int, int]]]:
        """text_rows()와 같은 모양으로, 칸마다 격자 열 [시작, 끝). 위 행 rowspan 칸은 건너뛴다."""
        taken: dict[int, int] = {}  # 격자 열 → 이 행을 포함해 아직 덮는 행 수
        out = []
        for row, spans in zip(self.rows, self.spans, strict=True):
            pos, cells = 0, []
            for cs, rs in spans:
                while taken.get(pos, 0) > 0:
                    pos += 1
                cells.append((pos, pos + cs))
                for k in range(pos, pos + cs):
                    taken[k] = max(taken.get(k, 0), rs)
                pos += cs
            taken = {k: v - 1 for k, v in taken.items() if v > 1}
            if any(c.text for c in row):
                out.append(cells)
        return out


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s.replace("\xa0", " ")).strip()


def _span(attrs: dict[str, str], key: str) -> int:
    m = re.match(r"\s*(\d+)", attrs.get(key, ""))
    return min(max(int(m.group(1)), 1), 1000) if m else 1


def _is_bold(tag: str, attrs: dict[str, str]) -> bool:
    style = attrs.get("style", "").replace(" ", "").lower()
    return (
        tag in {"b", "strong", "th"}
        or re.fullmatch(r"h[1-6]", tag) is not None
        or bool(re.search(r"font-weight:(bold|[6-9]00)", style))
    )


class _Html(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.items: list[_Para | _Table] = []
        self.page = 1
        self.stack: list[tuple[str, bool, bool]] = []  # (tag, bold, page_break_after)
        self.para = _Para(1)
        self.table: _Table | None = None
        self.depth = 0  # 표 중첩 깊이 (안쪽 표는 바깥 셀 텍스트로)
        self.cell: _Para | None = None
        self._br = False  # 표 밖 <br> 뒤: 다음 글자가 굵은 헤딩의 연속이면 이어 붙인다
        # 열린 ix 사실: (속성, 텍스트, 위치, 표 밖에서 시작했나, 시작 시 items 길이)
        self.facts: list[tuple[dict[str, str], list[str], object, bool, int]] = []
        self.done_facts: list[tuple[dict[str, str], str, object]] = []
        self.contexts: dict[str, XbrlContext] = {}
        self._ctx: XbrlContext | None = None
        self._ctx_field: str | None = None
        self.ns: dict[str, str] = {}  # xmlns 접두사 → 네임스페이스 URI
        self.anchors: list[bool] = []  # 열린 <a>마다 문서 안 링크(href="#...")인가
        self.section_images: list[tuple[int, str, str]] = []  # (item_idx, src, alt)

    @property
    def skipping(self) -> bool:
        return any(t in _SKIP for t, _, _ in self.stack)

    def _flush(self) -> None:
        self._br = False
        if self.depth == 0:
            if self.para.text:
                self.items.append(self.para)
            elif self.para.images:
                for src, alt in self.para.images:
                    self.section_images.append((len(self.items), src, alt))
            self.para = _Para(self.page)

    def _boundary(self) -> None:
        """블록 경계: 표 밖이면 문단을 끝내고, 표 안이면 셀 텍스트에 공백을 넣는다."""
        if self.depth == 0:
            self._flush()
        elif self.cell is not None:
            self.cell.runs.append((" ", True))

    def _page_break(self) -> None:
        self._flush()
        self.page += 1
        self.para.page = self.page

    def handle_starttag(self, tag: str, attrs_list: list[tuple[str, str | None]]) -> None:
        attrs = {k: v or "" for k, v in attrs_list}
        for k, v in attrs.items():
            if k.startswith("xmlns:"):
                self.ns.setdefault(k[6:], v)
        style = attrs.get("style", "").replace(" ", "").lower()
        if "page-break-before:always" in style or "break-before:page" in style:
            self._page_break()
        after = "page-break-after:always" in style or "break-after:page" in style
        if tag == "a":
            self.anchors.append(attrs.get("href", "").strip().startswith("#"))
        if tag == "br":
            if self.depth:
                self._boundary()
            else:
                self._br = True
        elif tag in _BLOCK_TAGS:
            self._boundary()
        if tag == "table":
            self._flush()
            self.depth += 1
            if self.depth == 1:
                self.table = _Table(self.page)
        elif tag == "tr" and self.depth == 1 and self.table:
            self.table.rows.append([])
            self.table.spans.append([])
        elif tag in ("td", "th") and self.depth == 1 and self.table:
            if not self.table.rows:
                self.table.rows.append([])
                self.table.spans.append([])
            self.cell = _Para(self.page)
            self.table.rows[-1].append(self.cell)
            self.table.spans[-1].append((_span(attrs, "colspan"), _span(attrs, "rowspan")))
        elif tag in ("ix:nonfraction", "ix:nonnumeric"):
            where = None if self.skipping else (self.cell if self.depth else self.para)
            top = where is not None and self.depth == 0
            self.facts.append(({"kind": tag[3:], **attrs}, [], where, top, len(self.items)))
        elif tag == "xbrli:context":
            self._ctx = self.contexts.setdefault(
                attrs.get("id", ""), XbrlContext(id=attrs.get("id", ""))
            )
        elif tag in ("xbrli:startdate", "xbrli:enddate", "xbrli:instant"):
            self._ctx_field = tag[6:]
        elif tag == "xbrldi:explicitmember":
            self._ctx_field = "dim:" + attrs.get("dimension", "")
        elif tag == "img" and not self.skipping:
            src = attrs.get("src", "").strip()
            alt = attrs.get("alt", "").strip()
            if src or alt:
                target = self.cell if self.depth else self.para
                if target is not None:
                    target.images.append((src, alt))
        if tag in _VOID:
            if after:
                self._page_break()
            return
        bold = _is_bold(tag, attrs) or bool(self.stack and self.stack[-1][1])
        self.stack.append((tag, bold, after))

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.anchors:
            self.anchors.pop()
        if tag in ("ix:nonfraction", "ix:nonnumeric") and self.facts:
            attrs, buf, where, top, start = self.facts.pop()
            if top and where is not self.para and not where.text:
                # 문단·표를 감싼 텍스트 블록: 시작 문단은 비어 버려졌으니 그 안의 첫 item으로
                where = self.items[start] if len(self.items) > start else self.para
            self.done_facts.append((attrs, "".join(buf), where))
        elif tag == "xbrli:context":
            self._ctx = None
        self._ctx_field = None
        if tag in _BLOCK_TAGS:
            self._boundary()
        if tag in ("td", "th") and self.depth == 1:
            self.cell = None
        if tag == "table" and self.depth:
            self.depth -= 1
            if self.depth == 0 and self.table:
                if self.table.text_rows():
                    self.items.append(self.table)
                else:
                    for row in self.table.rows:
                        for cell in row:
                            for src, alt in cell.images:
                                self.section_images.append((len(self.items), src, alt))
                self.table = None
                self.para = _Para(self.page)
        if not any(t == tag for t, _, _ in self.stack):
            return
        while self.stack:
            t, _, after = self.stack.pop()
            if after:
                self._page_break()
            if t == tag:
                break

    def handle_data(self, data: str) -> None:
        for _, buf, *_ in self.facts:
            buf.append(data)
        if self._ctx and self._ctx_field and data.strip():
            if self._ctx_field.startswith("dim:"):
                self._ctx.dims[self._ctx_field[4:]] = data.strip()
            else:
                setattr(self._ctx, self._ctx_field.replace("date", "_date"), data.strip())
        if self.skipping:
            return
        bold = bool(self.stack and self.stack[-1][1])
        if self._br and not self.depth and data.strip():
            if bold and self.para.text and self.para.all_bold:
                self._br = False
                self.para.runs.append((" ", True))  # 굵은 헤딩 안 줄바꿈은 헤딩 하나로
            else:
                self._flush()
        target = self.cell if self.depth else self.para
        if target is not None:
            target.runs.append((data, bold))
            target.linked |= any(self.anchors) and bool(data.strip())


# --- 2단계: 섹션·표·각주 ------------------------------------------------------


class _RawSec:
    def __init__(self, heading: str, key: str, name: str, page: int) -> None:
        self.heading, self.key, self.name, self.page = heading, key, name, page
        self.paras: list[_Para] = []
        self.tables: list[tuple[_Table, list]] = []  # (표, 그 표의 각주)
        self.fns: list[tuple[str, str, int, list]] = []  # (마커, 설명, 쪽, 원문 조각들)
        self.images: list[tuple[str, str]] = []
        self.src: object = None  # 헤딩 원문 조각
        self.soft = False  # 굵지 않은 SCT·CD&A 헤딩(_SOFT_HEAD)으로 시작했나


def _slug(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "-", s.upper()).strip("-")[:40].strip("-") or "UNTITLED"


def classify_heading(title: str) -> tuple[str, str]:
    """헤딩 텍스트 → (KEY, 표시 이름). 안건이면 PROP-n, 알려진 섹션이 아니면 slug."""
    for m in (_PROPOSAL.match(title), PROP_TAIL.search(title)):
        n = m.group(1) if m else ""
        num = int(n) if n.isdigit() else _WORD_NUM.get(n.lower()) or _ROMAN_NUM.get(n)
        if num:
            return f"PROP-{num}", title
    low = title.lower()
    for key, name, pat in CANONICAL_SECTIONS:
        if pat.search(low):
            return key, name
    return _slug(title), title


def _heading_text(item: _Para | _Table) -> str | None:
    if isinstance(item, _Para):
        text = item.text
        ok = item.all_bold and not _FN_DEF.match(text)
    else:
        cells = [c for r in item.rows for c in r if c.text]
        if len(cells) != 1:
            return None
        text = cells[0].text
        ok = cells[0].all_bold or classify_heading(text)[0] != _slug(text)
    if ok and len(text) <= _MAX_HEADING and re.search(r"[A-Za-z]", text):
        return text
    return None


def _title_like(text: str) -> bool:
    """제목 문구인가: 문장이 아니라 대부분 대문자로 시작하는 단어 (일반 소문자 단어 ≤ 1/4)."""
    words = re.findall(r"[A-Za-z][\w’'&.-]*", text)
    if not words or len(text) > _MAX_HEADING or text.rstrip().endswith((".", ";", ",")):
        return False
    lower = [w for w in words if w[0].islower() and w.lower() not in _SMALL_WORDS]
    return len(lower) <= len(words) // 4


def _short_title(text: str) -> bool:
    """번호 칸 옆의 문장형 제목 "Advisory vote on executive compensation."(SEIC): 대문자로 시작하는
    한 문장(중간 마침표 없음), 짧은 글."""
    t = text.strip().rstrip(".")
    return 0 < len(t) <= 80 and t[0].isupper() and not re.search(r"[.;:]\s", t)


def proposal_heading(text: str, bare_ok: bool = False) -> str | None:
    """굵기와 상관없이 안건 헤딩으로 볼 문구면 그 텍스트. '(continued)' 쪽머리·본문 문장은 None."""
    m = _PROP_HEAD.match(text)
    if re.search(r"continued", text, re.IGNORECASE) or len(text) > _MAX_HEADING:
        return None
    if not m:
        tail = PROP_TAIL.search(text)
        return text if tail and _title_like(text[: tail.start()]) else None
    rest = m.group(2).strip().strip("\u200b\ufeff ")  # 폭 없는 공백 "Proposal 2\u200b"(FDX)
    if (not rest and bare_ok) or (rest and _title_like(rest)):
        return text
    return None


_NAV_LINK = re.compile(r"(?:back\s+to\s+|return\s+to\s+)?(?:table\s+of\s+)?contents", re.IGNORECASE)
# 쪽 꼬리말 표: 한 줄, 쪽 번호 칸 + "… Proxy Statement" 칸 ("2025 Proxy Statement |  | 3")
_PAGE_NO = re.compile(r"(?:[A-Z]-)?\d{1,3}|[ivxlc]{1,6}", re.IGNORECASE)


def is_page_footer(rows: list[list[str]]) -> bool:
    """쪽 머리말·꼬리말 표면 True. 근거로 쓰이지 않고 검색에서 'proxy statement' 질의만 가로챈다."""
    if len(rows) != 1:
        return False
    cells = [c.strip("\u200b\ufeff |") for c in rows[0]]
    cells = [c for c in cells if c]
    return (
        1 <= len(cells) <= 3
        and any(_PAGE_NO.fullmatch(c) for c in cells)
        and any("proxy statement" in c.lower() and len(c) <= 80 for c in cells)
    )


def _visible(item: _Para | _Table) -> str:
    return item.text.strip("\u200b\ufeff ") if isinstance(item, _Para) else ""


def _near(items: list[_Para | _Table], i: int, step: int) -> _Para | None:
    """i 앞(step=-1)·뒤(+1)의 첫 글자 있는 문단 (폭 없는 공백 문단은 건너뛰고, 표를 만나면 None)."""
    j = i + step
    while 0 <= j < len(items):
        it = items[j]
        if isinstance(it, _Table):
            return None
        if _visible(it):
            return it
        j += step
    return None


def _title_line(item: _Para | None) -> str | None:
    """안건 번호 줄과 합칠 제목 줄: 제목 꼴이고 그 자신은 번호 줄이 아니며 목차 링크가 아닐 때."""
    if item is None or item.linked:
        return None
    text = _visible(item)
    return text if _title_like(text) and not proposal_heading(text, bare_ok=True) else None


def _same_prop_before(items: list[_Para | _Table], i: int, marks: dict[int, str]) -> bool:
    """i 바로 앞(빈 문단 건너뜀) 항목이 이미 같은 번호 안건 헤딩인가 (헤딩 표 뒤 반복 번호 줄)."""
    key = classify_heading(_visible(items[i]))[0]
    j = i - 1
    while j >= 0 and isinstance(items[j], _Para) and not _visible(items[j]):
        j -= 1
    if j < 0:
        return False
    head = marks.get(id(items[j])) or _heading_text(items[j])
    return bool(head) and classify_heading(head)[0] == key


def _proposal_marks(items: list[_Para | _Table]) -> tuple[dict[int, str], set[int]]:
    """굵은 헤딩으로 안 잡히는 안건 헤딩 → {id(item): 헤딩}, 헤딩에 합쳐 버릴 item id.

    - 문단: 제목 같은 "Proposal No. 1: Election of Directors" (쪽마다 반복되는 쪽머리도 같은 번호 안건)
    - 세 문단으로 나뉜 "PROPOSAL" / "ONE" / "Election of Directors"
    - 표: 첫 두 행 중 칸 하나짜리 행이 안건 헤딩("Item 1" 다음 행이 제목이면 합침). 표는 그 안건 섹션에 남긴다.
    """
    marks: dict[int, str] = {}
    skip: set[int] = set()
    for i, item in enumerate(items):
        if isinstance(item, _Para) and (paren := _PAREN_BARE.match(_visible(item))):
            # 제목 줄 다음 괄호 번호 줄 "(Item 3)"(EL·ITT·TREX)은 "제목 (Item 3)" 헤딩 하나로
            prev = _near(items, i, -1)
            title = _title_line(prev) if prev is not None and id(prev) not in marks else None
            marks[id(item)] = f"{title} {paren.group(0)}" if title else paren.group(0)
            if title and prev is not None:
                skip.add(id(prev))
            continue
        if _heading_text(item) and isinstance(item, _Para):
            continue
        if isinstance(item, _Para):
            text = item.text
            nxt = [it.text if isinstance(it, _Para) else "" for it in items[i + 1 : i + 3]]
            if _PROP_BARE.match(text) and len(nxt) == 2 and _WORD_NUM.get(nxt[0].lower()):
                if _title_like(nxt[1]):
                    marks[id(item)] = f"{text} {nxt[0]} — {nxt[1]}"
                    skip.update(id(it) for it in items[i + 1 : i + 3])
            elif title := proposal_heading(text):
                marks[id(item)] = title
            elif proposal_heading(_visible(item), bare_ok=True) and not _same_prop_before(
                items, i, marks
            ):
                # 굵지 않은 번호뿐인 줄 "PROPOSAL 4" 바로 다음 줄이 제목일 때만 (EXEL·SOLS)
                after = _near(items, i, 1)
                if after is not None and (title := _title_line(after)):
                    marks[id(item)] = f"{_visible(item)} — {title}"
                    skip.add(id(after))
            continue
        if _heading_text(item):
            continue
        # 빈 칸·폭 없는 공백(\u200b)만 든 칸은 빼고 본다
        rows = [
            [c.strip("\u200b\ufeff ") for c in r if c.strip("\u200b\ufeff ")]
            for r in item.text_rows()
        ]
        rows = [r for r in rows if r][:3]
        for r, cells in enumerate(rows[:2]):
            nxt = rows[r + 1] if r + 1 < len(rows) else []
            bare = proposal_heading(cells[0], bare_ok=True) and not proposal_heading(cells[0])
            if bare and len(cells) <= 2:
                # 번호 칸 옆 제목 칸(CG) 또는 다음 행 제목(APD: 옆 칸은 본문)
                side, below = cells[1:], nxt if len(nxt) == 1 else []
                cands = [c for c in side + below if _title_like(c)]
                cands += [c for c in side if _short_title(c)]  # 문장형 제목은 마지막에
                if title := next(iter(cands), None):
                    marks[id(item)] = f"{cells[0]} — {title}"
                    break
                # 번호만 든 한 행 표 바로 다음 제목 문단 (SWKS)
                after = _near(items, i, 1) if len(cells) == 1 and len(rows) == 1 else None
                if after is not None and (title := _title_line(after)):
                    marks[id(item)] = f"{cells[0]} — {title}"
                    skip.add(id(after))
                    break
            if len(cells) != 1:
                continue
            if title := proposal_heading(cells[0]):
                marks[id(item)] = title
                break
    return marks, skip


_BULLETS = {"•", "●", "▪", "◦", "■", "·", "–", "-", "o"}


def _bullet_row(item: _Table) -> _Para | None:
    """글머리표 한 줄짜리 표(`• Chubb Limited`)면 글 칸을 돌려준다.

    이사 약력의 겸직·경력 목록이 이런 표로 되어 있어, 표 조각으로 떼면 "Other current directorships:"
    제목과 후보 약력 본문에서 떨어져 누구의 값인지 알 수 없다 (감사 확신도 저하 → 재조사 반복, #150).
    """
    rows = [r for r in item.rows if any(c.text for c in r)]
    if len(rows) != 1:
        return None
    cells = [c for c in rows[0] if c.text]
    if len(cells) != 2 or cells[0].text not in _BULLETS or cells[1].text in _BULLETS:
        return None
    return cells[1]


def _marker_id(marker: str) -> str:
    m = marker.strip("()")
    return _SYMBOLS.get(m, m.upper())


def _footnote_rows(item: _Table) -> list[tuple[str, str]] | None:
    """표 형태 각주(마커 칸 + 설명 칸)면 [(마커, 설명)]."""
    out = []
    for row in item.text_rows():
        cells = [c for c in row if c]
        if len(cells) < 2 or not _FN_DEF.fullmatch(cells[0]):
            return None
        out.append((cells[0], " ".join(cells[1:])))
    return out or None


def _refs(
    text: str, fn_ids: dict[str, str], row: int | None = None, col: int | None = None
) -> list[FootnoteRef]:
    found = []
    for m in _FN_REF.finditer(text):
        mid = _marker_id(m.group(0))
        if mid in fn_ids and all(r.marker != mid for r in found):
            found.append(FootnoteRef(marker=mid, footnote_doc_id=fn_ids[mid], row=row, col=col))
    return found


def _fn_follows(items: list[_Para | _Table], start: int) -> bool:
    """마커 없는 문단 뒤(표·헤딩 전)에 각주 정의가 또 나오면 각주 목록이 이어지는 중이다."""
    for item in items[start:]:
        if isinstance(item, _Table) or _heading_text(item):
            return False
        m = _FN_DEF.match(item.text)
        if m and m.group(2):
            return True
    return False


_ECD_NS = "http://xbrl.sec.gov/ecd/"


def _ecd_name(name: str, ns: dict[str, str]) -> str:
    """SEC ECD 네임스페이스(http://xbrl.sec.gov/ecd/YYYY)에 묶인 접두사는 'ecd:'로 통일한다."""
    pre, sep, local = name.partition(":")
    if sep and pre != "ecd" and ns.get(pre, "").startswith(_ECD_NS):
        return f"ecd:{local}"
    return name


def parse_def14a(html: str | bytes, prefix: str = "SEC") -> ParsedDef14A:
    """DEF 14A HTML → 섹션·표·각주·XBRL 사실. 같은 입력이면 doc_id가 항상 같다."""
    if isinstance(html, bytes):
        try:
            html = html.decode("utf-8")
        except UnicodeDecodeError:
            html = html.decode("cp1252", errors="replace")
    p = _Html()
    p.feed(html)
    p.close()
    p._flush()

    captions: dict[int, str] = {}  # id(표) → 바로 앞 문단(다른 표 전까지, 최대 3개)
    for i, item in enumerate(p.items):
        if isinstance(item, _Table):
            prev: list[str] = []
            for b in reversed(p.items[max(0, i - 3) : i]):
                if isinstance(b, _Table):
                    break
                prev.insert(0, b.text)
            captions[id(item)] = " / ".join(prev)

    raw = [_RawSec("", "COVER", "Cover", 1)]
    last_fns: list | None = None  # 직전 표의 각주 목록 (표 바로 뒤 각주는 그 표에 붙는다)
    fn_open = False  # 직전 item이 각주 정의였나 (여러 문단 각주 이어 붙이기)
    marks, merged = _proposal_marks(p.items)
    sec_imgs: dict[int, list[tuple[str, str]]] = {}
    for idx, src, alt in p.section_images:
        sec_imgs.setdefault(idx, []).append((src, alt))
    for i, item in enumerate(p.items):
        if imgs := sec_imgs.get(i):
            raw[-1].images.extend(imgs)
        if id(item) in merged:
            continue
        if isinstance(item, _Para) and item.linked and _NAV_LINK.fullmatch(_visible(item)):
            # 쪽마다 반복되는 "Table of Contents" 목차 링크: 제목이 아니다. 제목으로 읽으면 본문이
            # 쪽마다 'TABLE-OF-CONTENTS-n' 섹션으로 끊긴다 (파일럿 15곳 중 7곳, #150)
            continue
        title = marks.get(id(item)) or _heading_text(item)  # 합친 안건 헤딩이 먼저 (#123)
        soft = False
        if (
            not title
            and isinstance(item, _Para)
            and not item.linked
            and _SOFT_HEAD.match(item.text)
        ):
            title, soft = item.text, True  # 굵지 않은 SCT·CD&A 헤딩 (목차 링크는 제외)
        prev = raw[-1]
        if (
            title
            and isinstance(item, _Para)
            and (soft or (prev.soft and not prev.tables))
            and classify_heading(title)[0] == prev.key
        ):
            # 같은 KEY의 쪽머리 반복("Compensation Discussion and Analysis"), 또는 굵지 않은
            # "Summary Compensation Table" 바로 뒤 굵은 "2025 Summary Compensation Table"은 새 섹션이 아니다
            prev.paras.append(item)
            last_fns, fn_open = None, False
            continue
        if (
            title
            and not soft
            and isinstance(item, _Para)
            and prev.key.startswith("PROP-")
            and not prev.paras
            and not prev.tables
            and proposal_heading(prev.heading.strip("\u200b\ufeff "), bare_ok=True)
            and not proposal_heading(prev.heading.strip("\u200b\ufeff "))
            and not classify_heading(title)[0].startswith("PROP-")
            and _title_like(title)
        ):
            # 번호뿐인 헤딩("PROPOSAL NO. 1") 바로 뒤 굵은 제목("ELECTION OF DIRECTORS")은 한 헤딩으로
            prev.heading = prev.name = f"{prev.heading.strip()} — {title}"
            continue
        if title:
            raw.append(_RawSec(title, *classify_heading(title), item.page))
            raw[-1].soft = soft
            last_fns, fn_open = None, False
            if isinstance(item, _Table) and id(item) in marks:
                raw[-1].tables.append((item, last_fns := []))  # 안건 헤딩 표는 그 섹션 표로 남긴다
                continue
            raw[-1].src = item
            continue
        sec = raw[-1]
        owner = sec.fns if last_fns is None else last_fns
        if isinstance(item, _Table):
            fn_rows = _footnote_rows(item)
            if fn_rows:
                owner.extend((m, t, item.page, [item]) for m, t in fn_rows)
                fn_open = True
                continue
            bullet = _bullet_row(item)
            if bullet is not None:
                # 목록 항목은 본문에도 넣는다 (제목·약력과 같은 조각). 표는 추출기용으로 그대로 둔다
                item_para = _Para(bullet.page)
                item_para.runs = [("• ", False), *bullet.runs]
                sec.paras.append(item_para)
            last_fns, fn_open = [], False
            sec.tables.append((item, last_fns))
            continue
        m = _FN_DEF.match(item.text)
        if m and m.group(2):
            owner.append((m.group(1), m.group(2).strip(), item.page, [item]))
            fn_open = True
            continue
        if fn_open and owner and _fn_follows(p.items, i + 1):
            mk, text, page, srcs = owner[-1]
            owner[-1] = (mk, f"{text} {item.text}", page, [*srcs, item])
            continue
        sec.paras.append(item)
        last_fns, fn_open = None, False
    if tail_imgs := sec_imgs.get(len(p.items)):
        raw[-1].images.extend(tail_imgs)

    out = ParsedDef14A(contexts=p.contexts)
    where_map: dict[int, tuple[str, str, int | None, int | None]] = {}
    seen: dict[str, int] = {}

    def add_fns(owner_id: str, sec: _RawSec, fns: list) -> dict[str, str]:
        ids: dict[str, str] = {}
        for marker, text, page, srcs in fns:
            mid = _marker_id(marker)
            fid = ids.setdefault(mid, f"FN-{owner_id}-{mid}")
            for src in srcs:
                where_map.setdefault(id(src), (fid, sec.name, None, None))
            if not any(f.doc_id == fid for f in out.footnotes):
                label = f"{sec.name} — Footnote {marker.strip('()')}"
                out.footnotes.append(
                    Footnote(
                        doc_id=fid,
                        marker=mid,
                        owner_doc_id=owner_id,
                        section=label,
                        page=page,
                        text=text,
                    )
                )
        return ids

    for i, sec in enumerate(raw):
        later = any(r.key == sec.key for r in raw[i + 1 :])
        rec_head = re.search(r"\brecommends?\b", sec.heading, re.IGNORECASE)  # 이사회 권고 헤딩
        if not sec.paras and not sec.tables and (later or sec.key == "COVER") and not rec_head:
            continue  # 목차 줄처럼 본문 없이 뒤에 다시 나오는 헤딩
        seen[sec.key] = seen.get(sec.key, 0) + 1
        key = sec.key + (f"-{seen[sec.key]}" if seen[sec.key] > 1 else "")
        sid = f"{prefix}-{key}"
        body = "\n".join(para.text for para in sec.paras)
        para_imgs = [
            im
            for para in ([sec.src] if isinstance(sec.src, _Para) else []) + sec.paras
            for im in para.images
        ]
        s = Section(
            doc_id=sid,
            key=key,
            name=sec.name,
            heading=sec.heading,
            page=sec.page,
            text=body,
            image_refs=[
                ImageRef(src=src, alt=alt, owner_doc_id=sid)
                for src, alt in [*sec.images, *para_imgs]
            ],
        )
        s.footnote_refs = _refs(body, add_fns(sid, sec, sec.fns))
        out.sections.append(s)
        for para in [sec.src, *sec.paras]:
            where_map[id(para)] = (sid, sec.name, None, None)
        for n, (tbl, fns) in enumerate(sec.tables, 1):
            tid = f"{sid}-TABLE-{n}"
            fn_ids = add_fns(tid, sec, fns)
            rows = tbl.text_rows()
            where_map[id(tbl)] = (tid, sec.name, None, None)
            t = ParsedTable(
                doc_id=tid,
                section_doc_id=sid,
                section=sec.name,
                page=tbl.page,
                rows=rows,
                grid=tbl.grid(),
                caption=captions.get(id(tbl), ""),
            )
            kept = [r for r in tbl.rows if any(c.text for c in r)]
            for r, row in enumerate(kept):
                for c, cell in enumerate(row):
                    t.footnote_refs += _refs(cell.text, fn_ids, r, c)
                    t.image_refs += [
                        ImageRef(src=src, alt=alt, owner_doc_id=tid, row=r, col=c)
                        for src, alt in cell.images
                    ]
                    where_map[id(cell)] = (tid, sec.name, r, c)
            out.tables.append(t)

    for attrs, raw_text, where in p.done_facts:
        loc = where_map.get(id(where)) if where is not None else None
        kind = "nonFraction" if attrs["kind"] == "nonfraction" else "nonNumeric"
        scale = int(attrs.get("scale") or 0)
        nil = attrs.get("xsi:nil", "").lower() == "true"
        fact = XbrlFact(
            name=_ecd_name(attrs.get("name", ""), p.ns),
            kind=kind,
            context_ref=attrs.get("contextref", ""),
            raw_text=_clean(raw_text),
            unit_ref=attrs.get("unitref"),
            decimals=attrs.get("decimals"),
            scale=scale,
            sign=attrs.get("sign"),
            format=attrs.get("format"),
            doc_id=loc[0] if loc else None,
            section=loc[1] if loc else ("ix:hidden" if where is None else ""),
            row=loc[2] if loc else None,
            col=loc[3] if loc else None,
        )
        if kind == "nonFraction" and not nil:
            fact.value = _ix_value(raw_text, fact.format, scale, fact.sign)
        elif kind == "nonNumeric":
            fact.text = fact.raw_text
        out.facts.append(fact)

    full = "\n".join(s.text for s in out.sections)
    # "will be held on …"이 여러 번 나오면 가장 이른 날짜: 다음 해 주총("2027 Annual Meeting
    # … will be held on May 19, 2027", 주주제안 마감 안내)은 항상 이번 주총보다 늦다 (HAL·NDSN)
    dates = []
    for m in _MEETING.finditer(full):
        try:
            raw = next(g for g in m.groups() if g)
            dates.append(datetime.strptime(raw, "%B %d, %Y").date())
        except ValueError:
            continue
    out.meeting_date_candidates = sorted({d.isoformat() for d in dates})
    out.meeting_date_mentions = meeting_date_mentions(full)
    if dates:
        out.meeting_date = min(dates).isoformat()
    return out
