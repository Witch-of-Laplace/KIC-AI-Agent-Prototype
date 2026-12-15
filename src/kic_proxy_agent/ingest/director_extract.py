"""이사 겸직·출석 추출 (Block 3 · 이슈 #14).

`parse_def14a` 결과(섹션·표·각주)에서 이사별 독립성·다른 상장사 이사직·위원회·출석을 뽑는다.
- 로스터: 이사 선임 섹션(DIRECTOR-NOMINEES, 'director'가 든 PROP-n)의 이름 열 표(이사 보수 표 제외).
  없으면 이사 열이 있는 첫 표(+같은 머리행의 다음 쪽 표) → 가로 이름 매트릭스 → 원문 위임장 후보 칸.
- 표 열(Independent / Other Public Company Boards / Committees / 위원회 매트릭스 / Attendance),
  바이오(이름 헤딩 섹션 또는 이름으로 시작하는 줄의 'Other Public Company Boards:' 등 라벨)는 빈 값만 채운다.
- 출석: "All directors attended at least 75%" 일괄 문장(예외 이름 제외) → 이름이 든 문장의 수치·"fewer than 75%".
값마다 원문 위치(doc_id·section)를 `sources`에 남기고, 원문에 없는 값은 None. 로스터와 안 맞는 이름은 경고만.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, Field

from kic_proxy_agent.ingest.def14a_parser import ImageRef, ParsedDef14A, ParsedTable, parse_number

if TYPE_CHECKING:
    from kic_proxy_agent.ingest.comp_extract import CompExtraction

_NAME_HDR = re.compile(
    r"^(?:name|director|nominee|board\s+member)s?\b|^board\s+of\s+directors\W*$", re.IGNORECASE
)
_COMMITTEE = re.compile(
    r"audit|compensation|remuneration|nominating|governance|risk|finance|executive|"
    r"technology|sustainability|human capital|talent|public policy|environmental|science|"
    r"ethics|compliance|regulatory|cyber|safety|innovation|independence",
    re.IGNORECASE,
)
# 다른 상장사 이사직 열 머리 ("Other Public Boards", "Public Company Directorships", "Outside Boards").
# "closing market price … public" 같은 SCT·보상 표 머리는 아니다.
_BOARDS_HDR = re.compile(
    r"\b(?:public|other|outside)\b.{0,30}\b(?:boards?|directorships?)\b|^directorships?$",
    re.IGNORECASE,
)
# 위임장(proxy card)의 후보 목록 칸 "1a. Marc N. Casper"
_CARD = re.compile(r"^\s*1\s*([a-z])[.)]?\s+([A-Z][A-Za-z.'’\- ]{3,40})$")
_NOT_COMMITTEE = re.compile(r"other|total|fees|awards|paid|earned|\$", re.IGNORECASE)
_COMP = re.compile(r"compensation|remuneration", re.IGNORECASE)
_DASH = {"-", "—", "–", "none", "n/a", "0"}
_YES = {"yes", "y", "x", "✓", "✔", "•", "ü", "independent"}
_TITLE = re.compile(r"^(?:mr|ms|mrs|dr|director)\.?\s+", re.IGNORECASE)
_SUFFIX = re.compile(r",?\s+(?:jr|sr|ii|iii|iv)\.?$", re.IGNORECASE)
_CO_SUFFIX = re.compile(r"^(?:inc|corp|co|ltd|llc|plc|l\.?p|n\.?v|s\.?a|ag|se)\.?$", re.IGNORECASE)
_CO_WORD = (
    r"(?:inc|corp|corporation|co|company|incorporated|ltd|limited|llc|plc|l\.?p|n\.?v|s\.?a|ag|se)"
)
_ONE_CO = re.compile(rf"^(?:(?!\b{_CO_WORD}\b\.?\s).)*\b{_CO_WORD}\.?$", re.IGNORECASE)
_PCT = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")
_ALL_DIRS = re.compile(
    r"\b(?:each|all|every)\b(?:\s+of\s+(?:our|the))?(?:\s+\w+)?\s+directors?\b", re.IGNORECASE
)
_GE75 = re.compile(
    r"(?:at least|more than|over|in excess of)\s+75\s*(?:%|percent)|75\s*(?:%|percent)\s+or\s+more|"
    r"attended all\b",
    re.IGNORECASE,
)
_BELOW = re.compile(r"\b(?:fewer|less)\s+than\s+75\s*(?:%|percent)", re.IGNORECASE)
# "Each member of the Board …", "Each Board member attended 75% or more"
_ALL_MEMBERS = re.compile(
    r"\b(?:each|all|every)\s+(?:board\s+members?|members?\s+of\s+(?:the|our)\s+board)\b",
    re.IGNORECASE,
)
# "No director attended fewer than 75% …" (예외는 except·with the exception of로)
_NO_BELOW = re.compile(
    r"\bno\s+(?:\w+\s+)?(?:director|board\s+member|member\s+of\s+(?:the|our)\s+board)\b"
    r"[^.]{0,40}?\b(?:fewer|less)\s+than\s+75\s*(?:%|percent)",
    re.IGNORECASE,
)


def _blanket(s: str) -> bool:
    """이사 전원 출석 일괄 문장 (75% 이상)."""
    return bool(
        ((_ALL_DIRS.search(s) or _ALL_MEMBERS.search(s)) and _GE75.search(s)) or _NO_BELOW.search(s)
    )


_NOT_PERSON = re.compile(
    r"\b(?:total|group|all directors|subtotal|number|meetings?|committees?|class|nominees?|"
    r"directors?|average|members?|statistics|background)\b|\d|•",
    re.IGNORECASE,
)
# 이름 칸 뒤에 붙은 직함("Reid G. Hoffman Partner, Greylock")을 자르는 첫 단어
_TITLES = (
    "Former Retired Chairman Chairwoman Chair Chairperson Chief CEO CFO COO CTO "
    "President Vice Executive Senior EVP SVP Founder Co-Founder Cofounder Partner "
    "Managing Lead Independent Director General Principal Professor Owner Head Interim "
    "Non-Executive Presiding Board Group"
)
_TITLE_WORDS = set(_TITLES.split())
_INVISIBLE = "\u200b﻿"
_MARKS = {"●", "○", "◆", "■", "✓", "✔", "x", "•", "yes", "y"}
_EXCEPT = re.compile(
    r"\b(?:except(?:\s+for)?|other than|with the exception of)\b(.*)", re.IGNORECASE | re.DOTALL
)
_INDEP_DET = re.compile(r"\bdetermin(?:ed|es)\b", re.IGNORECASE)
# "… are independent", "is “independent”", "qualify as independent directors" (Lead Independent Director 아님)
_INDEP_IS = re.compile(
    r"\b(?:are|is|be|were|was|qualif(?:y|ies)\s+as)\b[^.;]{0,80}?(?<!lead )[“\"']?independent\b",
    re.IGNORECASE,
)
_INDEP_SKIP = re.compile(
    r"non-?\s?employee|non-?\s?management|committee members|members of (?:the|our|its) (?!board\b)|"
    r"\bnot\b[^.]{0,30}\bindependent|\bnone of\b|independent judgment|would be independent",
    re.IGNORECASE,
)
_NEW_NOMINEE = re.compile(
    r"\bnew(?:ly)?\s+(?:director\s+)?nomin(?:ee|ated)\b|\bnot\s+currently\s+serv\w*|"
    r"\bfirst\s+time\b[^.]{0,40}\b(?:election|nominat\w*|stand\w*)",
    re.IGNORECASE,
)
_ALL_DIRS_INDEP = re.compile(
    r"\b(?:all|each)\b(?:\s+of)?(?:\s+(?:the|our|its))?(?:\s+other)?(?:\s+current)?\s+"
    r"(?:directors|director\s+nominees|board\s+members|"
    r"members\s+of\s+(?:the|our|its)\s+board|"
    r"members\s+and\s+(?:director\s+)?nominees)\b",
    re.IGNORECASE,
)
_IMG_NEG = re.compile(
    r"(?:^|[\s_/-])(?:cross|no|false|not[\s_-]?independent|unchecked)(?:\b|[._-])",
    re.IGNORECASE,
)
_IMG_POS = re.compile(
    r"(?:(?:^|[\s_/-])(?:yes|true|indep(?:endent)?)|check(?:mark)?|tick(?![a-z]))(?:\b|[._-])",
    re.IGNORECASE,
)
_IMG_CHAIR = re.compile(
    r"(?:^|[\s_/-])(?:committee[\s_-]*)?(?:co-?)?chair(?:man|person)?(?:\b|[._-])",
    re.IGNORECASE,
)
_LEGEND_ROLE = re.compile(r"\b(?:co-?chair|chair(?:man|person)?|member)\b", re.IGNORECASE)
_COMM_ALL_INDEP = re.compile(
    r"\b(?:each|all)\s+(?:member|members)\s+of\s+(?:the|our)\s+([^.;]{0,140}?)\b"
    r"(?:is|are)\s+[“\"']?independent\b|"
    r"\b(?:each|all)\s+of\s+(?:the|our)(?:\s+standing(?:\s+board)?)?\s+committees?\s+"
    r"(?:consists?|are\s+composed|is\s+composed)\s+solely\s+of\s+independent\b",
    re.IGNORECASE,
)
_PERSON = re.compile(r"\b(?:Mr|Ms|Mrs|Dr)\.\s+([A-Z][\w'-]+)|\bDirector\s+([A-Z][\w'-]+)")
_SENT = re.compile(
    r"(?<!\bMr)(?<!\bMs)(?<!\bMrs)(?<!\bDr)(?<!\bGen)(?<!\bAdm)(?<!\bMmes)(?<!\bMessrs)(?<!\b[A-Z])"
    r"\.\s+(?![(a-z])"  # 'Inc. (Dragonfly), the Board …'은 문장 끝이 아니다
)
# 콜론, 또는 'Current' 라벨 바로 뒤 '•' 목록 ("Other Current Public Company Directorships •Duke …").
# 'Other Public Company Boards •A (since 2025) •B (2003 to 2016)'(WDAY)는 지난 이사직이 섞여 안 읽는다.
_BOARDS_LABEL = re.compile(
    r"other\s+(?:(?:current\s+)?public(?:\s+company)?\s+(?:boards?|directorships?)\s*:|"
    r"current\s+public(?:\s+company)?\s+(?:boards?|directorships?)\s*(?=[•●▪]))\s*([^\n]+)",
    re.IGNORECASE,
)
_COMMITTEES_LABEL = re.compile(r"\bcommittees?(?:\s+memberships?)?\s*:\s*([^\n]+)", re.IGNORECASE)
_INDEP_LABEL = re.compile(r"\bindependent\s*:\s*(yes|no)\b", re.IGNORECASE)
# 콜론 없는 다음 라벨 ("… Prior Public Company Directorships •…", "Other Leadership Service")
_LABEL_STOP = re.compile(
    r"\s+(?:(?:Prior|Former|Previous\w*|Past)\s+(?:Public\s+)?(?:Company\s+)?(?:Boards?|Directorships?)"
    r"|Within\s+(?:the\s+)?(?:Last|Past)|Other\s+Leadership|Qualifications|Key\s+Experience|Education)"
    r"\b.*",
    re.DOTALL,
)
# 한 칸짜리 라벨 행 (값은 다음 '•' 행들, 또는 바로 다음 한 칸 행)
_LABEL_ROW = re.compile(
    r"other\s+current\s+public\s+company\s+(?:boards?|directorships?)|"
    r"(?:board\s+)?committees?(?:\s+memberships?)?",
    re.IGNORECASE,
)
_BULLET = {"•", "●", "▪", "◦"}
# 이름 칸의 독립성 ("Brad W. Buss Lead Independent Director", "Kenneth J. Bacon, Chair & Independent")
_NAME_INDEP = re.compile(r"\s*,?\s*(?:Chair\s*&\s*)?(?:Lead\s+)?Independent\b")
# 이름 칸 "… Director since 2008 Nominating Committee People and Compensation Committee (Chair)",
# "… Director Since | 2018 Committees Audit, Finance (Chair)". 칸 끝까지 위원회 이름만 있을 때
# ("Chair of the Finance Committee and Member of …" 같은 문장은 아니다)
_CNAME = r"(?!Committee\b)[A-Z][\w&/-]*(?:\s+(?:(?!Committee\b)[A-Z][\w&/-]*|and|&))*"
_SINCE_COMMITTEES = re.compile(
    rf"\bDirector\s+[Ss]ince\W+\d{{4}}\s+(?:Committees\s+({_CNAME}(?:\s*\(Chair\))?"
    rf"(?:,\s*{_CNAME}(?:\s*\(Chair\))?)*)|((?:{_CNAME}\s+Committee(?:\s*\(Chair\))?\s*)+))$"
)
# "Mr. Casper is not an independent director", "the Board determined he is not independent"
_NOT_INDEP = re.compile(r"\b(?:is|was)\s+not\s+(?:an?\s+)?[“\"]?independent\b", re.IGNORECASE)
# 겸직 항목 뒤 펀드 이사·수탁자 겸임 ("Franklin Resources, Inc., and director or trustee of certain
# funds registered as investment companies …", TMO) — 상장사 이사직이 아니다
_FUND_CLAUSE = re.compile(
    r",?\s+and\s+(?:a\s+)?(?:director|trustee)s?(?:\s+or\s+(?:director|trustee)s?)?\s+of\s+"
    r"(?:certain\s+)?(?:[\w-]+\s+){0,3}funds\b.*$",
    re.IGNORECASE | re.DOTALL,
)
# 위원회 약칭 정의 "Human Resources Committee (HRC)", "… Committee of the Board (the “ECC”)"
_ABBR = r"[A-Z][A-Z&]{1,6}"
_ABBR_DEF = re.compile(
    rf"((?:[A-Z][\w&’'-]*[ \xa0]+(?:(?:and|&|of)[ \xa0]+)?){{1,6}}?)Committee"
    rf"(?:[ \xa0]+of[ \xa0]+(?:the|our)[ \xa0]+Board)?[ \xa0]*\((?:the[ \xa0]+)?[“\"]?({_ABBR})[”\"]?\)"
)  # 한 줄 안에서만 (줄을 넘으면 앞 제목 'CEO Compensation Highlights'까지 이름이 된다)
# 'Compensation Committee Interlocks' 단락의 위원 문장: "members of the HRC", "the CC initially consisted of"
_INTERLOCK_X = rf"(?:{_ABBR}\b|(?:[A-Z][\w&-]*\s+){{1,5}}Committee\b)"
_INTERLOCK_MEMBERS = re.compile(
    rf"\bmembers?\s+of\s+(?:the|our)\s+({_INTERLOCK_X})|"
    rf"\b(?:the|our)\s+({_INTERLOCK_X})\s+(?:\w+\s+)?consisted\s+of\b"
)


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
    # 이름에 'Compensation'이 없지만 원문(약칭 정의·Compensation Committee Interlocks 단락)이
    # 보수위원회로 밝힌 위원회 (NVDA 'CC', WFC 'Human Resources', MRVL 'ECC')
    comp_committees: list[str] = Field(default_factory=list)
    # 보수위원회 보고서 서명("The Compensation Committee / Dion J. Weisler (Chair) …")에서 읽은 값.
    # 위원회 표가 그림이라 committees를 못 읽은 회사(TMO)용 (#144)
    comp_report_chair: bool = False
    # 위원회 표가 위원 표시 아이콘만 있고 위원장 구분이 없을 때 True (비위원만 False 확정, 위원은 추정 안 함)
    chairs_unknown: bool = False
    attendance_pct: float | None = None
    # 이 회사 현직 CEO: 보수 요약표 최근 연도의 CEO 행 (#150). 다른 회사 CEO는 읽지 않는다
    is_active_ceo: bool | None = None
    attendance_below_75: bool | None = None  # 수치 없이 "at least 75%"/"fewer than 75%"만 있을 때
    sources: dict[str, SourceRef] = Field(default_factory=dict)  # 필드 이름 → 원문 위치

    def to_extracted_facts(self) -> dict[str, Any]:
        """AgendaItem.extracted_facts 형식 (L1-DIR-02·03 / L3-DIR-01·02 입력 키)."""
        facts: dict[str, Any] = {"director_name": self.name}
        keys = ("is_independent", "outside_boards", "attendance_pct", "attendance_below_75")
        for key in (*keys, "is_active_ceo"):
            if getattr(self, key) is not None:
                facts[key] = getattr(self, key)
        if self.outside_board_names:
            facts["outside_board_names"] = list(self.outside_board_names)
        if "committees" in self.sources:
            facts["committees"] = list(self.committees)
            facts["committee_chairs"] = list(self.committee_chairs)
            comp = [c for c in self.committees if _COMP.search(c) or c in self.comp_committees]
            facts["is_comp_committee_member"] = bool(comp)
            if not self.chairs_unknown or not comp:
                facts["is_comp_committee_chair"] = any(c in comp for c in self.committee_chairs)
        if "comp_committee_report" in self.sources:  # 서명자는 보수위원 (#144)
            facts["is_comp_committee_member"] = True
            facts["is_comp_committee_chair"] = (
                bool(facts.get("is_comp_committee_chair")) or self.comp_report_chair
            )
        facts["fact_sources"] = {k: v.model_dump() for k, v in self.sources.items()}
        return facts


class DirectorExtraction(BaseModel):
    directors: list[DirectorRecord] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    def get(self, name: str) -> DirectorRecord | None:
        return _match(self.directors, name)


class DirectorImagePatch(BaseModel):
    """3단계(Vision 등) 이미지 폴백이 제안하는 이사별 결측 보완 패치."""

    director_name: str
    is_independent: bool | None = None
    committees: list[str] = Field(default_factory=list)
    committee_chairs: list[str] = Field(default_factory=list)
    image_src: str = ""
    owner_doc_id: str = ""


class DirectorImageFallback(Protocol):
    """1·2단계 결정론 추출 후에도 결측이 남은 이사에 대해 이미지 기반 보완을 제공하는 폴백."""

    def resolve(
        self,
        parsed: ParsedDef14A,
        unresolved: list[DirectorRecord],
        candidate_images: list[ImageRef],
    ) -> list[DirectorImagePatch]: ...


# --- 이름 ---------------------------------------------------------------------


def _clean_name(text: str) -> str:
    t = re.sub(r"\(.*?\)|[*†‡§]|\(\d{1,2}\)?$", "", text.replace("\u200b", "").replace("﻿", ""))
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


_CEO_TITLE = re.compile(r"\bchief executive officer\b|\bCEO\b", re.IGNORECASE)
_NOT_CURRENT = re.compile(r"\b(?:former|retired|interim|through|until)\b", re.IGNORECASE)
# 자회사·사업부 CEO("CEO of Example Bank", "CEO, Consumer Division"), Deputy CEO는 이 회사 CEO가 아니다
_NOT_COMPANY_CEO = re.compile(
    r"\bdeputy\b|(?:chief executive officer|\bCEO)\b,?\s*(?:of\b|[^,;]*\b(?:division|segment|unit)\b)",
    re.IGNORECASE,
)


def mark_active_ceo(ext: DirectorExtraction, comp: CompExtraction) -> None:
    """보수 요약표 최근 연도에 CEO로 실린 이사를 현직 CEO로 표시한다 (L3-DIR-02 겸직 2곳 기준, #150).

    'Former'·'Interim'·'until' 직함은 현직으로 보지 않는다. 이미 값이 있으면 덮지 않는다.
    """
    if not comp.rows or not comp.table_doc_id:
        return  # 원문 위치가 없으면 판정하지 않는다 (인용 없는 사실 금지)
    latest = max(r.year for r in comp.rows)
    for row in comp.rows:
        if (
            row.year != latest
            or not _CEO_TITLE.search(row.name)
            or _NOT_CURRENT.search(row.name)
            or _NOT_COMPANY_CEO.search(row.name)
        ):
            continue
        rec = _match(ext.directors, _trim_title(_clean_name(row.name)))
        if rec is not None and rec.is_active_ceo is None:
            rec.is_active_ceo = True
            rec.sources["is_active_ceo"] = SourceRef(doc_id=comp.table_doc_id, section=comp.section)


def mentioned(roster: list[DirectorRecord], text: str) -> list[DirectorRecord]:
    """문장에 나온 이사 (전체 이름, 또는 로스터 안에서 유일한 성)."""
    return _mentioned(roster, text)


def full_name_in(rec: DirectorRecord, text: str) -> bool:
    """이름(첫 단어)과 성이 가까이(가운데 이름·이니셜 허용) 함께 나오는가."""
    p = _parts(rec.name)
    if len(p) < 2:
        return False
    pat = rf"\b{re.escape(p[0])}\b[\w.'’\s-]{{0,25}}?\b{re.escape(p[-1])}\b"
    return rec.name in text or bool(re.search(pat, text, re.IGNORECASE))


# --- 값 -----------------------------------------------------------------------


def _set(
    rec: DirectorRecord, field: str, value: Any, src: SourceRef, override: bool = False
) -> None:
    if override or getattr(rec, field) in (None, []):
        setattr(rec, field, value)
        rec.sources[field] = src


def _split_by_mentions(blob: str, context: str) -> list[str] | None:
    """구분자가 사라진 회사 이름 덩어리("Honeywell International Royal Philips", AMZN)를 같은 바이오
    상자의 'director of <회사>' 언급으로 빈틈없이 나눌 수 있고 나누는 방법이 하나뿐이면 그 목록."""
    words = blob.split()

    def named(seg: str) -> bool:
        return bool(
            re.search(rf"\bdirector\s+of\s+(?:the\s+)?{re.escape(seg)}\b", context, re.IGNORECASE)
        )

    def splits(i: int) -> list[list[str]]:
        if i == len(words):
            return [[]]
        out: list[list[str]] = []
        for j in range(i + 1, len(words) + 1):
            if named(seg := " ".join(words[i:j])):
                out += [[seg, *rest] for rest in splits(j)]
        return out

    found = splits(0) if context else []
    return found[0] if len(found) == 1 and len(found[0]) >= 2 else None


def _set_boards(rec: DirectorRecord, text: str, src: SourceRef, context: str = "") -> None:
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
        for part in re.split(r"[;•●▪]", t) if re.search(r"[;•●▪]", t) else t.split(","):
            part = part.strip()
            if names and _CO_SUFFIX.match(part):
                names[-1] += ", " + part
            elif part:
                names.append(part)
        names = [n for n in (_FUND_CLAUSE.sub("", n).strip(" ,") for n in names) if n]
        if len(names) == 1 and not _ONE_CO.search(names[0]) and t[0] not in _BULLET:
            # 구분자 없는 한 덩어리("Honeywell International Royal Philips" = 2곳, 줄바꿈 소실)는
            # 회사 수를 알 수 없다 — 끝이 회사 접미사(Inc.·Corp.·Co.…) 하나일 때만 1곳,
            # 또는 같은 바이오 상자의 'director of …' 언급으로 하나로만 나뉠 때.
            # '•Public Storage'처럼 글머리표로 시작하는 항목 하나는 1곳 (WELL)
            if not (split := _split_by_mentions(names[0], context)):
                return
            names = split
        if any(len(n) > 80 or re.search(r"\d{4}\s*[–-]\s*\d{4}", n) for n in names):
            # 값 뒤에 바이오 문장이 이어 붙음("None Mr. King has served …"), 또는 끝난 이사직
            # ("Exelon Corporation …, 2018 – 2022")이 섞인 목록 — 현재 이사직 수를 모른다
            return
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


def _split_known(name: str, known: frozenset[str]) -> list[str] | None:
    """구분자가 사라져 붙은 위원회 이름("Leadership Development and Compensation Security")을
    원문의 위원회 이름 목록으로 빈틈없이 나눌 수 있으면 그 목록, 아니면 None."""
    low = name.lower()
    if low in known:
        return [name]
    for k in sorted(known, key=len, reverse=True):
        if low.startswith(k + " ") and (rest := _split_known(name[len(k) + 1 :], known)):
            return [name[: len(k)], *rest]
    return None


def _set_committees(
    rec: DirectorRecord, text: str, src: SourceRef, known: frozenset[str] = frozenset()
) -> None:
    """위원회 목록 값 → committees·committee_chairs. 원문 위원회 이름(known)을 알 때, 목록에 없는
    이름이 둘 이상의 위원회 이름을 품고 있는데 나눌 수 없으면 값 전체를 넣지 않는다(모름)."""
    if not text.strip():
        return
    out: list[tuple[str, bool]] = []
    # 괄호 위원장 표시 "(Chair)"·"(C)"는 바로 앞 위원회 이름에 붙는다 (줄바꿈이 사라진 칸에서도)
    marker = re.compile(r"(\((?:co-?)?chair\w*\)|\(c\))", re.IGNORECASE)
    for part in re.split(r"[;,\n•●▪]|(?<!\w)ü", text):  # 'ü'는 Wingdings 체크 표시
        pieces = marker.split(part)
        for i in range(0, len(pieces), 2):
            piece = pieces[i]
            name = _committee_name(piece)
            if not name or name.lower() in _DASH:
                continue
            # 괄호 표시가 뒤따르거나 "Chair" 낱말(Vice Chair 제외)이 있으면 위원장
            chair = i + 1 < len(pieces) or bool(
                re.search(r"(?<!vice )\bchair", piece, re.IGNORECASE)
            )
            names = _split_known(name, known) if known else [name]
            if names is None:
                if (
                    sum(1 for k in known if re.search(rf"\b{re.escape(k)}\b", name, re.IGNORECASE))
                    >= 2
                ):
                    return  # 붙어 버린 두 위원회를 나눌 수 없다 — 위원회·위원장을 모른다
                names = [name]
            out += [(n, chair and j == len(names) - 1) for j, n in enumerate(names)]
    if rec.chairs_unknown:
        rec.sources["committees"] = src
        rec.chairs_unknown = False
    else:
        rec.sources.setdefault("committees", src)
    for n, chair in out:
        _add_committee(rec, n, chair, src)


def _set_pct(rec: DirectorRecord, pct: float, src: SourceRef) -> None:
    _set(rec, "attendance_pct", pct, src, override=True)
    _set(rec, "attendance_below_75", pct < 75.0, src, override=True)


# --- 표·바이오·출석 문장 ------------------------------------------------------


def _columns(
    header: list[str], committee_ctx: bool = False, abbrs: frozenset[str] = frozenset()
) -> dict[int, str]:
    """머리행 → 열 종류. abbrs: 원문에 정의된 위원회 약칭(소문자) — 위원회 표의 'ECC' 열(MRVL)."""
    cols: dict[int, str] = {}
    for j, h in enumerate(header):
        if committee_ctx and h.strip().lower() in abbrs:
            cols[j] = "matrix:" + h.strip()
            continue
        if re.search(r"independen", h, re.IGNORECASE) and not (
            committee_ctx
            and re.fullmatch(r"independence(?:\s+committee)?", h.strip(), re.IGNORECASE)
        ):  # 위원회 표의 'Independence' 열은 독립성 위원회(Oracle)
            cols[j] = "indep"
        elif _BOARDS_HDR.search(h.strip()):
            # 'Board of Directors' 열(이 회사 이사회 구성원 표시)은 다른 상장사 이사직이 아니다
            cols[j] = "boards"
        elif re.search(r"attend", h, re.IGNORECASE):
            cols[j] = "attendance"
        elif re.fullmatch(
            r"(?:current\s+|board\s+)?committees?(?:\(s\))?(?:\s+memberships?)?",
            h.strip(),
            re.IGNORECASE,
        ):  # "Committee(s)" (Welltower)
            cols[j] = "committees"
        elif (
            _committee_name(h)
            and (
                (_COMMITTEE.search(h) or re.search(r"\bcommittee\b", h, re.IGNORECASE))
                and not _NOT_COMMITTEE.search(h)
                and len(h.split()) <= 6
                and (committee_ctx or re.search(r"committee", h, re.IGNORECASE))
            )
        ):  # 기술·경력 매트릭스("Auditing or Accounting")를 위원회로 읽지 않게 'Committee' 문맥 필요
            cols[j] = "matrix:" + _committee_name(h)
    return cols


def _name_table(t: ParsedTable) -> tuple[int, int] | None:
    for i, row in enumerate(t.rows[:3]):
        for j, cell in enumerate(row):
            if _NAME_HDR.match(cell.strip(" " + _INVISIBLE)):
                return i, j
    return None


def _pay_table(t: ParsedTable) -> bool:
    hdr = " ".join(t.rows[_name_table(t)[0]])
    return bool(re.search(r"fees|awards|\(\$\)|\btotal\b|salary", hdr, re.IGNORECASE))


def _row_name(row: list[str], nj: int) -> tuple[str, bool]:
    """행의 이사 이름과 열 정렬 여부. 이름 칸이 비고 바로 오른쪽 칸이 이름이면(머리행 colspan으로
    한 칸 밀린 행) 그 이름을 쓰되 정렬은 False — 이때 다른 열 값은 읽지 않는다."""
    cell = _trim_title(_clean_name(row[nj])) if nj < len(row) else ""
    if _is_person_name(cell):
        return cell, True
    if not cell and nj + 1 < len(row):
        nxt = _trim_title(_clean_name(row[nj + 1]))
        if _is_person_name(nxt):
            return nxt, False
    return "", False


def _table_img_legend(
    rows: list[list[str]], cell_imgs: dict[tuple[int, int], list[ImageRef]], hi: int, nj: int
) -> dict[str, str]:
    """표 안 범례 행(이사 행이 아닌 행)에서 이미지 src → 'chair'/'member' 매핑을 읽는다."""
    legend: dict[str, str] = {}
    for ri, row in enumerate(rows):
        if ri == hi or _row_name(row, nj)[0]:
            continue
        imgs = [
            i.src.lower() for ci in range(len(row)) for i in cell_imgs.get((ri, ci), ()) if i.src
        ]
        roles = [
            "chair" if "chair" in m.group(0).lower() else "member"
            for m in _LEGEND_ROLE.finditer(" ".join(row))
        ]
        if imgs and len(set(imgs)) == len(imgs) == len(roles):
            legend.update(zip(imgs, roles, strict=True))
    return legend


def _read_table(
    t: ParsedTable,
    roster: list[DirectorRecord],
    build: bool,
    warns: list[str],
    known: frozenset[str] = frozenset(),
    abbrs: frozenset[str] = frozenset(),
) -> None:
    pos = _name_table(t)
    if pos is None:
        return
    hi, nj = pos
    rows = [[c.strip(_INVISIBLE) for c in r] for r in t.rows]  # 폭 없는 공백만 든 칸 = 빈 칸
    ctx = bool(re.search(r"committee", t.section + " ".join(rows[hi]), re.IGNORECASE))
    cols = _columns(rows[hi], ctx, abbrs)
    if not cols and not build:
        return
    src = SourceRef(doc_id=t.doc_id, section=t.section)
    if build and not cols and sum(1 for c in rows[hi] if c.strip()) == 1 and hi + 1 < len(rows):
        # 머리행 "Nominees" 한 칸 아래에 이름이 가로로 놓인 후보 목록 (값 열 없음)
        cells = [_trim_title(_clean_name(c)) for c in rows[hi + 1] if c.strip()]
        if len(cells) >= 2 and all(_is_person_name(c) for c in cells):
            for name in cells:
                if _match(roster, name) is None:
                    roster.append(DirectorRecord(name=name, sources={"name": src}))
            return
    header = rows[hi]
    body = [(ri, r, *_row_name(r, nj)) for ri, r in enumerate(rows[hi + 1 :], hi + 1)]
    body = [(ri, r, name, aligned) for ri, r, name, aligned in body if name]
    cell_imgs: dict[tuple[int, int], list[ImageRef]] = {}
    for im in t.image_refs:
        if im.row is not None and im.col is not None:
            cell_imgs.setdefault((im.row, im.col), []).append(im)

    def _col(ri: int, row: list[str], j: int) -> int:
        v = row[j].strip() if j < len(row) else ""
        shifted = (
            not v and not cell_imgs.get((ri, j)) and len(row) != len(header) and j + 1 < len(row)
        )
        return j + 1 if shifted and (j + 1 >= len(header) or not header[j + 1].strip()) else j

    def cell(ri: int, row: list[str], j: int) -> str:
        c = _col(ri, row, j)
        return row[c].strip() if c < len(row) else ""

    def imgs_at(ri: int, row: list[str], j: int) -> list[ImageRef]:
        return cell_imgs.get((ri, _col(ri, row, j)), [])

    marked = {
        j
        for j, k in cols.items()
        if k == "indep"
        for ri, r, _, ok in body
        if ok and (cell(ri, r, j) or imgs_at(ri, r, j))
    }
    indep_blank = {
        j
        for j, k in cols.items()
        if k == "indep"
        for ri, r, _, ok in body
        if ok and not cell(ri, r, j) and not imgs_at(ri, r, j)
    }
    legend = _table_img_legend(rows, cell_imgs, hi, nj)

    def matrix_val(ri: int, row: list[str], j: int) -> str:
        if v := cell(ri, row, j):
            return v
        if ims := imgs_at(ri, row, j):
            for im in ims:
                role = legend.get(im.src.lower())
                if role == "chair" or _IMG_CHAIR.search(f"{im.alt} {im.src}"):
                    return "C"
                if role == "member":
                    return "●"
            return "__img__"
        return ""

    # 위원(●·Member)과 위원장(C·Chair·Chair 이미지)이 모두 있으면 전체를 읽고, 단일 아이콘(__img__)뿐이면
    # 위원 소속만 읽는다(chairs_unknown=True). 이미지 정보 없는 반쪽 텍스트 매트릭스는 건너뛴다.
    mcols = [j for j, k in cols.items() if k.startswith("matrix:")]
    mcells = [(ri, r, j, matrix_val(ri, r, j)) for j in mcols for ri, r, _, ok in body if ok]
    marks = [v.lower() for *_, v in mcells if v]
    chair_mark = re.compile(r"c|chair(?:man|person)?|co-?chair")
    has_matrix = any(not chair_mark.fullmatch(m) for m in marks) and any(
        chair_mark.fullmatch(m) or re.search(r"\bchair", m) for m in marks
    )
    msrcs = {im.src.lower() for ri, r, j, v in mcells if v for im in imgs_at(ri, r, j) if im.src}
    member_only_img = (
        not has_matrix
        and bool(marks)
        and all(m == "__img__" for m in marks)
        and len(msrcs) == 1
        and any(not v for *_, v in mcells)
    )
    if not has_matrix and not member_only_img:
        cols = {j: k for j, k in cols.items() if not k.startswith("matrix:")}
    for ri, row, name, aligned in body:
        rec = _match(roster, name)
        if rec is None and not build:
            # 로스터 이름 칸에 직함이 붙어 남은 경우("Michael J. Boskin Tully M. Friedman Professor")
            longer = [r for r in roster if r.name.startswith(name + " ")]
            if len(longer) == 1:
                rec, rec.name = longer[0], name
        if rec is None:
            if not build:
                warns.append(f"이사 이름 매칭 실패: '{name}' ({t.doc_id}) — 값 미배정")
                continue
            rec = DirectorRecord(name=name)
            roster.append(rec)
            rec.sources["name"] = src
        name_cell = next(
            (_clean_name(c) for c in row[nj : nj + 2] if _clean_name(c).startswith(name)), ""
        )
        if re.match(r"\s*(?:Lead\s+)?Independent\b", name_cell[len(name) :]):
            _set(rec, "is_independent", True, src)  # 이름 칸 "Jon Moeller Independent Director"
        if not aligned:
            continue  # 이름 칸이 머리행과 어긋난 행: 다른 열 값의 위치를 믿을 수 없다
        if has_matrix:  # 위원회 매트릭스 행이 있으면 빈 칸뿐이어도 '위원회 없음'이 원문 값
            rec.sources.setdefault("committees", src)
            rec.chairs_unknown = False
        elif member_only_img and "committees" not in rec.sources:
            rec.sources["committees"] = src
            rec.chairs_unknown = True
        for j, kind in cols.items():
            v = cell(ri, row, j)
            if kind == "indep":
                low = v.lower()
                ims = imgs_at(ri, row, j) if not v else []
                if low in _YES:
                    val: bool | None = True
                elif low in {"no", "n"}:
                    val = False
                elif ims:
                    if any(_IMG_NEG.search(f"{i.alt} {i.src}") for i in ims):
                        val = False
                    elif j in indep_blank or any(_IMG_POS.search(f"{i.alt} {i.src}") for i in ims):
                        val = True
                    else:
                        val = None
                elif j in marked:
                    val = False
                else:
                    val = None
                if val is not None:
                    _set(rec, "is_independent", val, src)
            elif kind == "boards":
                _set_boards(rec, v, src)
            elif kind == "attendance" and (n := parse_number(v)) is not None:
                _set_pct(rec, n, src)
            elif kind == "committees":
                _set_committees(rec, v, src, known)
            elif (mv := matrix_val(ri, row, j)) and mv.lower() not in _DASH:
                chair = has_matrix and re.match(
                    r"(?:c|chair(?:man|person)?|co-?chair)\b", mv, re.IGNORECASE
                )
                _add_committee(rec, kind[7:], bool(chair), src)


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


def _known_committees(parsed: ParsedDef14A, named: list[ParsedTable]) -> frozenset[str]:
    """원문에 나온 위원회 이름(소문자): 'X Committee' 헤딩·문단 줄, 위원회 매트릭스 머리."""
    out: set[str] = set()
    lines = [s.heading for s in parsed.sections]
    lines += [ln for s in parsed.sections for ln in s.text.split("\n") if len(ln) <= 80]
    lines += [c for t in parsed.tables for r in t.rows for c in r if len(c) <= 80]
    for ln in lines:
        if m := re.fullmatch(r"\s*(?:[Tt]he\s+)?([A-Z][\w&,/\- ]{2,60}?)\s+Committee\s*", ln):
            out.add(re.sub(r"\s+", " ", m.group(1)).lower())
    for t in named:
        hi = _name_table(t)[0]
        for k in _columns(t.rows[hi]).values():  # 'Committee'가 머리에 든 열만
            if k.startswith("matrix:"):
                out.add(k[7:].lower())
    junk = re.compile(r":|^(?:the|report|letter|annual|our|this)\b")
    return frozenset(n for n in out if n and not junk.search(n))


def _committee_aliases(parsed: ParsedDef14A) -> tuple[dict[str, str], dict[str, SourceRef]]:
    """원문의 위원회 약칭 정의(약칭 → 이름, 소문자)와 보수위원회로 밝혀진 위원회(이름·약칭 → 근거).

    보수위원회 근거는 둘뿐: 이름에 'Compensation'이 든 위원회의 약칭 정의("Compensation Committee
    of the Board" ↔ 'CC' 정의 표), 'Compensation Committee Interlocks' 단락에서 위원을 밝힌 위원회
    ("… served as members of the HRC"). 'Human Resources' 같은 이름만으로는 보수위원회로 보지 않는다."""
    abbrs: dict[str, str] = {}
    defs: dict[str, SourceRef] = {}
    texts = [(s.text, SourceRef(doc_id=s.doc_id, section=s.name)) for s in parsed.sections]
    for text, src in texts:
        for m in _ABBR_DEF.finditer(text):
            name = re.sub(r"^(?:the|our)\s+", "", m.group(1).strip(), flags=re.IGNORECASE).lower()
            abbrs.setdefault(m.group(2).lower(), name)
            defs.setdefault(m.group(2).lower(), src)
    def_row = re.compile(r"(?:the\s+)?(.{2,60}?)\s+Committee\b", re.IGNORECASE)
    for t in parsed.tables:  # 약어 정의 표 ['CC', 'Compensation Committee of the Board']
        for r in t.rows:
            cells = [c.strip(_INVISIBLE + " ") for c in r if c.strip(_INVISIBLE + " ")]
            if len(cells) == 2 and re.fullmatch(_ABBR, cells[0]) and (m := def_row.match(cells[1])):
                abbrs.setdefault(cells[0].lower(), m.group(1).lower())
                defs.setdefault(cells[0].lower(), SourceRef(doc_id=t.doc_id, section=t.section))
    comp: dict[str, SourceRef] = {}

    def add(key: str, src: SourceRef) -> None:
        key = re.sub(r"\s+committee$", "", key.strip().lower())
        names = {key, abbrs.get(key, key)} | {a for a, n in abbrs.items() if n == key}
        for k in names:
            comp.setdefault(k, src)

    for a, name in abbrs.items():
        if _COMP.search(name):
            add(a, defs[a])
    for text, src in texts:
        lines = text.split("\n")
        start = next(
            (
                i
                for i, ln in enumerate(lines)
                if re.search(r"compensation committee interlocks", ln, re.IGNORECASE)
            ),
            0
            if re.search(r"compensation committee interlocks", src.section, re.IGNORECASE)
            else None,
        )
        if start is None:
            continue
        for ln in lines[start : start + 4]:  # 단락 제목 + 위원 문장 (쪽 넘김으로 끊긴 줄 포함)
            for m in _INTERLOCK_MEMBERS.finditer(ln):
                x = m.group(1) or m.group(2)
                if x.lower() in abbrs or x.endswith("Committee"):
                    add(x, src)
    return abbrs, comp


def _card_nominees(parsed: ParsedDef14A) -> tuple[ParsedTable, list[str]] | None:
    """원문에 실린 위임장의 후보 칸 "1a. Name", "1b. Name"… (a부터 빠짐없이 둘 이상) → (표, 이름들)."""
    for t in parsed.tables:
        hits = [m for r in t.rows for c in r if (m := _CARD.match(c))]
        letters = [m.group(1) for m in hits]
        if len(hits) >= 2 and letters == [chr(ord("a") + i) for i in range(len(hits))]:
            names = [_clean_name(m.group(2)) for m in hits]
            if all(_is_person_name(n) for n in names):
                return t, names
    return None


def _label_value(v: str) -> str:
    """라벨 값에서 같은 칸에 이어진 다음 라벨("… Other Current Public Company Boards: …") 앞까지.
    'Current: …'면 그 뒤, 다른 라벨('Within Last Five Years: …')로 시작하면 현재 값이 없다(모름)."""
    v = re.sub(r"^current\s*:\s*", "", v.strip(), flags=re.IGNORECASE)
    if re.match(r"(?:Within|Former|Prior|Past|Previous)\b[A-Za-z ]{0,40}:", v):
        return ""
    return re.split(r"\s+(?=[A-Z][A-Za-z ]{2,40}:)", _LABEL_STOP.sub("", v), maxsplit=1)[0]


def _boards_capture(text: str, m: re.Match[str]) -> str:
    """라벨 다음 줄부터 '• …' 줄이 이어지면(본문에 함께 실린 글머리표 표) 그 줄을 모두 값으로 모은다."""
    if "\n" not in text[m.start(0) : m.start(1)] or not m.group(1).startswith("•"):
        return m.group(1)
    vals = []
    for line in text[m.start(1) :].split("\n"):
        if not line.startswith("•"):
            break
        vals.append(line[1:].strip())
    return "•" + "•".join(vals)


def _read_bio(
    rec: DirectorRecord,
    text: str,
    src: SourceRef,
    known: frozenset[str] = frozenset(),
    context: str = "",
) -> None:
    if m := _BOARDS_LABEL.search(text):
        _set_boards(rec, _label_value(_boards_capture(text, m)), src, context)
    if (m := _COMMITTEES_LABEL.search(text)) and (
        "committees" not in rec.sources or rec.chairs_unknown
    ):
        _set_committees(rec, _label_value(m.group(1)), src, known)
    if m := _INDEP_LABEL.search(text):
        _set(rec, "is_independent", m.group(1).lower() == "yes", src)
    if text.startswith(rec.name):  # 바이오 상자 이름 칸
        head = text[len(rec.name) :]
        if _NAME_INDEP.match(head):
            _set(rec, "is_independent", True, src)
        if (m := _SINCE_COMMITTEES.search(head)) and (
            "committees" not in rec.sources or rec.chairs_unknown
        ):
            # 'X Committee Y Committee (Chair)'는 'Committee' 낱말마다 끊는다
            v = m.group(1) or re.sub(r"\bCommittee\b(\s*\([^)]*\))?", r"Committee\1,", m.group(2))
            _set_committees(rec, v, src, known)


def _bio_lines(rows: list[list[str]]) -> list[str]:
    """바이오 상자 행들 → 칸 글자. 한 칸 라벨 행('Other Current Public Company Directorships')은
    뒤따르는 '•' 행 값(없으면 바로 다음 한 칸 행)을 붙여 'Label: a; b' 한 줄로."""
    rows = [[c.strip(_INVISIBLE + " ") for c in r if c.strip(_INVISIBLE + " ")] for r in rows]
    out: list[str] = []
    i = 0
    while i < len(rows):
        cells, i = rows[i], i + 1
        if len(cells) != 1 or not _LABEL_ROW.fullmatch(cells[0]):
            out += cells
            continue
        vals: list[str] = []
        while i < len(rows) and rows[i] and rows[i][0] in _BULLET:
            vals += rows[i][1:]
            i += 1
        if (
            not vals
            and i < len(rows)
            and len(rows[i]) == 1
            and not _LABEL_ROW.fullmatch(rows[i][0])
        ):
            vals, i = rows[i], i + 1
        out.append(f"{cells[0]}: {'; '.join(vals)}" if vals else cells[0])
    return out


# 문단 하나뿐인 라벨 줄 (값은 뒤따르는 작은 표들, TMO)
_BOARDS_LINE = re.compile(
    r"other\s+current\s+(?:public\s+(?:company\s+)?)?(?:boards?|directorships?)\s*:", re.IGNORECASE
)


_SECTION_CITE_MAX = (
    2500  # LLM 프롬프트의 서술형 섹션 발췌 상한 (llm/real_client.DEFAULT_MAX_SNIPPET_CHARS)
)


def _bullet_value(t: ParsedTable) -> str | None:
    """글머리표 하나짜리 표 ['•', '', 'Chubb Limited'] → 'Chubb Limited'."""
    if len(t.rows) != 1:
        return None
    cells = [c.strip(_INVISIBLE + " ") for c in t.rows[0] if c.strip(_INVISIBLE + " ")]
    return " ".join(cells[1:]) if len(cells) >= 2 and cells[0] in _BULLET else None


def _read_label_tables(parsed: ParsedDef14A, roster: list[DirectorRecord]) -> None:
    """TMO: 바이오 문단 'Other current directorships:'의 값이 글머리표 하나짜리 표들로 따로 실림.
    섹션 본문의 k번째 라벨 줄 ↔ 그 섹션에서 캡션 끝이 그 라벨인 k번째 표(+캡션 없이 바로 이어지는
    '•' 표들). 이사는 라벨 뒤 첫 긴 문단의 첫 문장에 나온 한 명 ('Mr. Casper currently serves …').
    라벨 수와 표 묶음 수가 다르면 그 섹션은 읽지 않는다."""
    for s in parsed.sections:
        lines = s.text.split("\n")
        owners: list[DirectorRecord | None] = []
        for i, line in enumerate(lines):
            if _BOARDS_LINE.fullmatch(line.strip()):
                # 글머리표 줄(본문에 함께 실린 목록 항목)은 약력 문단이 아니다
                para = next(
                    (x for x in lines[i + 1 :] if len(x) > 80 and x.lstrip()[:1] not in _BULLET),
                    "",
                )
                who = _mentioned(roster, _SENT.split(para)[0]) if para else []
                owners.append(who[0] if len(who) == 1 else None)
        if not owners:
            continue
        lists: list[tuple[ParsedTable, list[str]]] = []
        cur: list[str] | None = None
        for t in (t for t in parsed.tables if t.section_doc_id == s.doc_id):
            v = _bullet_value(t)
            if v and _BOARDS_LINE.fullmatch(t.caption.split(" / ")[-1].strip()):
                cur = [v]
                lists.append((t, cur))
            elif v and cur is not None and not t.caption.strip():
                cur.append(v)
            else:
                cur = None
        if len(lists) != len(owners):
            continue
        for rec, (t, vals) in zip(owners, lists, strict=True):
            if rec:
                text = (
                    vals[0] if len(vals) == 1 and vals[0].lower() in _DASH else "•" + "•".join(vals)
                )
                # 근거는 한 줄 표가 아니라 섹션: 목록 항목이 본문에 함께 실려 라벨·값·이사 이름이
                # 한 조각에 있다 (한 줄 표만 주면 감사가 누구의 값인지 확인 못 함, #150 TMO)
                # 섹션이 LLM 발췌 상한보다 길면 뒤쪽 이사 줄이 잘릴 수 있어 그때는 표를 그대로 단다
                sid = t.section_doc_id if len(s.text) <= _SECTION_CITE_MAX else t.doc_id
                src = SourceRef(doc_id=sid, section=t.section)
                _set_boards(rec, text, src)


def _new_nominees(parsed: ParsedDef14A, roster: list[DirectorRecord]) -> list[DirectorRecord]:
    """새 후보로 보이는 이사: 이름이 든 표 행에 'New Nominee' 등, 또는 그런 문장에 이름이 나온 이사."""
    out: list[DirectorRecord] = []
    for t in parsed.tables:
        for r in t.rows:
            if any(_NEW_NOMINEE.search(c) for c in r):
                out += [d for d in roster for c in r[:3] if full_name_in(d, c) and d not in out]
    for s in parsed.sections:
        for sent in _SENT.split(s.text):
            if _NEW_NOMINEE.search(sent):
                out += [d for d in _mentioned(roster, sent) if d not in out]
    return out


def _read_independence(
    texts: list[tuple[str, SourceRef]],
    roster: list[DirectorRecord],
    new_nominees: list[DirectorRecord],
) -> None:
    """이사회 독립성 판단 문장 → 표에서 못 채운 is_independent.

    - "determined that, except for Mr. Huang, all of our directors … are independent"
      → 예외 이름은 False, 나머지 로스터는 True
    - "determined that the following directors are independent: Gen. Alexander, Ms. Cooper, …"
      → 나온 이름(둘 이상)만 True. 'non-employee'·위원회 한정 문장은 대상을 알 수 없어 건너뛴다.
    - 판단 뒤 콜론 나열("… are independent …: Steven D. Black, Mark A. Chancy, …")이면 나열된 이름만 True.
    - 전원 적용 문장에 'nominee'가 없으면 새 후보(new_nominees)는 현 이사가 아니라 빼고 None.
    - "Mr. Casper is not an independent director" (이사 한 명만 나온 문장) → False.
    """
    for text, src in texts:
        for s in _SENT.split(text):
            if _NOT_INDEP.search(s) and len(who := _mentioned(roster, s)) == 1:
                _set(who[0], "is_independent", False, src)
                continue
            # "… interfere with the exercise of independent judgment … and that each of these
            # directors is “independent”" (PANW): 판단 문구만 지우고 나머지로 판단한다
            s = re.sub(r"\bindependent judgment\b", "", s, flags=re.IGNORECASE)
            if not (_INDEP_DET.search(s) and _INDEP_IS.search(s)):
                continue
            if _INDEP_SKIP.search(s):
                continue
            exc = _EXCEPT.search(s)
            if exc:
                stripped = re.sub(
                    r",?\s*(?:who|which)\s+(?:is|are|was|were|serves?)\b[^,;.]*",
                    "",
                    exc.group(1),
                    flags=re.IGNORECASE,
                )
                clause = re.split(r"\b(?:all|each|there\s+(?:are|is)|are|is)\b", stripped)[0]
            else:
                clause = ""
            excepted = _mentioned(roster, clause) if clause else []
            ambiguous_exc = (
                {
                    id(r)
                    for r in roster
                    if r not in excepted
                    and sum(_surname(o) == _surname(r) for o in roster) > 1
                    and re.search(rf"\b{re.escape(_surname(r))}\b", clause, re.IGNORECASE)
                }
                if clause
                else set()
            )
            tail = s[_INDEP_IS.search(s).end() :].partition(":")[2]
            listed = [r for r in _mentioned(roster, tail) if r not in excepted]
            if len(listed) >= 2:  # 콜론 뒤 이름 나열
                pairs = [(r, True) for r in listed] + [(r, False) for r in excepted]
            elif _ALL_DIRS_INDEP.search(s):
                if not excepted:
                    continue  # 예외 없는 "all … directors"는 한정어를 놓칠 수 있어 쓰지 않는다
                skip = [] if re.search(r"\bnominees?\b", s, re.IGNORECASE) else list(new_nominees)
                pairs = [
                    (r, r not in excepted)
                    for r in roster
                    if r not in skip and id(r) not in ambiguous_exc
                ]
            else:
                listed = [r for r in _mentioned(roster, s) if r not in excepted]
                if len(listed) < 2:
                    continue
                pairs = [(r, True) for r in listed] + [(r, False) for r in excepted]
            for rec, val in pairs:
                _set(rec, "is_independent", val, src)


def _is_audit_sig(line: str) -> bool:
    head = re.sub(r"^(?:the|submitted by the)\s+", "", line.strip(" :\u200b\ufeff").lower())
    return len(head) <= 60 and "audit" in head and "committee" in head


def _audit_report_members(parsed: ParsedDef14A, roster: list[DirectorRecord]) -> set[int]:
    """감사위원회 보고서 서명(표 또는 직후 굵은 서명 줄, '<이름> (Chair)' 동반)의 서명자 id 집합."""
    blocks: list[list[str]] = []
    for t in parsed.tables:
        if _is_audit_sig(re.split(r"\s/\s|\n", (t.caption or "").strip())[-1]):
            cells = [
                c for r in t.rows for c in r if c and not re.search(r"committee", c, re.IGNORECASE)
            ]
            if any(_CHAIR_MARK.search(c) for c in cells):
                blocks.append(cells)
    for i, s in enumerate(parsed.sections[:-1]):
        lines = [ln for ln in s.text.split("\n") if ln.strip()]
        nxt = parsed.sections[i + 1].heading
        if (
            lines
            and _is_audit_sig(lines[-1])
            and nxt
            and _CHAIR_MARK.search(nxt)
            and not re.search(r"committee", nxt, re.IGNORECASE)
        ):
            blocks.append([nxt])
    return {id(rec) for b in blocks for c in b for rec in roster if full_name_in(rec, c)}


def _read_committee_independence(
    texts: list[tuple[str, SourceRef]], parsed: ParsedDef14A, roster: list[DirectorRecord]
) -> None:
    """위원회 전원 독립 문장 + 확인된 위원 소속(표·보수/감사 보고서 서명) → is_independent=True."""
    audit_members = _audit_report_members(parsed, roster)
    for text, src in texts:
        for s in _SENT.split(text):
            if _NOT_INDEP.search(s) or not (m := _COMM_ALL_INDEP.search(s)):
                continue
            scope = (m.group(1) or "").lower()
            w_aud, w_comp = not scope or "audit" in scope, not scope or bool(_COMP.search(scope))
            w_nom = not scope or any(k in scope for k in ("nominat", "governance", "n&cg", "n&g"))
            for rec in roster:
                if rec.is_independent is not None:
                    continue
                in_aud = id(rec) in audit_members or any(
                    "audit" in c.lower() for c in rec.committees
                )
                in_comp = "comp_committee_report" in rec.sources or any(
                    _COMP.search(c) or c in rec.comp_committees for c in rec.committees
                )
                in_nom = any(
                    k in c.lower() for c in rec.committees for k in ("nominat", "governance")
                )
                if (w_aud and in_aud) or (w_comp and in_comp) or (w_nom and in_nom):
                    _set(rec, "is_independent", True, src)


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
        if _blanket(s):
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
        if _blanket(s):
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


_CHAIR_MARK = re.compile(r"\((?:Chair|Chairman|Chairperson|Chairwoman)\)")


def _read_comp_report(
    parsed: ParsedDef14A, roster: list[DirectorRecord], comp_aliases: frozenset[str]
) -> None:
    """보수위원회 보고서 서명 표: 표 바로 앞 글의 마지막 줄이 짧은 서명 줄("The Compensation
    Committee")이고, 칸에 '<이름> (Chair)'만 있을 때(다른 위원회 이름이 든 위원회 소개 칸 제외).
    서명자 = 보수위원, '(Chair)' 바로 앞 이름 = 위원장 (#144)."""
    for t in parsed.tables:
        last = re.split(r"\s/\s|\n", (t.caption or "").strip())[-1].strip(" :").lower()
        last = re.sub(r"^(?:the|submitted by the)\s+", "", last)
        if (
            len(last) > 60
            or "committee" not in last
            or not (_COMP.search(last) or last.replace(" committee", "") in comp_aliases)
        ):
            continue
        chair_cells = [
            c
            for r in t.rows
            for c in r
            if c and _CHAIR_MARK.search(c) and not re.search(r"committee", c, re.IGNORECASE)
        ]
        if not chair_cells:
            continue
        all_cells = [
            c for r in t.rows for c in r if c and not re.search(r"committee", c, re.IGNORECASE)
        ]
        src = SourceRef(doc_id=t.doc_id, section=t.section)
        for c in all_cells:
            for rec in roster:
                if full_name_in(rec, c):
                    rec.sources.setdefault("comp_committee_report", src)
        for c in chair_cells:
            for m in _CHAIR_MARK.finditer(c):
                before = c[: m.start()][-60:]
                words = _parts(before)
                rec = next(
                    (
                        r
                        for r in roster
                        if words and words[-1] == _surname(r) and full_name_in(r, before)
                    ),
                    None,
                )
                if rec:
                    rec.comp_report_chair = True
                    rec.sources["comp_committee_report"] = src


_CHAIR_WORD = r"chair(?:man|person|woman)?"
# 현재 구성 문장: "the Compensation Committee [of the Board] [currently] consists of … X (Chair)".
# 이름 목록은 문장 끝이나 다른 'Committee' 언급을 넘지 않는다 (was/were·during 2025는 지난 구성)
_COMP_NOW = re.compile(
    r"\b(?:compensation|remuneration)\b[^.,;:\n]{0,40}?\bcommittee"
    r"(?:\s+of\s+(?:the|our)\s+board(?:\s+of\s+directors)?)?\s+(?:currently\s+)?"
    r"(?:consists\s+of|(?:is|are)\s+(?:currently\s+)?(?:composed|comprised)\s+of|are)\s+"
    r"(?P<names>(?:(?!committee|[;\n]|(?<!\bmr)(?<!\bms)(?<!\bmrs)(?<!\bdr)(?<!\bjr)(?<!\bsr)"
    rf"(?<!\b[a-z])\.\s).){{0,300}}?)\s*\({_CHAIR_WORD}\)",
    re.IGNORECASE,
)
_SIGNED_CHAIR = re.compile(rf"^(?P<name>[^()]{{4,60}}?),?\s*\(?{_CHAIR_WORD}\)?$", re.IGNORECASE)
# 서명 머리 줄 전체: "[Respectfully] submitted by the [members of the] Compensation Committee [of the Board]:"
# (의장 서한 문장, "Former members of …", "… during 2024:"는 맞지 않는다)
_SIGN_HEAD = re.compile(
    r"^(?:respectfully\s+)?(?:submitted\s+)?(?:by\s+)?(?:(?:the|our)\s+)?"
    r"(?:members\s+of\s+(?:the|our)\s+)?"
    r"(?:(?:compensation|remuneration|talent|human|capital|resources|people|culture|leadership|"
    r"management|development|executive|organization|nominating|governance|corporate|benefits|"
    r"succession|personnel|and|&),?\s+){1,7}committee"
    r"(?:\s+of\s+(?:the|our)\s+board(?:\s+of\s+directors)?)?\s*[:.]?$",
    re.IGNORECASE,
)


def _signed_chair(lines: list[str], i: int, roster: list[DirectorRecord]) -> str | None:
    """서명 줄 'X (Chair)'·'X, Chair'의 이름. 위쪽 서명자 이름 줄을 건너뛴 첫 줄이 보수위원회일 때만."""
    m = _SIGNED_CHAIR.match(lines[i])
    if not m:
        return None
    j = i - 1
    while (
        j >= 0
        and len(lines[j]) <= 60
        and "committee" not in lines[j].lower()
        and any(full_name_in(r, lines[j]) for r in roster)
    ):
        j -= 1
    head = lines[j] if j >= 0 else ""
    return m["name"] if _SIGN_HEAD.match(head) and _COMP.search(head) else None


def _read_comp_chair_text(parsed: ParsedDef14A, roster: list[DirectorRecord]) -> None:
    """위원회 표가 그림·아이콘이라 보수위원장을 못 읽은 회사: 본문 문장과 보고서 서명 글 (TSLA, #150).

    표·서명 표에서 이미 위원장을 읽었거나, 글에 서로 다른 위원장이 나오면 아무것도 정하지 않는다.
    """
    if any(r.to_extracted_facts().get("is_comp_committee_chair") for r in roster):
        return
    found: list[tuple[list[str], DirectorRecord | None, SourceRef]] = []
    for s in parsed.sections:
        src = SourceRef(doc_id=s.doc_id, section=s.name)
        lines = [ln.strip(_INVISIBLE + " ") for ln in s.text.split("\n")]
        lines = [ln for ln in lines if ln]
        names = [re.split(r",|:|\band\b", m["names"])[-1] for m in _COMP_NOW.finditer(s.text)]
        names += [n for i in range(len(lines)) if (n := _signed_chair(lines, i, roster))]
        for name in names:
            if words := _parts(name):
                # _match는 'Mr. X'의 호칭을 떼고, 성만 있으면 로스터에서 유일할 때만 잇는다
                found.append((words, _match(roster, name), src))
    # 성이 다르거나, 이름까지 적은 표기끼리 이름이 다르면 다른 사람이다
    if len({w[-1] for w, *_ in found}) != 1 or len({w[0] for w, *_ in found if len(w) > 1}) > 1:
        return
    for _, rec, src in found:
        if rec:
            rec.comp_report_chair = True
            rec.sources["comp_committee_report"] = src
            return


# 약력 문장의 현재 상장사 이사직 ("Ms. Kramer currently serves on the board of directors of Gilead
# Sciences, Inc. and Coinbase Global, Inc."). 과거형(served·previously·formerly)은 읽지 않는다.
# board of trustees·advisors·governors·overseers·visitors는 회사 이사회가 아니다.
_SERVES_ON = re.compile(
    r"\b(?:currently\s+|also\s+)*(?:serves|is\s+a\s+member)\s+"
    r"(?:as\s+(?:a|an)\s+(?:independent\s+|non-executive\s+)?director\s+(?:of|at)|"
    r"as\s+(?:the\s+)?(?:non-executive\s+|lead\s+independent\s+|senior\s+independent\s+)?"
    r"(?:chair(?:man|woman)?|director)(?:\s+of\s+the\s+board(?:\s+of\s+directors)?)?\s+of|"
    r"on\s+the\s+boards?(?:\s+of\s+directors)?\s+of|of\s+the\s+boards?(?:\s+of\s+directors)?\s+of)"
    r"\s+(?!(?:trustees|advisors|governors|overseers|visitors)\b)(?P<orgs>[^;]+)",
    re.IGNORECASE,
)
_PAST = re.compile(r"\b(?:previously|formerly|former|until|from\s+\d{4})\b", re.IGNORECASE)
_PRONOUN = re.compile(r"^(?P<p>she|he)\b", re.IGNORECASE)
# 회사 목록 끝: 관계절, 'as well as …', 'and she previously served …', ', and served …', 'and several private …'
_ORG_END = re.compile(
    r"\s*(?:,\s+(?:where|which)\b|\s+as\s+well\s+as\b|"
    r",?\s+(?:and\s+)?(?:she|he|they|previously|formerly|several|various|other|served|was|has|had|"
    r"is|also|from|until|since)\b|\.$|$)",
    re.IGNORECASE,
)
# 회사 이름 조각에 남으면 안 되는 낱말 (문장 찌꺼기) / 상장사 부분 일치에서 허용하지 않는 낱말 (재단·자회사)
_NOT_ORG = re.compile(
    r"\b(?:board|boards|served|serves|director|directors|trustees)\b", re.IGNORECASE
)
_NOT_LISTED = frozenset(
    [
        "foundation",
        "trust",
        "trustees",
        "university",
        "college",
        "bank",
        "fund",
        "funds",
        "association",
        "institute",
        "hospital",
        "school",
        "council",
        "directors",
        "board",
        "served",
        "society",
        "museum",
    ]
)


def _orgs_in(clause: str) -> list[str]:
    """'Gilead Sciences, Inc. and Coinbase Global, Inc. (a …)' → ['Gilead Sciences, Inc.', 'Coinbase Global, Inc.']."""
    clause = re.sub(r"\([^)]*\)", "", clause)
    out: list[str] = []
    for part in re.split(r",\s*(?:and\s+)?|\s+and\s+", clause):
        part = part.strip(" .")
        if out and _CO_SUFFIX.match(part):
            out[-1] += ", " + part + "."
        elif part:
            out.append(part)
    return [o.replace("..", ".") for o in out if not _NOT_ORG.search(o)]


def _is_public(key: str, public_keys: frozenset[str]) -> bool:
    """SEC 상장사 이름 키와 같거나, 이름이 바뀌며 낱말 하나가 빠진 경우만 상장사.

    ('Zoom Video Communications' → SEC 'Zoom Communications'). 부분 일치는 두 낱말 이상인 SEC 이름에,
    남는 낱말이 하나뿐이고 재단·은행·대학 같은 낱말이 아닐 때만 ('Goldman Sachs Foundation'은 아님).
    """
    if key in public_keys:
        return True
    words = set(key.split())
    if words & _NOT_LISTED:
        return False
    return any(
        " " in k and (kw := set(k.split())) <= words and len(words - kw) <= 1 and len(k) >= 8
        for k in public_keys
        if k[0] in key
    )


def _possessive(rec: DirectorRecord, sent: str) -> bool:
    """'Mr. Smith's spouse serves …' — 이사 본인이 주어가 아니다."""
    return bool(re.search(rf"\b{re.escape(_surname(rec))}['’]s\b", sent, re.IGNORECASE))


def _read_board_sentences(
    texts: list[tuple[str, SourceRef]],
    roster: list[DirectorRecord],
    public_keys: frozenset[str],
    own_key: str,
) -> None:
    """겸직 값이 아직 없는 이사만: 약력 문장의 현재 이사직 중 SEC 상장사 목록과 이름이 맞는 곳을 센다.

    목록에 없는 곳(비상장·비영리·해외 비등록)과 이 회사·계열(재단)은 세지 않는다. 문장 주어가 이 이사
    한 명일 때만: 이름·성, 또는 바로 앞 문장이 이 이사이고 경칭(Mr.→he, Ms.→she)이 맞는 She/He.
    값과 근거가 한 청크를 가리키도록, 이사마다 가장 많은 곳을 담은 청크 하나의 이름만 쓴다.
    """
    from kic_proxy_agent.ingest.security_map import org_key

    own = set(own_key.split())
    hits: dict[int, dict[str, tuple[SourceRef, dict[str, str]]]] = {}  # 이사 → 청크 → {키: 이름}
    for text, src in texts:
        last: tuple[DirectorRecord, str] | None = None
        for sent in _SENT.split(text):
            who = _mentioned(roster, sent)
            pron = _PRONOUN.match(sent.strip())
            owner = None
            if len(who) == 1:
                owner = who[0]
                hon = re.search(rf"\b(Mr|Ms|Mrs|Dr)\.?\s+(?i:{re.escape(_surname(owner))})\b", sent)
                last = (owner, hon.group(1).lower() if hon else "")
            elif not who and pron and last is not None:
                p_, hon = pron.group("p").lower(), last[1]
                if not ((p_ == "she" and hon == "mr") or (p_ == "he" and hon in ("ms", "mrs"))):
                    owner = last[0]
            else:
                last = None  # 다른 사람 문장 뒤의 She/He는 이 이사가 아닐 수 있다
            if owner is None or owner.outside_boards is not None or _possessive(owner, sent):
                continue
            for m in _SERVES_ON.finditer(sent):
                if _PAST.search(sent[: m.start()] + m.group(0)[: m.start("orgs") - m.start()]):
                    continue
                # 괄호 설명("(NYSE: MSM)")과 동격 설명(", a wireless technology company")을 먼저 지운다
                clause = re.sub(r"\([^)]*\)|“[^”]*”", "", m.group("orgs"))
                clause = re.sub(r",\s+(?:a|an)\s+[^,]*", "", clause)
                orgs = _ORG_END.split(clause, maxsplit=1)[0]
                for org in _orgs_in(orgs):
                    key = org_key(org)
                    if (
                        not key
                        or (own and own <= set(key.split()))
                        or not _is_public(key, public_keys)
                    ):
                        continue
                    by_doc = hits.setdefault(id(owner), {})
                    by_doc.setdefault(src.doc_id, (src, {}))[1].setdefault(key, org)
    for rec in roster:
        if rec.outside_boards is not None or not (by_doc := hits.get(id(rec))):
            continue
        src, names = max(by_doc.values(), key=lambda v: len(v[1]))
        rec.outside_boards = len(names)
        rec.outside_board_names = list(names.values())
        rec.sources["outside_boards"] = src
        rec.sources["outside_board_names"] = src


def _apply_image_fallback(
    parsed: ParsedDef14A,
    roster: list[DirectorRecord],
    warns: list[str],
    image_fallback: DirectorImageFallback | None,
) -> None:
    """3단계 이미지 폴백: 결측 이사와 원문 이미지가 모두 있을 때만 호출하고 원문 이미지 일치 검증 후 보완."""
    if image_fallback is None or not roster:
        return
    unresolved = [
        r
        for r in roster
        if r.is_independent is None
        or r.chairs_unknown
        or ("committees" not in r.sources and "comp_committee_report" not in r.sources)
    ]
    candidates = [
        *(im for s in parsed.sections for im in s.image_refs),
        *(im for t in parsed.tables for im in t.image_refs),
    ]
    if not unresolved or not candidates:
        return
    by_src = {im.src.lower(): im for im in candidates if im.src}
    sec_by_id = {
        **{s.doc_id: s.name for s in parsed.sections},
        **{t.doc_id: t.section for t in parsed.tables},
    }
    for patch in image_fallback.resolve(parsed, unresolved, candidates):
        rec = _match(roster, patch.director_name)
        img = by_src.get(patch.image_src.lower()) if patch.image_src else None
        if rec is None or img is None:
            warns.append(f"이미지 폴백 무시('{patch.director_name}', '{patch.image_src}')")
            continue
        owner_id = patch.owner_doc_id or img.owner_doc_id
        src = SourceRef(
            doc_id=owner_id,
            section=f"{sec_by_id.get(owner_id, 'Image Fallback')} [image:{img.src}]",
        )
        if patch.is_independent is not None:
            _set(rec, "is_independent", patch.is_independent, src)
        if (patch.committees or patch.committee_chairs) and (
            "committees" not in rec.sources or rec.chairs_unknown
        ):
            rec.sources.setdefault("committees", src)
            rec.chairs_unknown = False
            chairs_l = {c.lower() for c in patch.committee_chairs}
            for cname in [*patch.committees, *patch.committee_chairs]:
                _add_committee(rec, cname, cname.lower() in chairs_l, src)


def extract_directors(
    parsed: ParsedDef14A,
    public_keys: frozenset[str] | None = None,
    own_name: str = "",
    image_fallback: DirectorImageFallback | None = None,
) -> DirectorExtraction:
    """이사별 독립성·겸직·위원회·출석 + 값마다 doc_id·section. 로스터 밖 이름은 경고.

    public_keys(SEC 상장사 이름 키)를 주면 표·라벨로 못 읽은 겸직을 약력 문장에서 읽는다 (#150).
    """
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
    known = _known_committees(parsed, named)
    abbr_map, comp = _committee_aliases(parsed)
    abbrs = frozenset(abbr_map)
    # 이사 보수 표(Fees·Stock Awards·Total 열)는 사외이사만 실려 로스터로 쓰지 않는다
    first = [t for t in named if is_director_sec(t.section_doc_id) and not _pay_table(t)]
    for t in first:
        _read_table(t, roster, True, warns, known, abbrs)
    if not roster:
        # 이사 선임 섹션 표에서 이사를 못 찾으면 이사 열(독립성·겸직·위원회·출석)이 있는 표를 차례로
        # (SCT 등 임원 표 제외). 이사가 나온 첫 표만 로스터로 쓴다.
        # 쪽이 넘어가 같은 머리행으로 이어지는 표(후보 표 2쪽)는 함께 로스터로 쓴다.
        first = []
        for t in named:
            if _columns(t.rows[_name_table(t)[0]]) and not _COMP.search(t.section):
                _read_table(t, roster, True, warns, known, abbrs)
                if roster:
                    hdr = t.rows[_name_table(t)[0]]
                    first = [u for u in named if u.rows[_name_table(u)[0]] == hdr]
                    for u in first[first.index(t) + 1 :]:
                        _read_table(u, roster, True, warns, known, abbrs)
                    break
    if not roster:
        first = []
        for t in parsed.tables:  # 이름이 머리행에 가로로 놓인 기술·경력 매트릭스
            if not _COMP.search(t.section) and (names := _transposed_names(t)):
                src = SourceRef(doc_id=t.doc_id, section=t.section)
                roster += [DirectorRecord(name=n, sources={"name": src}) for n in names]
                first = [t]
                break
    if not roster and (card := _card_nominees(parsed)):
        t, names = card
        src = SourceRef(doc_id=t.doc_id, section=t.section)
        roster += [DirectorRecord(name=n, sources={"name": src}) for n in names]
        first = [t]
    for t in named:
        if t not in first:
            _read_table(t, roster, False, warns, known, abbrs)

    for s in parsed.sections:
        src = SourceRef(doc_id=s.doc_id, section=s.name)
        if len(s.heading) <= 60 and (rec := _match(roster, s.heading)):
            _read_bio(rec, s.text, src, known)
        elif is_director_sec(s.doc_id):
            for line in s.text.split("\n"):
                if rec := next((r for r in roster if line.startswith(r.name)), None):
                    _read_bio(rec, line, src, known)
    # 이사 한 명의 바이오 상자 표 ("Other current public company boards: None").
    # 표 어느 칸에든 이름이 나오는 이사가 정확히 한 명일 때만. 여럿이면 행마다 이사 한 명인 행만
    # (AAPL: 한 표에 행마다 바이오 상자). 두 명이 든 행은 값 주인을 모른다.
    for t in parsed.tables:
        src = SourceRef(doc_id=t.doc_id, section=t.section)
        cells = _bio_lines(t.rows)
        who = {id(r): r for c in cells for r in roster if full_name_in(r, c)}
        # 겸직 라벨이 둘 이상이면 바이오 상자 여럿 (로스터와 이름 표기가 달라 못 찾은 이사 포함)
        whole = len(who) == 1 and sum(bool(_BOARDS_LABEL.search(c)) for c in cells) <= 1
        groups = [cells] if whole else [_bio_lines([r]) for r in t.rows] if who else []
        for g in groups:
            who = {id(r): r for c in g for r in roster if full_name_in(r, c)}
            if len(who) == 1:
                rec = next(iter(who.values()))
                for c in g:
                    _read_bio(rec, c, src, known, " ".join(g))
    _read_label_tables(parsed, roster)
    for rec in roster:  # 이름에 'Compensation'이 없는 보수위원회 (원문 근거가 있을 때만)
        hits = [c for c in rec.committees if not _COMP.search(c) and c.lower() in comp]
        if hits:
            rec.comp_committees = hits
            rec.sources["comp_committees"] = comp[hits[0].lower()]
    _read_comp_report(parsed, roster, frozenset(comp))
    _read_comp_chair_text(parsed, roster)

    texts = [(s.text, SourceRef(doc_id=s.doc_id, section=s.name)) for s in parsed.sections]
    texts += [(f.text, SourceRef(doc_id=f.doc_id, section=f.section)) for f in parsed.footnotes]
    # 표 안 문단(TMO 'Independence determinations …' 상자)
    texts += [
        (c, SourceRef(doc_id=t.doc_id, section=t.section))
        for t in parsed.tables
        for r in t.rows
        for c in r
        if len(c) >= 200
    ]
    # 문장으로 된 소제목 (ORCL 'Each director attended at least 75% of all Board …')
    heads = [(s.heading, SourceRef(doc_id=s.doc_id, section=s.name)) for s in parsed.sections]
    _read_independence(texts, roster, _new_nominees(parsed, roster))
    _read_committee_independence(texts, parsed, roster)
    if public_keys:
        from kic_proxy_agent.ingest.security_map import org_key

        _read_board_sentences(texts, roster, public_keys, org_key(own_name))
    _read_attendance(texts + heads, roster, warns)
    _apply_image_fallback(parsed, roster, warns, image_fallback)
    if not roster:
        warns.append("이사 로스터 표(Name/Director/Nominee 열)를 찾지 못함")
    return DirectorExtraction(directors=roster, warnings=warns)
