"""이사 겸직·출석 추출 (Block 3 · 이슈 #14).

`parse_def14a` 결과(섹션·표·각주)에서 이사별 독립성·다른 상장사 이사직·위원회·출석을 뽑는다.
- 로스터: 이사 선임 섹션(DIRECTOR-NOMINEES, 'director'가 든 PROP-n)의 이름 열 표. 없으면 이사 열이 있는 첫 표.
- 표 열(Independent / Other Public Company Boards / Committees / 위원회 매트릭스 / Attendance),
  바이오(이름 헤딩 섹션 또는 이름으로 시작하는 줄의 'Other Public Company Boards:' 등 라벨)는 빈 값만 채운다.
- 출석: "All directors attended at least 75%" 일괄 문장(예외 이름 제외) → 이름이 든 문장의 수치·"fewer than 75%".
값마다 원문 위치(doc_id·section)를 `sources`에 남기고, 원문에 없는 값은 None. 로스터와 안 맞는 이름은 경고만.
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, ParsedTable, parse_number

_NAME_HDR = re.compile(r"^(?:name|director|nominee)s?\b", re.IGNORECASE)
_COMMITTEE = re.compile(
    r"audit|compensation|remuneration|nominating|governance|risk|finance|executive|"
    r"technology|sustainability|human capital|talent",
    re.IGNORECASE,
)
_NOT_COMMITTEE = re.compile(r"other|total|fees|awards|paid|earned|\$", re.IGNORECASE)
_COMP = re.compile(r"compensation|remuneration", re.IGNORECASE)
_DASH = {"-", "—", "–", "none", "n/a", "0"}
_YES = {"yes", "y", "x", "✓", "✔", "•", "independent"}
_TITLE = re.compile(r"^(?:mr|ms|mrs|dr|director)\.?\s+", re.IGNORECASE)
_SUFFIX = re.compile(r",?\s+(?:jr|sr|ii|iii|iv)\.?$", re.IGNORECASE)
_CO_SUFFIX = re.compile(r"^(?:inc|corp|co|ltd|llc|plc|l\.?p|n\.?v|s\.?a|ag|se)\.?$", re.IGNORECASE)
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_ALL_DIRS = re.compile(
    r"\b(?:each|all|every)\b(?:\s+of\s+(?:our|the))?(?:\s+\w+)?\s+directors?\b", re.IGNORECASE
)
_GE75 = re.compile(
    r"(?:at least|more than|over|in excess of)\s+75\s*%|75\s*%\s+or\s+more|attended all\b",
    re.IGNORECASE,
)
_BELOW = re.compile(r"\b(?:fewer|less)\s+than\s+75\s*%", re.IGNORECASE)
_NOT_PERSON = re.compile(
    r"\b(?:total|group|all directors|subtotal|number|meetings?|committees?|class|nominees?|"
    r"directors?|average|members?|statistics|background)\b|\d|•",
    re.IGNORECASE,
)
# 이름 칸 뒤에 붙은 직함("Reid G. Hoffman Partner, Greylock")을 자르는 첫 단어
_TITLE_WORDS = set(
    "Former Retired Chairman Chairwoman Chair Chairperson Chief CEO CFO COO CTO President Vice "
    "Executive Senior EVP SVP Founder Co-Founder Cofounder Partner Managing Lead Independent "
    "Director General Principal Professor Owner Head Interim Non-Executive Presiding Board".split()
)
_INVISIBLE = "​﻿"
_MARKS = {"●", "○", "◆", "■", "✓", "✔", "x", "•", "yes", "y"}
_EXCEPT = re.compile(
    r"\b(?:except(?:\s+for)?|other than|with the exception of)\b(.*)", re.IGNORECASE | re.DOTALL
)
_PERSON = re.compile(r"\b(?:Mr|Ms|Mrs|Dr)\.\s+([A-Z][\w'-]+)|\bDirector\s+([A-Z][\w'-]+)")
_SENT = re.compile(r"(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bDr)(?<!\b[A-Z])\.\s+")
_BOARDS_LABEL = re.compile(
    r"other\s+(?:current\s+)?public(?:\s+company)?\s+(?:boards?|directorships?)\s*:\s*([^\n]+)",
    re.IGNORECASE,
)
_COMMITTEES_LABEL = re.compile(r"\bcommittees?(?:\s+memberships?)?\s*:\s*([^\n]+)", re.IGNORECASE)
_INDEP_LABEL = re.compile(r"\bindependent\s*:\s*(yes|no)\b", re.IGNORECASE)


class SourceRef(BaseModel):
    doc_id: str
    section: str


class DirectorRecord(BaseModel):
    name: str  # 원문 표기 (각주 마커·괄호 제거)
    is_independent: bool | None = None
    outside_boards: int | None = None  # 이 회사 외 현재 상장사 이사직 수
    outside_board_names: list[str] = Field(default_factory=list)
    committees: list[str] = Field(default_factory=list)
    committee_chairs: list[str] = Field(default_factory=list)
    attendance_pct: float | None = None
    attendance_below_75: bool | None = None  # 수치 없이 "at least 75%"/"fewer than 75%"만 있을 때
    sources: dict[str, SourceRef] = Field(default_factory=dict)  # 필드 이름 → 원문 위치

    def to_extracted_facts(self) -> dict[str, Any]:
        """AgendaItem.extracted_facts 형식 (L1-DIR-02·03 / L3-DIR-01·02 입력 키)."""
        facts: dict[str, Any] = {"director_name": self.name}
        for key in ("is_independent", "outside_boards", "attendance_pct", "attendance_below_75"):
            if getattr(self, key) is not None:
                facts[key] = getattr(self, key)
        if self.outside_board_names:
            facts["outside_board_names"] = list(self.outside_board_names)
        if "committees" in self.sources:
            facts["committees"] = list(self.committees)
            facts["committee_chairs"] = list(self.committee_chairs)
            facts["is_comp_committee_member"] = any(_COMP.search(c) for c in self.committees)
            facts["is_comp_committee_chair"] = any(_COMP.search(c) for c in self.committee_chairs)
        facts["fact_sources"] = {k: v.model_dump() for k, v in self.sources.items()}
        return facts


class DirectorExtraction(BaseModel):
    directors: list[DirectorRecord] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def get(self, name: str) -> DirectorRecord | None:
        return _match(self.directors, name)


# --- 이름 ---------------------------------------------------------------------


def _clean_name(text: str) -> str:
    t = re.sub(r"\(.*?\)|[*†‡§]|\(\d{1,2}\)?$", "", text.replace("​", "").replace("﻿", ""))
    t = re.sub(r"(?<=[a-z.])\d{1,2}$", "", re.sub(r"\s+", " ", t).strip(" ,"))  # 'Bezos1' 각주 숫자
    return t.strip(" ,")


def _trim_title(name: str) -> str:
    """이름 칸에 직함이 이어 붙어 있으면 직함 앞까지 ("Satya Nadella Chairman and CEO" → 이름)."""
    words = name.split()
    for i, w in enumerate(words[2:], 2):
        if w.strip(",.;:") in _TITLE_WORDS:
            return " ".join(words[:i]).strip(" ,")
    return name


def _parts(name: str) -> list[str]:
    t = _SUFFIX.sub("", _TITLE.sub("", _clean_name(name)))
    return re.sub(r"[^a-z\s-]", "", t.lower()).split()


def _surname(rec: DirectorRecord) -> str:
    p = _parts(rec.name)
    return p[-1] if p else ""


def _is_person_name(name: str) -> bool:
    """이사 행 이름: 두 단어 이상이고 'Total'·'All directors as a group' 같은 합계 행이 아닐 것."""
    return 2 <= len(_parts(name)) <= 6 and not _NOT_PERSON.search(name)


def _match(roster: list[DirectorRecord], name: str) -> DirectorRecord | None:
    """성+이름(가운데 이름 무시) 일치, 한 단어면 로스터 안에서 유일한 성."""
    p = _parts(name)
    if not p:
        return None
    if len(p) > 1:
        return next(
            (r for r in roster if _parts(r.name)[:1] == [p[0]] and _surname(r) == p[-1]), None
        )
    hits = [r for r in roster if _surname(r) == p[0]]
    return hits[0] if len(hits) == 1 else None


def _mentioned(roster: list[DirectorRecord], sentence: str) -> list[DirectorRecord]:
    out = []
    for r in roster:
        unique = sum(_surname(o) == _surname(r) for o in roster) == 1
        surname = _clean_name(_SUFFIX.sub("", r.name)).split()[-1]
        if r.name in sentence or (unique and re.search(rf"\b{re.escape(surname)}\b", sentence)):
            out.append(r)
    return out


# --- 값 -----------------------------------------------------------------------


def _set(
    rec: DirectorRecord, field: str, value: Any, src: SourceRef, override: bool = False
) -> None:
    if override or getattr(rec, field) in (None, []):
        setattr(rec, field, value)
        rec.sources[field] = src


def _set_boards(rec: DirectorRecord, text: str, src: SourceRef) -> None:
    t = _clean_name(text)
    if not t or rec.outside_boards is not None or t.lower() in _MARKS:
        return  # 표시 기호(●)만으로는 다른 상장사 이사직 수를 알 수 없다
    n = parse_number(t)
    if t.lower() in _DASH:
        count, names = 0, []
    elif n is not None and n == int(n):
        count, names = int(n), []
    else:
        names = []
        for part in t.split(";") if ";" in t else t.split(","):
            part = part.strip()
            if names and _CO_SUFFIX.match(part):
                names[-1] += ", " + part
            elif part:
                names.append(part)
        count = len(names)
    _set(rec, "outside_boards", count, src)
    _set(rec, "outside_board_names", names, src)


def _add_committee(rec: DirectorRecord, name: str, chair: bool, src: SourceRef) -> None:
    if name not in rec.committees:
        rec.committees.append(name)
    if chair and name not in rec.committee_chairs:
        rec.committee_chairs.append(name)
    rec.sources.setdefault("committees", src)


def _committee_name(text: str) -> str:
    t = re.sub(
        r"\(.*?\)|\bchair(?:man|person)?\b|\bcommittee\b|[*†‡§]", "", text, flags=re.IGNORECASE
    )
    return re.sub(r"\s+", " ", t).strip(" -–—")


def _set_committees(rec: DirectorRecord, text: str, src: SourceRef) -> None:
    if not text.strip():
        return
    rec.sources.setdefault("committees", src)
    for part in re.split(r"[;,\n]", text):
        name = _committee_name(part)
        if name and name.lower() not in _DASH:
            _add_committee(rec, name, bool(re.search(r"\bchair", part, re.IGNORECASE)), src)


def _set_pct(rec: DirectorRecord, pct: float, src: SourceRef) -> None:
    _set(rec, "attendance_pct", pct, src, override=True)
    _set(rec, "attendance_below_75", pct < 75.0, src, override=True)


# --- 표·바이오·출석 문장 ------------------------------------------------------


def _columns(header: list[str], committee_ctx: bool = False) -> dict[int, str]:
    cols: dict[int, str] = {}
    for j, h in enumerate(header):
        if re.search(r"independen", h, re.IGNORECASE):
            cols[j] = "indep"
        elif re.search(
            r"public|other\s+(?:current\s+)?boards?|outside\s+boards?|directorships", h, re.IGNORECASE
        ):  # 'Board of Directors' 열(이 회사 이사회 구성원 표시)은 다른 상장사 이사직이 아니다
            cols[j] = "boards"
        elif re.search(r"attend", h, re.IGNORECASE):
            cols[j] = "attendance"
        elif re.fullmatch(r"committees?(?:\s+memberships?)?", h.strip(), re.IGNORECASE):
            cols[j] = "committees"
        elif (
            _COMMITTEE.search(h)
            and not _NOT_COMMITTEE.search(h)
            and len(h.split()) <= 6
            and (committee_ctx or re.search(r"committee", h, re.IGNORECASE))
        ):  # 기술·경력 매트릭스("Auditing or Accounting")를 위원회로 읽지 않게 'Committee' 문맥 필요
            cols[j] = "matrix:" + _committee_name(h)
    return cols


def _name_table(t: ParsedTable) -> tuple[int, int] | None:
    for i, row in enumerate(t.rows[:3]):
        for j, cell in enumerate(row):
            if _NAME_HDR.match(cell.strip(" " + _INVISIBLE)):
                return i, j
    return None


def _read_table(
    t: ParsedTable, roster: list[DirectorRecord], build: bool, warns: list[str]
) -> None:
    pos = _name_table(t)
    if pos is None:
        return
    hi, nj = pos
    rows = [[c.strip(_INVISIBLE) for c in r] for r in t.rows]  # 폭 없는 공백만 든 칸 = 빈 칸
    ctx = bool(re.search(r"committee", t.section + " ".join(rows[hi]), re.IGNORECASE))
    cols = _columns(rows[hi], ctx)
    if not cols and not build:
        return
    src = SourceRef(doc_id=t.doc_id, section=t.section)
    body = [
        r for r in rows[hi + 1 :] if nj < len(r) and _is_person_name(_trim_title(_clean_name(r[nj])))
    ]
    marked = {
        j for j, k in cols.items() if k == "indep" for r in body if j < len(r) and r[j].strip()
    }
    for row in body:
        name = _trim_title(_clean_name(row[nj]))
        rec = _match(roster, name)
        if rec is None:
            if not build:
                warns.append(f"이사 이름 매칭 실패: '{name}' ({t.doc_id}) — 값 미배정")
                continue
            rec = DirectorRecord(name=name)
            roster.append(rec)
            rec.sources["name"] = src
        for j, kind in cols.items():
            v = row[j].strip() if j < len(row) else ""
            if kind == "indep":
                low = v.lower()
                val = (
                    True if low in _YES else False if (low in {"no", "n"} or j in marked) else None
                )
                if val is not None:
                    _set(rec, "is_independent", val, src)
            elif kind == "boards":
                _set_boards(rec, v, src)
            elif kind == "attendance" and (n := parse_number(v)) is not None:
                _set_pct(rec, n, src)
            elif kind == "committees":
                _set_committees(rec, v, src)
            elif v and v.lower() not in _DASH:
                _add_committee(
                    rec, kind[7:], v.lower() == "c" or v.lower().startswith("chair"), src
                )


def _transposed_names(t: ParsedTable) -> list[str]:
    """첫 두 행 중 셋 이상 칸이 사람 이름인 행(첫 칸은 'Skills' 같은 라벨) → 이름들. 아니면 []."""
    ctx = re.compile(r"skill|experience|qualif|director|nominee|board", re.IGNORECASE)
    for row in t.rows[:2]:
        cells = [_trim_title(_clean_name(c)) for c in row]
        cells = [c for c in cells if c]
        names = [c for c in cells[1:] if _is_person_name(c) and len(c.split()) <= 4]
        if len(names) >= 3 and len(names) == len(cells) - 1 and ctx.search(cells[0] + t.section):
            return list(dict.fromkeys(names))
    return []


def _read_bio(rec: DirectorRecord, text: str, src: SourceRef) -> None:
    if m := _BOARDS_LABEL.search(text):
        _set_boards(rec, m.group(1), src)
    if (m := _COMMITTEES_LABEL.search(text)) and "committees" not in rec.sources:
        _set_committees(rec, m.group(1), src)
    if m := _INDEP_LABEL.search(text):
        _set(rec, "is_independent", m.group(1).lower() == "yes", src)


def _read_attendance(
    texts: list[tuple[str, SourceRef]], roster: list[DirectorRecord], warns: list[str]
) -> None:
    sents = [
        (s, src)
        for text, src in texts
        for s in _SENT.split(text)
        if re.search(r"attend", s, re.IGNORECASE)
    ]
    surnames = {_surname(r) for r in roster}
    for s, src in sents:  # 1단계: 일괄 문장 (예외로 이름이 나온 이사는 75% 미만)
        if _ALL_DIRS.search(s) and _GE75.search(s):
            exc = _EXCEPT.search(s)
            excepted = _mentioned(roster, exc.group(1)) if exc else []
            ambiguous: set[str] = set()  # 성이 같은 이사가 여럿 → 그 후보들은 값 미배정
            unknown = False  # 로스터에 없는 예외 이름 → 일괄 값 전체 미배정
            for m in _PERSON.finditer(exc.group(1) if exc else ""):
                who = (m.group(1) or m.group(2)).lower()
                if any(_surname(r) == who for r in excepted):
                    continue
                hits = sum(_surname(r) == who for r in roster)
                warns.append(f"출석 예외 이름 매칭 실패: '{who}' ({src.doc_id}) — 해당 값 미배정")
                if hits > 1:
                    ambiguous.add(who)
                else:
                    unknown = True
            if exc and not excepted and not ambiguous:
                unknown = True
                if not _PERSON.search(exc.group(1)):
                    warns.append(f"출석 예외 대상을 식별하지 못함 ({src.doc_id}): {s[:80]}")
            if unknown:
                continue
            for rec in roster:
                if _surname(rec) in ambiguous:
                    continue
                below = rec in excepted
                _set(rec, "attendance_below_75", below, src, override=below)
    for s, src in sents:  # 2단계: 이름이 든 문장 (일괄 문장보다 우선)
        if _ALL_DIRS.search(s) and _GE75.search(s):
            continue
        for m in _PERSON.finditer(s):
            who = m.group(1) or m.group(2)
            if who.lower() not in surnames:
                warns.append(f"출석 문장 이름 매칭 실패: '{who}' ({src.doc_id}) — 값 미배정")
        names = _mentioned(roster, s)
        # 75% 기준 문구('fewer than 75%'·'at least 75%')의 75는 출석 수치가 아니다
        pcts = [float(p) for p in _PCT.findall(_GE75.sub(" ", _BELOW.sub(" ", s)))]
        if not names:
            continue
        if len(names) == 1 and len(pcts) == 1:  # 수치가 'fewer than 75%' 플래그보다 우선
            _set_pct(names[0], pcts[0], src)
        elif pcts:
            warns.append(f"출석 수치와 이사를 1:1로 잇지 못함 ({src.doc_id}): {s[:80]}")
        elif _BELOW.search(s):
            for rec in names:
                _set(rec, "attendance_below_75", True, src, override=True)


def extract_directors(parsed: ParsedDef14A) -> DirectorExtraction:
    """이사별 독립성·겸직·위원회·출석 + 값마다 doc_id·section. 로스터 밖 이름은 경고."""
    sections = {s.doc_id: s for s in parsed.sections}

    def is_director_sec(doc_id: str) -> bool:
        s = sections.get(doc_id)
        return bool(s) and (
            s.key.startswith("DIRECTOR-NOMINEES")
            or (s.key.startswith("PROP-") and "director" in s.heading.lower())
        )

    roster: list[DirectorRecord] = []
    warns: list[str] = []
    named = [t for t in parsed.tables if _name_table(t)]
    first = [t for t in named if is_director_sec(t.section_doc_id)]
    for t in first:
        _read_table(t, roster, True, warns)
    if not roster:
        # 이사 선임 섹션 표에서 이사를 못 찾으면 이사 열(독립성·겸직·위원회·출석)이 있는 표를 차례로
        # (SCT 등 임원 표 제외). 이사가 나온 첫 표만 로스터로 쓴다.
        first = []
        for t in named:
            if _columns(t.rows[_name_table(t)[0]]):
                _read_table(t, roster, True, warns)
                if roster:
                    first = [t]
                    break
    if not roster:
        first = []
        for t in parsed.tables:  # 이름이 머리행에 가로로 놓인 기술·경력 매트릭스
            if names := _transposed_names(t):
                src = SourceRef(doc_id=t.doc_id, section=t.section)
                roster += [DirectorRecord(name=n, sources={"name": src}) for n in names]
                first = [t]
                break
    for t in named:
        if t not in first:
            _read_table(t, roster, False, warns)

    for s in parsed.sections:
        src = SourceRef(doc_id=s.doc_id, section=s.name)
        if len(s.heading) <= 60 and (rec := _match(roster, s.heading)):
            _read_bio(rec, s.text, src)
        elif is_director_sec(s.doc_id):
            for line in s.text.split("\n"):
                if rec := next((r for r in roster if line.startswith(r.name)), None):
                    _read_bio(rec, line, src)

    texts = [(s.text, SourceRef(doc_id=s.doc_id, section=s.name)) for s in parsed.sections]
    texts += [(f.text, SourceRef(doc_id=f.doc_id, section=f.section)) for f in parsed.footnotes]
    _read_attendance(texts, roster, warns)
    if not roster:
        warns.append("이사 로스터 표(Name/Director/Nominee 열)를 찾지 못함")
    return DirectorExtraction(directors=roster, warnings=warns)
