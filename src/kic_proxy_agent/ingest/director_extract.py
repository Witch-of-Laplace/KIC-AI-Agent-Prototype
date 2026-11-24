"""DEF 14A 이사별 겸직·출석·현직 CEO 추출 (Block 3 · 이슈 #14).

입력은 `parse_def14a` 결과(ParsedDef14A). 출력 값마다 원문 doc_id를 붙이고,
원문에 없는 값은 만들지 않는다 ("at least 75%"는 하한 attendance_min_pct로만 기록).
- 이사 영역: DIRECTOR-NOMINEES 또는 이사 선임 PROP-n 섹션부터 다음 알려진 섹션·안건 전까지.
  그 사이의 이름 헤딩(slug) 섹션은 이사 바이오로 본다.
- 후보 표: 헤더 키워드(Name, Occupation, Independent, Other Public Boards, Attendance)로 열을 찾는다.
- BOARD-MEETINGS: 75% 일괄 문장, "except for Mr. X", 이사 1명·% 1개 문장, 예외 각주.
- 이름 매칭: 정규화 전체 이름 → 유일한 성. 실패하면 None과 경고.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from kic_proxy_agent.ingest.def14a_parser import (
    CANONICAL_SECTIONS,
    ParsedDef14A,
    ParsedTable,
    Section,
    parse_number,
)

_CANON = {k for k, _, _ in CANONICAL_SECTIONS}
_ELECT = re.compile(r"elect\w*\s+(?:of\s+)?(?:\w+\s+)?directors?", re.IGNORECASE)
_HONOR = r"(?:Mr|Ms|Mrs|Dr)\."
_MENTION = re.compile(rf"\b{_HONOR}\s+((?:[A-Z][\w'\-]*\.?\s+)*[A-Z][\w'\-]+)")
_PERSON = re.compile(r"^(?:[A-Z][\w'\-]*\.?\s+){1,3}[A-Z][\w'\-]+(?:,?\s+(?:Jr|Sr|II|III|IV)\.?)?$")
_SUFFIX = {"jr", "sr", "ii", "iii", "iv"}
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*(?:%|percent)")
_BLANKET = re.compile(
    r"\b(?:each|all|every)\b.*?\battended\s+(?:at least|more than|over)\s+(?:75|seventy-five)"
    r"\s*(?:%|percent)",
    re.IGNORECASE,
)
_EXCEPT = re.compile(r"\bexcept(?:\s+for)?\b(.*)$", re.IGNORECASE)
_SENT = re.compile(r"(?<=[.!?])(?<!\bMr\.)(?<!\bMs\.)(?<!\bDr\.)(?<!Mrs\.)(?<!\b[A-Z]\.)\s+")
_SENT_FN = re.compile(r"(?<=[.!?]\(\d\))\s+")
_CEO = re.compile(r"chief executive officer|\bceo\b", re.IGNORECASE)
_PAST = re.compile(r"former|retired|emerit|previously|\buntil\b|\bserved\b", re.IGNORECASE)
_BIO_BOARDS = re.compile(
    r"other public (?:company )?(?:boards?|directorships?)\s*:\s*(.+)", re.IGNORECASE
)
_COLS = {
    "name": re.compile(r"\bname\b|nominee", re.IGNORECASE),
    "occupation": re.compile(r"occupation|position|title", re.IGNORECASE),
    "independent": re.compile(r"independen", re.IGNORECASE),
    "boards": re.compile(r"boards?|directorships?", re.IGNORECASE),
    "attendance": re.compile(r"attend", re.IGNORECASE),
}


class DirectorFacts(BaseModel):
    name: str
    attendance_pct: float | None = None  # 원문에 정확한 값이 있을 때만
    attendance_min_pct: float | None = None  # "at least 75%" 일괄 문장의 하한
    attendance_below_75: bool | None = None  # "except for ..." 대상
    attendance_note_doc_ids: list[str] = Field(default_factory=list)  # 예외 사정 각주
    outside_boards: int | None = None
    is_active_ceo: bool | None = None
    is_independent: bool | None = None
    source_doc_ids: list[str] = Field(default_factory=list)

    def cite(self, doc_id: str) -> None:
        if doc_id not in self.source_doc_ids:
            self.source_doc_ids.append(doc_id)

    def to_extracted_facts(self) -> dict[str, Any]:
        """AgendaItem.extracted_facts 형식 (tier_engine이 읽는 키). None은 넣지 않는다."""
        facts: dict[str, Any] = {"director_name": self.name}
        for key in (
            "attendance_pct",
            "attendance_min_pct",
            "attendance_below_75",
            "outside_boards",
            "is_active_ceo",
        ):
            if getattr(self, key) is not None:
                facts[key] = getattr(self, key)
        if self.attendance_note_doc_ids:
            facts["attendance_note_doc_ids"] = list(self.attendance_note_doc_ids)
        facts["director_source_doc_ids"] = list(self.source_doc_ids)
        return facts


class DirectorExtraction(BaseModel):
    directors: list[DirectorFacts] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def find(self, name: str) -> DirectorFacts | None:
        idx, _ = match_name(name, [d.name for d in self.directors])
        return None if idx is None else self.directors[idx]


# --- 이름 ---------------------------------------------------------------------


def _tokens(name: str) -> tuple[str, ...]:
    name = re.sub(rf"^{_HONOR}\s*", "", name.strip())
    words = re.sub(r"[^\w\s'\-]", " ", name.lower()).split()
    return tuple(w for w in words if w not in _SUFFIX and len(w) > 1)


def match_name(query: str, names: list[str]) -> tuple[int | None, str | None]:
    """전체 이름(이니셜·존칭·Jr. 무시) → 유일한 성 순으로 맞춘다. 실패하면 (None, 경고)."""
    q = _tokens(query)
    if not q:
        return None, f"이름 매칭 실패: '{query}'"
    cands = [_tokens(n) for n in names]
    full = [i for i, c in enumerate(cands) if c == q]
    if len(full) == 1:
        return full[0], None
    last = [i for i, c in enumerate(cands) if c and c[-1] == q[-1]]
    if len(q) > 1:
        last = [i for i in last if cands[i][0] == q[0]]
    if len(last) == 1:
        return last[0], None
    why = "같은 성 여러 명" if len(last) > 1 else "후보 없음"
    return None, f"이름 매칭 실패({why}): '{query}'"


def _clean_name(cell: str) -> str:
    return re.sub(r"\(\d{1,2}\)|[*†‡§]", "", cell).strip()


# --- 추출 ---------------------------------------------------------------------


def _is_boundary(sec: Section) -> bool:
    return sec.key.startswith("PROP-") or re.sub(r"-\d+$", "", sec.key) in _CANON


def _director_region(parsed: ParsedDef14A) -> list[Section]:
    out: list[Section] = []
    inside = False
    for sec in parsed.sections:
        starts = sec.key.startswith("DIRECTOR-NOMINEES") or (
            sec.key.startswith("PROP-") and _ELECT.search(sec.heading)
        )
        if starts:
            inside = True
            out.append(sec)
        elif _is_boundary(sec):
            inside = False
        elif inside:
            out.append(sec)
    return out


def _columns(header: list[str]) -> dict[str, int]:
    cols: dict[str, int] = {}
    for i, cell in enumerate(header):
        for key, pat in _COLS.items():
            if key not in cols and pat.search(cell):
                cols[key] = i
                break
    return cols


def _ceo_flag(text: str) -> bool | None:
    hits = [s for s in _SENT.split(text) if _CEO.search(s)]
    if not hits:
        return None
    return any(not _PAST.search(s) for s in hits)


class _Builder:
    def __init__(self) -> None:
        self.out = DirectorExtraction()

    def get(self, name: str, *, create: bool = False) -> DirectorFacts | None:
        idx, warn = match_name(name, [d.name for d in self.out.directors])
        if idx is not None:
            return self.out.directors[idx]
        if create:
            self.out.directors.append(DirectorFacts(name=name))
            return self.out.directors[-1]
        if warn and warn not in self.out.warnings:
            self.out.warnings.append(warn)
        return None

    def mentions(self, text: str) -> list[DirectorFacts]:
        found: list[DirectorFacts] = []
        for d in self.out.directors:
            if d.name in text and d not in found:
                found.append(d)
        for m in _MENTION.finditer(text):
            d = self.get(m.group(1))
            if d is not None and d not in found:
                found.append(d)
        return found

    def set_pct(self, d: DirectorFacts, pct: float, doc_id: str) -> None:
        if d.attendance_pct is None:
            d.attendance_pct = pct
            d.cite(doc_id)
        elif d.attendance_pct != pct:
            self.out.warnings.append(
                f"{d.name} 출석률 원문 불일치: {d.attendance_pct}% vs {pct}% ({doc_id})"
            )

    def table(self, t: ParsedTable) -> None:
        if not t.rows:
            return
        cols = _columns(t.rows[0])
        if "name" not in cols or len(cols) < 2:
            return
        for r, row in enumerate(t.rows[1:], 1):
            vals = {k: row[i] for k, i in cols.items() if i < len(row)}
            name = _clean_name(vals.get("name", ""))
            if not name:
                continue
            d = self.get(name, create=True)
            d.cite(t.doc_id)
            if (n := parse_number(vals.get("boards", ""))) is not None:
                d.outside_boards = int(n)
            elif vals.get("boards", "").strip().lower() == "none":
                d.outside_boards = 0
            if (pct := parse_number(vals.get("attendance", ""))) is not None:
                self.set_pct(d, pct, t.doc_id)
            if "occupation" in cols:
                d.is_active_ceo = bool(_ceo_flag(vals.get("occupation", "")))
            ind = vals.get("independent", "").strip().lower()
            if ind:
                d.is_independent = ind.startswith(("y", "✓", "x", "independent"))
            for ref in t.footnote_refs:
                if ref.row == r and ref.col == cols.get("attendance"):
                    d.attendance_note_doc_ids.append(ref.footnote_doc_id)

    def bio(self, sec: Section) -> None:
        d = self.get(sec.heading, create=True)
        d.cite(sec.doc_id)
        if d.is_active_ceo is None:
            d.is_active_ceo = _ceo_flag(sec.text)
        m = _BIO_BOARDS.search(sec.text)
        if m:
            items = m.group(1).split("\n")[0].strip().rstrip(".")
            sep = ";" if ";" in items else ","
            n = 0 if items.lower() == "none" else len([x for x in items.split(sep) if x.strip()])
            if d.outside_boards is None:
                d.outside_boards = n
            elif d.outside_boards != n:
                self.out.warnings.append(
                    f"{d.name} 겸직 수 불일치: 표 {d.outside_boards} vs 바이오 {n}"
                )

    def meetings(self, parsed: ParsedDef14A, sec: Section) -> None:
        sentences = [s for line in sec.text.split("\n") for s in _split(line)]
        for s in sentences:
            if _BLANKET.search(s):
                m = _EXCEPT.search(s)
                excepted = self.mentions(m.group(1)) if m else []
                for d in self.out.directors:
                    d.cite(sec.doc_id)
                    if d in excepted:
                        d.attendance_below_75 = True
                    elif d.attendance_pct is None:
                        d.attendance_min_pct = 75.0
                continue
            if "attend" not in s.lower():
                continue
            who, pcts = self.mentions(s), _PCT.findall(s)
            if len(who) == 1 and len(pcts) == 1:
                self.set_pct(who[0], float(pcts[0]), sec.doc_id)
        for fn in parsed.footnotes:
            if fn.owner_doc_id == sec.doc_id:
                for d in self.mentions(fn.text):
                    if fn.doc_id not in d.attendance_note_doc_ids:
                        d.attendance_note_doc_ids.append(fn.doc_id)


def _split(text: str) -> list[str]:
    return [p for s in _SENT.split(text) for p in _SENT_FN.split(s) if p.strip()]


def extract_directors(parsed: ParsedDef14A) -> DirectorExtraction:
    """DEF 14A 파싱 결과 → 이사별 출석률·겸직 수·현직 CEO 여부 (원문 doc_id 포함)."""
    b = _Builder()
    region = _director_region(parsed)
    for sec in region:
        for t in parsed.tables:
            if t.section_doc_id == sec.doc_id:
                b.table(t)
    for sec in region:
        if not sec.key.startswith(("PROP-", "DIRECTOR-NOMINEES")) and _PERSON.match(sec.heading):
            b.bio(sec)
    if not b.out.directors:
        b.out.warnings.append("이사 후보 표·바이오를 찾지 못함")
        return b.out
    for sec in parsed.sections:
        if sec.key.startswith("BOARD-MEETINGS"):
            b.meetings(parsed, sec)
    return b.out
