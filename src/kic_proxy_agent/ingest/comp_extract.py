"""Block 3 보수 표·각주 추출 (이슈 #13): 결정론 SCT 파서 + mini 폴백 훅.

#12 파서(ParsedDef14A)의 Summary Compensation Table을 행(이름·연도·열 값)으로 읽는다.
값마다 표 doc_id·섹션·행·열·각주 doc_id를 붙이고, 원문 칸에 없는 값은 만들지 않는다.
열 정렬이 깨지거나 합계가 맞지 않으면 low confidence → 폴백(있으면)에 넘긴다.
"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from kic_proxy_agent.engine.red_flags import detect_red_flags, detected_flag_ids
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, ParsedTable, XbrlFact, parse_number
from kic_proxy_agent.schemas import AgendaItem

# 열 KEY와 머리말 패턴 (위에서부터 먼저 맞는 것). total 외 7개가 SCT 구성 항목.
COLUMNS: list[tuple[str, re.Pattern[str]]] = [
    # "Named Executive and …" (MSFT), "Officer and Principal Position" (APD)
    ("name", re.compile(r"\bnamed?\b|^officer and principal position", re.IGNORECASE)),
    ("year", re.compile(r"^(fiscal )?year\b", re.IGNORECASE)),
    # "Total Without Change in Pension" (DOW): Total·구성 항목이 아닌 보조 열 (연금 열보다 먼저 본다)
    ("total_supplemental", re.compile(r"^total\b.*\b(without|excluding)\b", re.IGNORECASE)),
    # "Non-Stock Incentive Plan Compensation" (LLY)·"Non- Equity …" (HSY)도 같은 SCT 열,
    # 붙임표 대신 en dash "Non–Equity" (PSTG)·줄바꿈 없는 하이픈 U+2011 "Non‑Equity" (ABBV)도
    (
        "non_equity_incentive",
        # "Non-Equity Plan Compensation" (MANH)\u00b7"Non-Equity Plan Incentive \u2026" (MRNA)\ub3c4 (#150)
        re.compile(
            r"non[-\u2010-\u2014\s]*(?:(?:equity|stock) (?:plan )?incentive|equity plan)",
            re.IGNORECASE,
        ),
    ),
    # "Change in Actuarial Present Value of Accumulated Benefits" (TPL)도 연금 가치 변동 열
    (
        "pension_nqdc_change",
        re.compile(r"pension|nonqualified|deferred comp|actuarial", re.IGNORECASE),
    ),
    ("all_other", re.compile(r"all other", re.IGNORECASE)),
    # 이사를 겸한 NEO의 이사 보수 열 "Fees Earned or Paid in Cash" (MCHP) — Total에 더해진다
    ("director_fees", re.compile(r"fees earned", re.IGNORECASE)),
    # "Restricted Stock Units"·"Stock Options" (UTHR)도 주식·옵션 보상 열
    # "RSUs ($)" (SMR)도 주식 보상 열, "Option/SAR Awards" (L)도 옵션 보상 열
    # "SHARE BASED AWARDS"·"OPTION BASED AWARDS" (WCN), "SAR Awards" (EOG)도 (#150)
    (
        "stock_awards",
        re.compile(
            r"stock awards?|restricted stock|\bRSUs?\b|share[- ]based awards?", re.IGNORECASE
        ),
    ),
    (
        "option_awards",
        re.compile(
            r"option(?:/SARs?)? awards?|stock options?|\bSARs? awards?|option[- ]based awards?",
            re.IGNORECASE,
        ),
    ),
    # 머리말 뒤에 붙은 각주 숫자("Bonus1 ($)", WFC)도 같은 열
    ("salary", re.compile(r"\bsalary(?![a-z])", re.IGNORECASE)),
    ("bonus", re.compile(r"\bbonus(?![a-z])", re.IGNORECASE)),
    ("total", re.compile(r"^total\b", re.IGNORECASE)),
]
_VALUE_KEYS = {k for k, _ in COLUMNS[2:]}
COMPONENTS = [k for k, _ in COLUMNS if k not in ("name", "year", "total", "total_supplemental")]
# 값 없는 칸: —, $— (AXON), N/A, -0- (UDR)
# 대시는 유니코드 대시 문자 전체 (‐‑‒–—― U+2010~2015, − U+2212): STLD는 '―'(가로 막대)를 쓴다
_DASH = re.compile(r"^\$?\s*(?:[\u2010-\u2015\u2212-]+|N/?A|-0-)$", re.IGNORECASE)
_SUP = "⁽⁾⁰¹²³⁴⁵⁶⁷⁸⁹"  # 위 첨자 각주 "⁽²⁾" (DASH)
# 이름 뒤 글자 붙은 각주 "(5a, 5b)" (NTAP, #150)도 마커
_MARKERS = re.compile(rf"\(\d{{1,2}}[a-z]?(?:,\s*\d{{1,2}}[a-z]?)*\)|[*†‡§{_SUP}]")
# 머리행 아래 단위만 적힌 줄의 칸: "($)", "($) (1)", "$" (JKHY·MKTX)
_UNIT_ONLY = re.compile(r"^\(?\$\)?(?:\s*\(\d{1,2}\))*$")
# 회계연도 표기 "FY23"·"FY 2023"·"2022-23"(끝 연도) (LOGI·PG)
_FY = re.compile(
    r"^FY\s*'?(\d{2}|\d{4})$|^((?:19|20)\d{2})\s*[-–/]\s*(\d{2}|\d{4})$", re.IGNORECASE
)


# 구성 항목 머리 칸 아래 소계 칸: "Total(3)", "Total Stock Awards", "Aggregate" (PWR)
_SUBTOTAL = re.compile(r"^total\b|\baggregate\b|\bsub-?total\b|\bsum\b", re.IGNORECASE)


def _year_label(raw: str) -> int | None:
    m = _FY.match(_txt(raw))
    if not m:
        return None
    if m[1]:
        if len(m[1]) == 4:
            return int(m[1])
        yy = int(m[1])  # 올해+1 이후 두 자리는 1900년대 ("FY99")
        return (2000 if yy <= date.today().year % 100 + 1 else 1900) + yy
    start, end = int(m[2]), m[3]
    if len(end) == 4:
        return int(end)
    year = start // 100 * 100 + int(end)
    return year + 100 if year < start else year  # "1999-00" → 2000


# 각주 마커만 든 칸: "(4)", "(5) (6)" (ASTS), "⁽²⁾" (DASH), 두 칸으로 쪼개진 "(2" + ")" (NET)
_MARK_ONLY = re.compile(rf"^(?:\(\d{{1,2}}\)?|\([a-z]\)|\)|[*†‡§{_SUP}]|\s)+$")
_TRAIL_MARKS = re.compile(r"(?<=[\d)])\s*(?:\(\d{1,2}\)|\([a-z]\)|[*†‡§])+$")
# 여는 괄호가 빠진 각주 "786,06810)" (CRWV): 천 단위 세 자리 뒤에 붙은 "10)"는 숫자가 아니다
_BROKEN_MARK = re.compile(r"(?<=,\d{3})\d{1,2}\)$")
_LEAD_MARKS = re.compile(r"^(?:\(\d{1,2}\)|\([a-z]\)|[*†‡§])+\s*(?=[$\d])")  # "(6) 38,686" (SMR)
_ZERO_WIDTH = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
_CURRENCY = {"$", "US$", "USD"}
_NON_DOLLAR_UNIT = re.compile(r"million|thousand|['‘’(]000\b", re.IGNORECASE)
# 실제 SCT가 아닌 표: Pro Forma (TSLA), 앞으로 몇 해를 가정한 "Hypothetical Summary Compensation
# Table (2025 through 2028)" (OMC — 미래 연도가 최근 연도로 뽑힌다)
_PRO_FORMA = re.compile(r"pro\s*forma|hypothetical", re.IGNORECASE)
_SCT_TITLE = re.compile(r"summary compensation table", re.IGNORECASE)
# CEO 직함 (PeoName이 없을 때만). "CEO Microsoft Commercial"·"CEO of CIB"(사업부 CEO)·"Former CEO" 제외
_PEO = re.compile(
    r"(?<![Ff]ormer )(?:\bCEO\b|(?i:chief executive|principal executive)(?i: officer)?)"
    r"(?!\s+(?:of\b|[A-Z][a-z]))"
)
# 이름 칸에 값 없이 한 줄만 있을 때 직함인지 (직함이면 위 사람, 아니면 아래 값 행의 사람 이름)
_TITLE = re.compile(
    r"\b(officer|president|chair\w*|vice|chief|executive|director|counsel|secretary|treasurer"
    r"|former|founder|head|general manager|[CES]VP|C[EFOT]O)\b",
    re.IGNORECASE,
)
_SUM_TOLERANCE = 1.0  # SCT는 달러 단위 반올림
# 원문 자체 끝자리 불일치(AFG 11,545,777 vs 11,545,807)는 Total의 0.01%(최대 $100)까지 열 어긋남으로
# 보지 않는다. 그보다 큰 차이(칸 하나가 빠지거나 밀린 정도)는 그대로 low다.
_SUM_REL_TOLERANCE = 1e-4
_SUM_MAX_TOLERANCE = 100.0
_MIN_PARTIAL_COMPONENTS = 3  # 열이 생략된 표도 구성 항목이 이만큼 있으면 합계를 본다
_HEADER_STACK = 8  # 여러 줄 머리말을 위로 합쳐 보는 최대 줄 수
_YEAR = re.compile(r"^(?:19|20)\d{2}$")


def _txt(raw: str) -> str:
    """칸 텍스트에서 폭 없는 공백(\u200b 등)을 지운다 (원문 값은 raw에 그대로 남긴다)."""
    return _ZERO_WIDTH.sub("", raw).strip()


def _kind(raw: str) -> str:
    """칸 종류: "" (빈 칸·통화 기호 칸) / "mark" (각주 마커만) / "val"."""
    t = _txt(raw)
    if not t or t in _CURRENCY:
        return ""
    return "mark" if _MARK_ONLY.match(t) else "val"


def _amount(raw: str) -> float | None:
    """값 칸 숫자: 폭 없는 공백·끝에 붙은 각주 마커 여러 개((2)(3)…)를 떼고 parse_number."""
    t = _LEAD_MARKS.sub("", _TRAIL_MARKS.sub("", _txt(raw)))
    return parse_number(_BROKEN_MARK.sub("", t))


class SctValue(BaseModel):
    amount: float | None  # 대시(—)·빈 값은 None (raw로 구분)
    raw: str
    doc_id: str
    section: str
    row: int
    col: int
    footnote_doc_ids: list[str] = Field(default_factory=list)
    # 머리 열 하나가 원문 하위 머리말로 나뉜 칸들 (OMC 'Cash Portion' | 'Long-Term Equity Portion').
    # amount는 그 합, row·col은 첫 칸, 칸마다 원문 위치는 여기에
    parts: list[SctValue] = Field(default_factory=list)


def _merge(a: SctValue, b: SctValue) -> SctValue:
    """같은 머리 열 아래 하위 열 값 둘 → 합. 숫자도 대시도 아닌 칸이 있으면 그 칸 raw로 (숫자 아님)."""
    parts = [*(a.parts or [a]), b]
    bad = next((p for p in parts if p.amount is None and not _DASH.match(_txt(p.raw))), None)
    nums = [p.amount for p in parts if p.amount is not None]
    return a.model_copy(
        update={
            "amount": None if bad or not nums else sum(nums),
            "raw": bad.raw if bad else " + ".join(p.raw for p in parts) if nums else a.raw,
            "footnote_doc_ids": list(dict.fromkeys(f for p in parts for f in p.footnote_doc_ids)),
            "parts": parts,
        }
    )


class SctRow(BaseModel):
    name: str
    year: int
    values: dict[str, SctValue] = Field(default_factory=dict)  # 열 KEY → 값
    footnote_doc_ids: list[str] = Field(default_factory=list)  # 이름 칸 각주


class CompExtraction(BaseModel):
    table_doc_id: str | None = None
    section: str = "Summary Compensation Table"
    rows: list[SctRow] = Field(default_factory=list)
    confidence: Literal["high", "low"] = "low"
    source: Literal["parser", "mini"] = "parser"
    issues: list[str] = Field(default_factory=list)

    def doc_ids(self) -> list[str]:
        """추출 값이 인용하는 원문 ID (표·각주) — 품질 게이트가 존재 여부를 본다."""
        ids = [self.table_doc_id] if self.table_doc_id else []
        for r in self.rows:
            ids += r.footnote_doc_ids
            for v in r.values.values():
                ids += [v.doc_id, *v.footnote_doc_ids]
        return list(dict.fromkeys(ids))


class CompFallback(Protocol):
    """낮은 신뢰도 표를 넘겨받는 폴백 (예: mini LLM). 못 하면 None."""

    def extract(self, table: ParsedTable) -> CompExtraction | None: ...


def _fns(table: ParsedTable, *cells: tuple[int, int]) -> list[str]:
    ids = [f.footnote_doc_id for f in table.footnote_refs if (f.row, f.col) in cells]
    return list(dict.fromkeys(ids))


def _value(
    table: ParsedTable,
    r: int,
    c: int,
    header: tuple[int, int] = (-1, -1),
    marks: tuple[tuple[int, int], ...] = (),
) -> SctValue:
    """[r][c] 칸 값. header = 그 열 머리말 칸, marks = 값 옆 각주 마커 칸 (둘 다 각주를 붙인다)."""
    raw = table.rows[r][c]
    return SctValue(
        amount=_amount(raw),
        raw=raw,
        doc_id=table.doc_id,
        section=table.section,
        row=r,
        col=c,
        footnote_doc_ids=_fns(table, (r, c), header, *marks),
    )


_Head = tuple[int, list[tuple[int, str | None]]]


def _key_of(text: str) -> str | None:
    return next((k for k, p in COLUMNS if p.search(text)), None)


def _stacked(table: ParsedTable, r: int) -> list[tuple[int, str]] | None:
    """r행 칸마다 바로 위 머리말 줄(숫자 없는 줄)에서 그 칸 격자 범위 안에 든 칸 글자를 위에서부터 잇는다.

    여러 줄로 쌓인 머리말 "Name and / Principal Position", "Fiscal / Year" (CAG·UDR·ORLY·RBLX).
    여러 열에 걸친 칸(표 제목 줄 등)은 어느 열에도 넣지 않는다. 위에 머리말 줄이 없으면 None.
    """
    rows, grid = table.rows, table.grid
    if len(grid) != len(rows) or len(grid[r]) != len(rows[r]):
        return None
    top = r
    while (
        top > 0
        and r - top < _HEADER_STACK
        and len(grid[top - 1]) == len(rows[top - 1])
        and not any(_amount(t) is not None for t in rows[top - 1])
    ):
        top -= 1
    if top == r:
        return None
    out = []
    for c, (s, e) in enumerate(grid[r]):
        parts = [
            _txt(rows[i][j])
            for i in range(top, r + 1)
            for j, (s2, e2) in enumerate(grid[i])
            if s <= s2 and e2 <= e and _kind(rows[i][j])
        ]
        if parts:
            out.append((c, " ".join(parts)))
    return out


def _year_gap(table: ParsedTable, r: int, cols: list[tuple[int, str | None]]) -> int | None:
    """머리말에 Year가 없을 때 이름 열과 다음 열 사이 빈 머리말 칸 중 아래 값이 모두 연도인 칸 (PRU).

    그런 칸이 정확히 하나일 때만 그 칸 번호, 아니면 None.
    """
    grid = table.grid
    if len(grid) != len(table.rows) or not cols or cols[0][1] != "name" or len(cols) < 2:
        return None
    lo, hi = grid[r][cols[0][0]][1], grid[r][cols[1][0]][0]
    hits = []
    for c, (s, e) in enumerate(grid[r]):
        if not lo <= s < hi or _kind(table.rows[r][c]):
            continue
        below = [
            _txt(table.rows[i][j])
            for i in range(r + 1, len(table.rows))
            if len(grid[i]) == len(table.rows[i])
            for j, (s2, _) in enumerate(grid[i])
            if s <= s2 < e and _kind(table.rows[i][j]) == "val"
        ]
        if below and all(_YEAR.match(t) for t in below):
            hits.append(c)
    return hits[0] if len(hits) == 1 else None


def _header(table: ParsedTable) -> _Head | None:
    head = _header_raw(table)
    return _with_parent_keys(table, head) if head else None


def _with_parent_keys(table: ParsedTable, head: _Head) -> _Head:
    """열 KEY를 모르는 머리 칸이 위 줄의 여러 열에 걸친 구성 항목 머리 칸 아래 있으면 그 KEY를 잇는다.

    "Stock Awards" 아래 "Restricted Stock Award" | "Performance Share Unit" (EG),
    "Performance-based" | "Time Vested" (FANG). 같은 KEY 칸들의 값은 _merge가 더한다 (#150).
    """
    hr, cols = head
    grid = table.grid
    if len(grid) != len(table.rows) or len(grid[hr]) != len(table.rows[hr]):
        return head
    # 이름·연도 열까지 덮는 칸(표 전체 폭 설명 줄 등)은 구성 항목 머리 칸이 아니다
    fixed = [grid[hr][c] for c, k in cols if k in ("name", "year")]

    def parent(c: int) -> tuple[int, int, str | None] | None:
        s, e = grid[hr][c]
        for i in range(hr - 1, max(-1, hr - _HEADER_STACK), -1):
            if len(grid[i]) != len(table.rows[i]):
                return None
            for (ps, pe), t in zip(grid[i], table.rows[i], strict=True):
                if ps <= s and e <= pe and pe - ps > e - s and _kind(t):
                    if any(ps < fe and fs < pe for fs, fe in fixed):
                        return None
                    return ps, pe, _key_of(_txt(t))
        return None

    parents = {c: parent(c) for c, _ in cols}
    out = []
    for c, key in cols:
        p = parents[c]
        if p is not None and p[2] in COMPONENTS:
            if _SUBTOTAL.search(_txt(table.rows[hr][c])):
                key = (
                    "total_supplemental"  # 그 머리 칸의 소계 (PWR 'Total(3)') — 다시 더하지 않는다
                )
            elif key is None:
                key = p[2]
        out.append((c, key))
    return hr, out


def _header_raw(table: ParsedTable) -> _Head | None:
    """Year·Total 열이 있는 첫 행 → (행 번호, [(칸 번호, 열 KEY)]) (빈 칸·통화 기호 칸 제외).

    한 줄 머리말이 없으면 여러 줄로 쌓인 머리말(_stacked)을, 그것도 없으면 Year 머리말 없이
    연도만 든 열(_year_gap)을 본다. 한 줄 머리말이 있어도 같은 행의 쌓인 머리말이 같은 열 KEY를
    모두 유지하며 열 KEY를 더 알려 주면 그쪽을 쓴다 (RBLX "Stock / Awards").
    """
    found: list[tuple[int, list[tuple[int, str]]]] = []
    for r, row in enumerate(table.rows):
        found.append((r, [(c, _txt(t)) for c, t in enumerate(row) if _kind(t)]))
    for r, cells in found:
        keys = [_key_of(t) for _, t in cells]
        if "total" in keys and "year" in keys:
            head = list(zip((c for c, _ in cells), keys, strict=True))
            stacked = _stacked(table, r)
            if stacked:
                more = {c: _key_of(t) for c, t in stacked}
                if all(more.get(c) == k for c, k in head if k) and sum(
                    1 for k in more.values() if k
                ) > sum(1 for _, k in head if k):
                    return r, list(more.items())
            return r, head
    for r, _ in found:
        stacked = _stacked(table, r)
        keys = [_key_of(t) for _, t in stacked or []]
        if "total" in keys and "year" in keys:
            return r, [(c, k) for (c, _), k in zip(stacked or [], keys, strict=True)]
    for r, cells in found:
        head = [(c, _key_of(t)) for c, t in cells]
        keys = {k for _, k in head}
        if {"name", "salary", "total"} <= keys and "year" not in keys:
            gap = _year_gap(table, r, head)
            if gap is not None:
                return r, sorted([*head, (gap, "year")])
    for r, cells in found:
        typed = _typed_by_content(table, r, [(c, _key_of(t)) for c, t in cells])
        if typed is not None:
            return r, typed
    return None


def _column_values(table: ParsedTable, r: int, c: int) -> list[str]:
    """머리 칸 (r, c)의 격자 범위 아래 값 칸 글자."""
    grid = table.grid
    if len(grid) != len(table.rows) or len(grid[r]) != len(table.rows[r]):
        return []
    s, e = grid[r][c]
    return [
        _txt(table.rows[i][j])
        for i in range(r + 1, len(table.rows))
        if len(grid[i]) == len(table.rows[i])
        for j, (s2, _) in enumerate(grid[i])
        if s <= s2 < e and _kind(table.rows[i][j]) == "val"
    ]


def _typed_by_content(
    table: ParsedTable, r: int, head: list[tuple[int, str | None]]
) -> list[tuple[int, str | None]] | None:
    """머리말 단어로 Year·Total 열을 못 찾은 SCT 꼴 머리행: 열 내용으로 정한다 (#150).

    - Year: 머리 칸 아래 값이 모두 연도인 열 ("Yr." M&T). 그런 열이 정확히 하나일 때만.
    - Total: KEY를 모르는 열 중 모든 행에서 구성 항목 합계와 같은 열이 정확히 하나일 때만
      ("SEC TOTAL" GE, "SEC Total" | "Adjusted SEC Total" Eversource). SCT 열 순서는 규정상
      (Item 402(c)) Total이 마지막 구성 항목 열이므로 그 오른쪽 열은 보조 합계로 본다.
    머리말 단어 목록을 늘리지 않고, 칸 내용과 합계 항등식으로 검증된 해석만 받는다.
    """
    keys = {k for _, k in head}
    if not {"name", "salary"} <= keys or ("year" in keys and "total" in keys):
        return None
    head = list(head)
    if "year" not in keys:
        years = [
            i
            for i, (c, k) in enumerate(head)
            if k is None
            and (vals := _column_values(table, r, c))
            and all(_YEAR.match(v) or _year_label(v) for v in vals)
        ]
        if len(years) != 1:
            return None
        head[years[0]] = (head[years[0]][0], "year")
    if "total" in keys:
        return head
    if sum(1 for _, k in head if k in COMPONENTS) < _MIN_PARTIAL_COMPONENTS:
        return None  # 합계로 확인할 구성 항목이 모자라다
    salary_at = next(i for i, (_, k) in enumerate(head) if k == "salary")
    fits = []
    for i, (c, k) in enumerate(head):
        if k is not None or i < salary_at:
            continue
        trial = [
            (cc, "total" if j == i else ("total_supplemental" if j > i and kk is None else kk))
            for j, (cc, kk) in enumerate(head)
        ]
        # 한 칸에 여러 해가 쌓인 표(AMGN)도 나눈 뒤 합계를 본다 (머리행 위치는 그대로)
        ex = _parse_rows(_unstack(table)[0], _with_parent_keys(table, (r, trial)))
        summed = [x for x in ex.rows if x.values.get("total") is not None]
        if (
            len(summed) >= 2
            and len(summed) == len(ex.rows)
            and not any("합계" in x or "Total" in x for x in ex.issues)
        ):
            fits.append(trial)
    return fits[0] if len(fits) == 1 else None


# 행 배치: 값 칸 번호 → (머리말 칸 번호, 열 KEY), 각주 마커 칸 → 그 마커가 붙는 값 칸 번호
_Layout = tuple[dict[int, tuple[int, str | None]], dict[int, int]]


def _attach_marks(row: list[str], vals: list[int]) -> dict[int, int] | None:
    marks = {}
    for c in (c for c, t in enumerate(row) if _kind(t) == "mark"):
        left = [v for v in vals if v < c]
        if not left:
            return None
        marks[c] = left[-1]
    return marks


def _grid_layout(table: ParsedTable, head: _Head, r: int) -> _Layout | None:
    """colspan·rowspan을 펼친 격자 위치로 값 칸을 머리말 열에 맞춘다. 못 맞추면 None."""
    hr, cols = head
    grid = table.grid
    if len(grid) != len(table.rows) or any(len(grid[i]) != len(table.rows[i]) for i in (hr, r)):
        return None
    if not grid[r] or grid[r][-1][1] != grid[hr][-1][1]:
        return None  # 행 폭이 다르면 격자가 맞지 않는다 (colspan 없이 '$' 칸만 따로 있는 표 등)
    spans = [(grid[hr][hc], hc, key) for hc, key in cols]
    row = table.rows[r]
    vals = [c for c, t in enumerate(row) if _kind(t) == "val"]
    out: dict[int, tuple[int, str | None]] = {}
    for c in vals:
        start = grid[r][c][0]
        hit = [(hc, key) for (s, e), hc, key in spans if s <= start < e]
        if len(hit) != 1:
            return None  # 머리말 사이 빈 열에 떨어졌다
        out[c] = hit[0]
    for hc, key in set(out.values()):
        same = [c for c in vals if out[c][0] == hc]
        if len(same) > 1 and not _split_by_sub_heads(
            table, hr, hc, key, [grid[r][c][0] for c in same]
        ):
            return None  # 한 열에 값이 둘인데 원문 하위 머리말로 나뉘지 않았다
    marks = _attach_marks(row, vals)
    return None if marks is None else (out, marks)


def _sub_head_rows(table: ParsedTable, hr: int) -> int:
    """머리행 바로 아래 하위 머리말 줄 수: 숫자 없고, 글자 칸이 모두 여러 열에 걸친 구성 항목 머리 칸
    범위 안에 든 줄 (OMC 'Incentive Award' / 'Cash Portion' … / 'RSUs/Options')."""
    rows, grid = table.rows, table.grid
    if len(grid) != len(rows):
        return 0
    heads = [
        (s, e)
        for (s, e), t in zip(grid[hr], rows[hr], strict=False)
        if e - s > 1 and _key_of(_txt(t)) in COMPONENTS
    ]
    n = 0
    for i in range(hr + 1, len(rows)):
        cells = [(g, t) for g, t in zip(grid[i], rows[i], strict=False) if _kind(t) == "val"]
        if (
            len(grid[i]) != len(rows[i])
            or not cells
            or any(_amount(t) is not None for _, t in cells)
            or not all(any(lo <= s and e <= hi for lo, hi in heads) for (s, e), _ in cells)
        ):
            break
        n += 1
    return n


def _split_by_sub_heads(
    table: ParsedTable, hr: int, hc: int, key: str | None, starts: list[int]
) -> bool:
    """머리행 hr의 hc 칸 아래 (숫자 없는) 머리말 줄들에 그 칸 범위 안 하위 머리 칸이 있고,
    값 칸마다 서로 다른 하위 칸 아래에 놓이는지 (OMC 'Incentive Award' → 'Cash Portion' |
    'Value of Long-Term Equity Portion'). 구성 항목 열만."""
    if key not in COMPONENTS:
        return False
    lo, hi = table.grid[hr][hc]
    subs = [  # 머리 칸 전체 폭 줄('Incentive Award')은 빼고
        (s, e)
        for i in range(hr + 1, hr + 1 + _sub_head_rows(table, hr))
        for (s, e), t in zip(table.grid[i], table.rows[i], strict=True)
        if _kind(t) == "val" and lo <= s and e <= hi and (s, e) != (lo, hi)
    ]
    owners = [frozenset(j for j, (s, e) in enumerate(subs) if s <= x < e) for x in starts]
    return all(owners) and all(not a & b for k, a in enumerate(owners) for b in owners[k + 1 :])


def _positional_layout(table: ParsedTable, head: _Head, r: int, carry: bool) -> _Layout | None:
    """값 칸 수가 머리말 칸 수와 같을 때 순서대로 맞춘다 (carry: 이름 칸이 빈 다음 연도 행 허용)."""
    _, cols = head
    row = table.rows[r]
    vals = [c for c, t in enumerate(row) if _kind(t) == "val"]
    if carry and len(vals) == len(cols) - 1 and cols[0][1] == "name":
        cols = cols[1:]
    if len(vals) != len(cols):
        return None
    marks = _attach_marks(row, vals)
    return None if marks is None else (dict(zip(vals, cols, strict=True)), marks)


_BARE_MARK = re.compile(r"^\d{1,2}$")


def _gap_mark_layout(table: ParsedTable, head: _Head, r: int) -> _Layout | None:
    """위 첨자 태그 없이 작은 글씨로만 올린 각주 번호 "5"가 머리말 없는 간격 열에 따로 든 행 (BE).

    격자 맞춤이 실패한 행에서만(순서 맞춤보다 먼저 — 칸 수가 우연히 맞아 연도가 이름 열로 밀리지
    않게), 머리말 열 밖(간격 열)에 떨어진 1~2자리 정수 칸을 바로 왼쪽 값 칸의 각주 마커로 보고
    나머지 값 칸을 격자로 다시 맞춘다. 마커를 빼도 맞지 않으면 None.
    """
    hr, cols = head
    grid, row = table.grid, table.rows[r]
    if len(grid) != len(table.rows) or any(len(grid[i]) != len(table.rows[i]) for i in (hr, r)):
        return None
    spans = [grid[hr][hc] for hc, _ in cols]
    filled = [c for c, t in enumerate(row) if _kind(t)]
    gaps = {
        c
        for c in filled
        if _BARE_MARK.match(_txt(row[c])) and not any(s <= grid[r][c][0] < e for s, e in spans)
    }
    if not gaps:
        return None
    for c in gaps:  # 바로 왼쪽 채워진 칸이 값 칸이어야 마커로 본다
        left = [x for x in filled if x < c]
        if not left or left[-1] in gaps or _kind(row[left[-1]]) != "val":
            return None
    masked = [("" if c in gaps else t) for c, t in enumerate(row)]
    rows = [*table.rows[:r], masked, *table.rows[r + 1 :]]
    lay = _grid_layout(table.model_copy(update={"rows": rows}), head, r)
    if lay is None:
        return None
    out, marks = lay
    for c in gaps:
        marks[c] = max(x for x in out if x < c)
    return out, marks


def _layout(table: ParsedTable, head: _Head, r: int, carry: bool = True) -> _Layout | None:
    return (
        _grid_layout(table, head, r)
        or _gap_mark_layout(table, head, r)
        or _positional_layout(table, head, r, carry)
    )


def _check(row: SctRow, issues: list[str], header_keys: set[str] | None = None) -> None:
    total = row.values.get("total")
    where = f"{row.name} {row.year}"
    if total is None or total.amount is None:
        issues.append(f"{where}: Total 값을 읽지 못함")
        return
    for k, v in row.values.items():
        if v.amount is None and not _DASH.match(_txt(v.raw)):
            issues.append(f"{where}: {k} 칸 숫자 아님 ({v.raw!r})")
    comps = [k for k in COMPONENTS if k in (header_keys or set())]
    if all(k in row.values for k in COMPONENTS):
        comps = COMPONENTS
    elif len(comps) < _MIN_PARTIAL_COMPONENTS:
        return  # 구성 항목이 너무 적게 실린 발췌 표는 합계를 볼 수 없다
    s = sum((row.values[k].amount or 0.0) if k in row.values else 0.0 for k in comps)
    rel = min(_SUM_MAX_TOLERANCE, abs(total.amount) * _SUM_REL_TOLERANCE)
    if abs(s - total.amount) > max(_SUM_TOLERANCE, rel):
        issues.append(f"{where}: 구성 항목 합계 {s:,.0f} ≠ Total {total.amount:,.0f}")


class _Person:
    def __init__(self, lines: list[str], fns: list[str]) -> None:
        self.lines, self.fns = lines, fns
        self.rows: list[SctRow] = []


# 직함 앞에 붙어도 이름으로 보지 않는 수식어
_TITLE_PREFIX = {"senior", "group", "global", "interim", "acting", "co", "deputy", "lead"}
_NAME_WORD = re.compile(r"^(?:[A-Z][\w.'’-]*|Jr\.?|Sr\.?|de|van|von|da|del|la)$")
_QUOTES = "“”\"'‘’()"
# 직함 단어(_TITLE) 앞에 오는 직무 단어 — 사람 이름 단어로 보지 않는다
_TITLE_WORDS = {
    "human", "resources", "affairs", "general", "strategic", "strategy", "development",
    "principal", "financial", "accounting", "operations", "operating", "legal", "technology",
    "information", "administrative", "commercial", "corporate", "business", "marketing",
    "communications", "investor", "relations", "compliance", "people", "product", "revenue",
}  # fmt: skip
_TEXT_ONLY = re.compile(r"^[^\d]*[A-Za-z][^\d]*$")  # 숫자 없는 글자 칸 (직함 줄)


def _starts_with_name(line: str) -> bool:
    """이름 칸이 사람 이름으로 시작하나: 첫 직함 단어 앞(직함 수식어 제외)이 2~5개 이름 꼴 단어."""
    m = _TITLE.search(line)
    words = line[: m.start() if m else None].replace(",", " ").split()
    words = [w for w in words if w.lower().strip(".-") not in _TITLE_PREFIX]
    # 따옴표·괄호로 감싼 별칭("John “Jack” Doe", "(Andy)")도 이름 단어로 본다
    words = [w.strip(_QUOTES) for w in words]
    if any(w.lower() in _TITLE_WORDS for w in words):
        return False  # 줄바꿈된 직함 "Human Resources Officer" (AVY·TREX)
    return 2 <= len(words) <= 5 and all(_NAME_WORD.match(w) for w in words)


def _begins_like_name(line: str) -> bool:
    """사람의 첫 줄이 이름으로 시작하나 (안전망용, 느슨함): 앞 두 단어가 직함 아닌 이름 꼴.

    "Elon Musk Technoking of Tesla"처럼 직함 단어 없는 직함이 붙어도 이름으로 본다.
    """
    words = [w.strip(_QUOTES) for w in line.replace(",", " ").split()[:2]]
    return len(words) == 2 and all(_NAME_WORD.match(w) and not _TITLE.fullmatch(w) for w in words)


# 줄 끝이 쉼표·'&'·'and'·'of'면 직함이 다음 줄로 이어진다 ("Executive Vice President," / "North America", LIN)
_WRAPPED = re.compile(r"(?:,|&|\band|\bof)\s*$", re.IGNORECASE)


def _continues(years: list[int], y: int, line: str, prev: str = "") -> bool:
    """직전 사람의 다음 연도 행인가.

    한 사람의 행은 한 해씩 한 방향(내림차순·오름차순)으로 이어진다. 행이 둘 이상이면 앞 두 행이
    정한 방향으로, 하나뿐이면 ±1년일 때만 이어질 수 있다. 이어질 수 있어도 이름 칸이 사람 이름으로
    시작하면 새 사람이다 — 오름차순 표에서 1년치 임원 다음 임원의 첫 행을 합치지 않는다. 그 밖의
    줄("Technology Officer"·"Architect")은 줄바꿈된 직함으로 본다. 직전 줄(prev)이 이름이 아닌
    직함 줄이고 쉼표·'&'·'and'·'of'로 끝나면 이름처럼 보여도("North America") 그 직함의 이어진
    줄이다. 잘못 나눴거나 합쳤으면
    _parse_table의 '사람마다 최근 연도 행' 검사가 low로 돌린다.
    """
    if not years or y in years:
        return False
    step = y - years[-1]
    if not line and (len(years) < 2 or (step > 0) == (years[1] > years[0])):
        return (
            True  # 이름 칸이 빈 행은 새 사람이 아니다: NEO가 아닌 해를 건너뛴 행 (EL 2025 → 2023)
        )
    if step != (years[1] - years[0] if len(years) >= 2 else step) or abs(step) != 1:
        return False
    if _WRAPPED.search(prev) and _TITLE.search(prev) and not _starts_with_name(prev):
        return True
    return not _starts_with_name(line)


_NUM_TOKEN = re.compile(r"^(?:\$?[\d,]+(?:\.\d+)?|\$?\([\d,]+\)|\$?[—–-]+)$")


def _split_stacked(row: list[str]) -> list[list[str]] | None:
    """한 칸에 여러 해 값이 공백으로 쌓인 행 → 해마다 한 행 (AMGN·FG "2025 2024 2023").

    연도 칸이 정확히 하나(k개 연도)이고, 값 칸마다 숫자·대시 k개일 때만 나눈다. 이름·직함 같은
    글자 칸·빈 칸·마커 칸은 첫 행에 둔다. 그 밖(값·대시 개수가 연도 수와 다름)은 None.
    """
    toks = [_txt(t).split() if _kind(t) == "val" else None for t in row]
    years = [c for c, t in enumerate(toks) if t and len(t) >= 2 and all(_YEAR.match(x) for x in t)]
    if len(years) != 1:
        return None
    k = len(toks[years[0]] or [])
    out = [[""] * len(row) for _ in range(k)]
    for c, t in enumerate(toks):
        if t is not None and len(t) == k and all(_NUM_TOKEN.match(x) for x in t):
            for i in range(k):
                out[i][c] = t[i]
        elif t is None or not any(_NUM_TOKEN.match(x) for x in t):
            out[0][c] = row[c]
        else:
            return None
    return out


def _unstack(table: ParsedTable) -> tuple[ParsedTable, list[int]]:
    """_split_stacked로 나눈 표와 새 행 → 원문 행 번호. 나눌 행이 없으면 표 그대로."""
    rows: list[list[str]] = []
    grid: list[list[tuple[int, int]]] = []
    origin: list[int] = []
    for r, row in enumerate(table.rows):
        parts = _split_stacked(row) or [row]
        rows += parts
        grid += [table.grid[r] if r < len(table.grid) else []] * len(parts)
        origin += [r] * len(parts)
    if len(rows) == len(table.rows):
        return table, origin
    first = {o: i for i, o in reversed(list(enumerate(origin)))}
    refs = [
        f.model_copy(update={"row": first[f.row]}) if f.row in first else f
        for f in table.footnote_refs
    ]
    return table.model_copy(update={"rows": rows, "grid": grid, "footnote_refs": refs}), origin


def _parse_table(table: ParsedTable) -> CompExtraction:
    table, origin = _unstack(table)
    ex = _parse_rows(table)
    for row in ex.rows:  # 값 위치는 원문 행 번호로 (나눈 행의 raw는 그 칸의 해당 해 값)
        for v in row.values.values():
            v.row = origin[v.row]
            for p in v.parts:
                p.row = origin[p.row]
    return ex


def _parse_rows(table: ParsedTable, head: _Head | None = None) -> CompExtraction:
    ex = CompExtraction(table_doc_id=table.doc_id, section=table.section)
    head = head or _header(table)
    if head is None:
        ex.issues.append(f"{table.doc_id}: Year·Total 머리행 없음")
        return ex
    hr, cols = head
    header_keys = {k for _, k in cols if k}
    for hc, _ in cols:
        if _NON_DOLLAR_UNIT.search(table.rows[hr][hc]):
            ex.issues.append(f"{table.doc_id}: 달러 단위가 아닌 열 ({_txt(table.rows[hr][hc])!r})")
    people: list[_Person] = []
    pending: _Person | None = None  # 연도 없이 이름만 있는 행 (다음 행이 직함·값)
    for r in range(hr + 1 + _sub_head_rows(table, hr), len(table.rows)):
        if not any(_kind(t) == "val" for t in table.rows[r]):
            continue  # 값 없는 행: 열 기호 줄 "(a) (b) …"·마커만 있는 줄
        if all(_UNIT_ONLY.match(_txt(t)) for t in table.rows[r] if _kind(t) == "val"):
            continue  # 머리행 아래 단위 줄 "($) ($) (1) …" (JKHY·MKTX, #150)
        lay = _layout(table, head, r, carry=bool(people))
        texts = [_txt(t) for t in table.rows[r] if _kind(t) == "val"]
        title_only = len(texts) == 1 and _TEXT_ONLY.match(texts[0]) and not _DASH.match(texts[0])
        if title_only and "name" not in header_keys:
            # 머리말에 이름 열이 없는 표 (IQV·L): 표 폭 한 줄에 이름·직함만, 아래 행이 연도·값
            c = next(c for c, t in enumerate(table.rows[r]) if _kind(t) == "val")
            pending = pending or _Person([], [])
            pending.lines.append(_MARKERS.sub("", texts[0]).strip())
            pending.fns += _fns(table, (r, c))
            continue
        if lay is None and people and pending is None and title_only:
            people[-1].lines.append(_MARKERS.sub("", texts[0]).strip())  # 직함만 든 짧은 줄 (HALO)
            continue
        if lay is None and people and pending is None and all(_DASH.match(t) for t in texts):
            continue  # 연도 칸까지 대시뿐인 행 = 보수 없는 해 (BMRN "(6)" + '—'), 값이 없다
        if lay is None:
            n = sum(1 for t in table.rows[r] if _kind(t) == "val")
            ex.issues.append(f"{table.doc_id} 행 {r}: 칸 수 {n} ≠ 머리행 {len(cols)}")
            pending = None
            continue
        cells, marks = lay
        line, line_fns, unknown = "", [], []
        vals: dict[str, SctValue] = {}
        for c, (hc, key) in cells.items():
            mk = tuple((r, m) for m, v in marks.items() if v == c)
            if key == "name":
                line = _MARKERS.sub("", _txt(table.rows[r][c])).strip()
                line_fns = _fns(table, (r, c), *mk)
            elif key is None:
                t = _txt(table.rows[r][c])
                if _TEXT_ONLY.match(t) and not _DASH.match(t):
                    line = (
                        f"{line} {_MARKERS.sub('', t).strip()}".strip()
                    )  # 머리말 없는 직함 칸 (R)
                elif _amount(t) is not None or not _DASH.match(t):
                    unknown.append(t)  # 열 KEY를 모르는 칸의 값 → 합계를 믿을 수 없다
            else:
                v = _value(table, r, c, (hr, hc), mk)
                vals[key] = _merge(vals[key], v) if key in vals else v
        year = vals.pop("year", None)
        if year is not None and year.amount is None and (fy := _year_label(year.raw)):
            year = year.model_copy(update={"amount": float(fy)})  # "FY23"·"2022-23" (LOGI·PG)
        if (
            people
            and pending is None
            and not unknown
            and all(_DASH.match(_txt(v.raw)) for v in vals.values())
            and (year is None or year.amount is None or not _starts_with_name(line))
            and not (year is None and not vals and line)
        ):
            # 값 칸이 모두 비었거나 '—'인 행 = 그해 보수가 없는 해 (SWKS 신임·TREX·NTRS): 행을 만들지
            # 않고 줄바꿈된 직함만 직전 사람에게 붙인다 (첫 사람의 행은 그대로 둔다 — TSLA Musk)
            if line:
                people[-1].lines.append(line)
                people[-1].fns += line_fns
            continue
        if year is None and not vals and not unknown and line:
            if pending is None and people and _TITLE.search(line):
                people[-1].lines.append(line)  # 값 행 아래 직함만 있는 줄 (ORCL)
                people[-1].fns += line_fns
                continue
            if pending is None:
                pending = _Person([], [])
            pending.lines.append(line)  # 이름만 있는 줄
            pending.fns += line_fns
            continue
        if year is None or year.amount is None or not 1990 <= year.amount <= 2100:
            ex.issues.append(f"{table.doc_id} 행 {r}: 연도 없음")
            pending = None
            continue
        if unknown:
            ex.issues.append(f"{table.doc_id} 행 {r}: 알 수 없는 열 값 {unknown}")
        y = int(year.amount)
        last = people[-1] if people else None
        years = [x.year for x in last.rows] if last else []
        # 새 사람: 이름만 있는 줄 뒤, 첫 행, 또는 같은 사람으로 이어 볼 수 없는 행
        prev = last.lines[-1] if last and last.lines else ""
        if pending or not _continues(years, y, line, prev):
            last = pending or _Person([], [])
            people.append(last)
            pending = None
        if line:
            last.lines.append(line)  # 같은 사람의 직함 줄
            last.fns += line_fns
        last.rows.append(SctRow(name="", year=y, values=vals))
    # 사람을 잘못 나눴거나 합쳤는지 보는 안전망 (하나라도 걸리면 low):
    # NEO는 모두 최근 연도 행이 있고, 이름 칸 첫 줄이 사람 이름이며, 연도 방향은 표 전체가 같다
    latest = max((x.year for p in people for x in p.rows), default=0)
    steps = {p.rows[1].year > p.rows[0].year for p in people if len(p.rows) >= 2}  # 방향만
    if len(steps) > 1:
        ex.issues.append(f"{table.doc_id}: 사람마다 연도 방향이 다름 (사람 묶기 의심)")
    for person in people:
        name = " ".join(person.lines)
        if latest not in {x.year for x in person.rows}:
            ex.issues.append(
                f"{table.doc_id}: {name or '(이름 없음)'}에 최근 연도 {latest} 행 없음"
            )
        if not person.lines or not _begins_like_name(person.lines[0]):
            ex.issues.append(f"{table.doc_id}: 이름 칸이 사람 이름으로 시작하지 않음 ({name!r})")
        fns = list(dict.fromkeys(person.fns))
        for row in person.rows:
            row.name, row.footnote_doc_ids = name, fns
            _check(row, ex.issues, header_keys)
            ex.rows.append(row)
    if not ex.rows:
        ex.issues.append(f"{table.doc_id}: 데이터 행 없음")
    ex.confidence = "low" if ex.issues else "high"
    return ex


def _sct_like(table: ParsedTable) -> bool:
    head = _header(table)
    return head is not None and {"name", "year", "salary", "total"} <= {k for _, k in head[1]}


def _title_rows(table: ParsedTable) -> str:
    """머리행 위 표 안 줄 글자 — 표 첫 줄에 든 제목 "Summary Compensation Table" (SMR·ORLY)."""
    head = _header(table)
    return " ".join(_txt(t) for row in table.rows[: head[0] if head else 0] for t in row)


def _sct_candidates(parsed: ParsedDef14A) -> list[ParsedTable]:
    """SCT 후보 표: 머리행에 Name·Year·Salary·Total이 있고, 제목이 'Summary Compensation Table'.

    제목은 섹션 헤딩 또는 표 바로 앞 문단(굵지 않은 헤딩)에서 본다. Pro Forma 표는 뺀다.
    제목 없는 비슷한 표는 SCT로 보지 않는다 (섹션 없음 → 게이트 Tier 1).
    """
    heads = {s.doc_id: s.heading for s in parsed.sections}

    def titled(t: ParsedTable) -> bool:
        texts = [heads.get(t.section_doc_id, ""), t.caption, _title_rows(t)]
        return any(_SCT_TITLE.search(x) for x in texts) and not any(
            _PRO_FORMA.search(x) for x in texts
        )

    return [t for t in parsed.tables if _sct_like(t) and titled(t)]


def _anchored_untitled(
    parsed: ParsedDef14A,
) -> tuple[list[ParsedTable], list[CompExtraction]] | None:
    """제목('Summary Compensation Table')을 못 찾았을 때: SCT 꼴 표 중 XBRL PEO 총보수와 맞는 행이
    있는 표 (제목이 "2024 Summary Compensation"인 PACCAR, 표 앞 제목이 없는 MPC).

    제목 대신 법정 XBRL 값이 그 표가 SCT임을 보인다. Pro Forma·가정 표는 뺀다.
    """
    heads = {s.doc_id: s.heading for s in parsed.sections}
    tables, results = [], []
    for t in parsed.tables:
        texts = [heads.get(t.section_doc_id, ""), t.caption, _title_rows(t)]
        if not _sct_like(t) or any(_PRO_FORMA.search(x) for x in texts):
            continue
        ex = _parse_table(t)
        if anchor_peo_rows(ex, parsed):
            tables.append(t)
            results.append(ex)
    return (tables, results) if tables else None


def _rank(ex: CompExtraction) -> tuple[int, int]:
    return (max((r.year for r in ex.rows), default=0), len(ex.rows))


def extract_sct(parsed: ParsedDef14A, fallback: CompFallback | None = None) -> CompExtraction:
    """SCT 표를 찾아 추출. 후보가 여럿이면 가장 최근 연도(같으면 행이 많은) 표.

    low confidence면 폴백을 한 번 시도한다.
    """
    tables = _sct_candidates(parsed) or parsed.tables_in("SCT")
    if not tables:
        anchored = _anchored_untitled(parsed)
        if anchored is None:
            return CompExtraction(issues=["Summary Compensation Table 섹션·표 없음"])
        tables, results = anchored
    else:
        results = [_parse_table(t) for t in tables]
    with_rows = [x for x in results if x.rows]
    ex = max(with_rows, key=_rank) if with_rows else results[0]
    if ex.confidence == "low" and fallback is not None:
        table = next(t for t in tables if t.doc_id == ex.table_doc_id)
        alt = fallback.extract(table)
        if alt is not None and alt.rows:
            return alt
    return ex


_HONORIFIC = {"mr", "mrs", "ms", "dr", "miss", "mx", "jr", "sr", "ii", "iii", "iv", "md", "phd"}
_PAREN = re.compile(r"\([^)]*\)")
_SENTENCE_WORDS = 6  # PeoName 단어가 이보다 많으면 이름이 아닌 설명 문장으로 본다


# 소문자 사이 대문자 I는 산세리프에서 l과 같아 원문이 섞어 쓴다: SCT "Mclnerney" ↔ PeoName
# "McInerney" (V). 양쪽을 같은 l로 바꿔 맞춘다 (대문자로만 쓴 이름은 건드리지 않는다)
_MID_I = re.compile(r"(?<=[a-z])I(?=[a-z])")


def _name_tokens(name: str) -> list[str]:
    # 악센트를 뗀다: XBRL 멤버 이름 StephaneDeLaFaverie ↔ SCT "Stéphane de La Faverie" (EL)
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    plain = _MID_I.sub("l", plain)
    words = re.findall(r"[a-z]+(?:['’-][a-z]+)*", plain.lower())
    return [w for w in words if w not in _HONORIFIC]


def peo_name_matches(peo_name: str, row_name: str) -> bool:
    """XBRL ecd:PeoName("Mr. Ricks", "Lisa Su")이 SCT 이름 칸("David A. Ricks")과 같은 사람인가.

    PeoName의 경칭·한 글자 이니셜을 뺀 단어가 모두 이름 칸 단어에 있어야 한다
    (성만 쓴 "Mr. Ricks"도 성으로 맞춘다). 괄호 덧말 "(former)"은 뺀다. 그 밖에 둘 중 하나면 같다:
    - 이름 칸이 "경칭 + 성"으로 시작하고("Mr. Tanner", HSY) 그 성이 PeoName의 마지막 단어
    - PeoName이 이름이 아닌 설명 문장이고(APD "Reflects compensation for our Chief Executive
      Officer, Eduardo Menezes, who …") 이름 칸의 사람 이름(직함 앞 단어 2개 이상)이 모두 문장에 있음
    """
    want = [w for w in _name_tokens(_PAREN.sub(" ", peo_name)) if len(w) > 1]
    have = set(_name_tokens(row_name))
    if not want:
        return False
    m = _TITLE.search(row_name)
    person = row_name[: m.start() if m else None].replace(",", " ").replace(";", " ").split()
    names = _name_tokens(" ".join(person))
    if len(want) == 1 and len(names) >= 2 and want[0] == names[0] and want[0] not in names[1:]:
        # 성 하나만 쓴 PeoName이 이름 칸의 이름(first name)과만 같다: 전임 PEO "Kelly"(Alfred F.
        # Kelly) ↔ "Kelly Mahon Tullier" (V)는 다른 사람
        return False
    if all(w in have for w in want):
        return True
    if len(person) >= 2 and person[0].lower().rstrip(".") in _HONORIFIC:
        # "Ms. Buck Special Advisor" — 직함 단어가 늦게 나와도 경칭 바로 뒤 단어가 성
        return person[1].lower() == want[-1]
    return len(want) > _SENTENCE_WORDS and len(names) >= 2 and all(w in want for w in names)


def fiscal_year_of(end: str) -> int | None:
    """회계연도 끝 날짜(YYYY-MM-DD…)의 회계연도.

    52/53주 회계연도는 12월 마지막 토요일 근처에 끝나 1월 첫 주로 넘어가기도 한다
    (EXEL FY2025 = 2025-01-04~2026-01-02). 1월 1~7일에 끝나면 앞 해의 회계연도로 본다.
    """
    try:
        d = date.fromisoformat(end[:10])
    except ValueError:
        return None
    return d.year - 1 if d.month == 1 and d.day <= 7 else d.year


def _fiscal_year(ctx: Any) -> int | None:
    """1년짜리 기간 context의 끝 연도 (여러 해에 걸친 context는 연도를 정하지 않는다)."""
    if ctx is None or not ctx.end_date:
        return None
    try:
        end = date.fromisoformat(ctx.end_date)
        start = date.fromisoformat(ctx.start_date) if ctx.start_date else None
    except ValueError:
        return None
    if start is not None and not 300 <= (end - start).days <= 400:
        return None
    return fiscal_year_of(ctx.end_date)


PEO_TOTAL_TAG = "ecd:PeoTotalCompAmt"
XBRL_TOLERANCE_USD = 1000.0  # $1,000 초과 차이면 대조 실패
XBRL_ROUNDING_CAP = 0.005  # 반올림 허용치 상한: 값의 0.5% (decimals 오태그로 아무 값이나 맞지 않게)


def xbrl_tolerance(fact: XbrlFact | None) -> float:
    """대조 허용치: $1,000, XBRL 사실이 반올림 정밀도를 밝히면(decimals=-5 → 10만 단위) 그 반 단위.

    DKNG: SCT 22,621,941 ↔ XBRL 22,600,000 (decimals=-5). 공시가 밝힌 정밀도 안이면 같은 값 (#150).
    decimals를 잘못 단 사실(-6·-9)로 큰 차이가 맞지 않게 값의 0.5%를 넘지 않는다.
    """
    if fact is None or fact.value is None:
        return XBRL_TOLERANCE_USD
    try:
        d = int(fact.decimals) if fact.decimals not in (None, "INF") else None
    except ValueError:
        d = None
    if d is None or d >= 0:
        return XBRL_TOLERANCE_USD
    cap = XBRL_ROUNDING_CAP * abs(fact.value)
    return max(XBRL_TOLERANCE_USD, min(0.5 * 10 ** (-d), cap))


def _precision(fact: XbrlFact) -> float:
    if fact.decimals in (None, "INF"):
        return float("inf")
    try:
        return float(fact.decimals)
    except ValueError:
        return float("-inf")


_PeoFacts = dict[int, dict[str | None, list[XbrlFact]]]


def _peo_total_facts(parsed: ParsedDef14A) -> _PeoFacts:
    """회계연도 → (IndividualAxis 멤버 또는 None) → 값 있는 ecd:PeoTotalCompAmt 사실.

    0·nil은 '그해 PEO 아님(N/A)'이라 뺀다. IndividualAxis 말고 다른 차원이 붙은 사실도 뺀다.
    """
    out: _PeoFacts = {}
    for f in parsed.facts:
        if f.name != PEO_TOTAL_TAG or not f.value:
            continue
        ctx = parsed.contexts.get(f.context_ref)
        year = _fiscal_year(ctx)
        if ctx is None or year is None:
            continue
        if ctx.dims and not (
            len(ctx.dims) == 1 and next(iter(ctx.dims)).endswith(":IndividualAxis")
        ):
            continue
        member = next(iter(ctx.dims.values())) if ctx.dims else None
        out.setdefault(year, {}).setdefault(member, []).append(f)
    return out


def _peo_values(
    groups: dict[str | None, list[XbrlFact]],
) -> list[tuple[str | None, list[XbrlFact]]] | None:
    """그해 PEO별 (멤버, 사실들 — 가장 정밀한 사실이 첫째). 누구 값인지 정할 수 없으면 None.

    - 같은 PEO의 중복 사실(표마다 반올림만 다름, Booz Allen 15,594,000 / 15,593,759)은 가장 정밀한
      사실 값의 허용치 안이어야 한다.
    - 멤버 사실과 차원 없는 사실이 함께 있으면, 차원 없는 사실은 어느 멤버 값의 되풀이일 때만 버린다.
    """
    out = []
    for member, facts in groups.items():
        facts = sorted(facts, key=_precision, reverse=True)
        best = facts[0]
        if any(abs((f.value or 0) - (best.value or 0)) > xbrl_tolerance(f) for f in facts[1:]):
            return None
        out.append((member, facts))
    members = [x for x in out if x[0] is not None]
    plain = [x for x in out if x[0] is None]
    if members and plain:
        values = [m[1][0].value or 0 for m in members]
        if any(
            not any(abs((f.value or 0) - v) <= xbrl_tolerance(f) for v in values)
            for f in plain[0][1]
        ):
            return None
        out = members
    return out


def _merge_same_person(anchors: list[PeoAnchor]) -> list[PeoAnchor] | None:
    """같은 행을 가리킨 멤버들: 값이 같으면 한 사람을 두 멤버로 태그한 것 (MDT MarthaMember·
    GeoffMarthaMember 20,084,630) → 하나로. 값이 다른데 같은 행이면 정할 수 없다 (None)."""
    by_row: dict[int, PeoAnchor] = {}
    for a in anchors:
        seen = by_row.get(id(a.row))
        if seen is None:
            by_row[id(a.row)] = a
        elif abs((seen.facts[0].value or 0) - (a.facts[0].value or 0)) > xbrl_tolerance(a.facts[0]):
            return None
    return list(by_row.values())


def _named_peo_elsewhere(
    parsed: ParsedDef14A, year: int, rows: list[SctRow], anchors: list[PeoAnchor]
) -> bool:
    """XBRL이 그해 PEO로 이름 붙인 사람(ecd:PeoName)이 값으로 찾은 행이 아닌 다른 SCT 행과 맞는가.

    이름은 PEO를 찾는 데 쓰지 않고 모순을 잡는 데만 쓴다: 어느 행과도 맞지 않는 이름은 표기 차이
    ("Badri"·"Andrew")로 보고 넘기지만, 다른 사람 행과 맞으면 값과 이름이 서로 다른 사람을 가리킨다
    (OSCR Schlosser 0 태그, SNOW Ramaswamy 값 없음) → 정하지 않는다.
    """
    zero = _zero_members(parsed, year)
    names = []
    for f in parsed.facts:
        if f.name != "ecd:PeoName" or not f.text:
            continue
        ctx = parsed.contexts.get(f.context_ref)
        if ctx is None or _fiscal_year(ctx) != year:
            continue
        if "NonPeo" in ctx.dims.get("ecd:ExecutiveCategoryAxis", ""):
            continue
        if next(iter(ctx.dims.values()), None) in zero:
            continue  # 그해 0으로 태그된 전임·후임 PEO(LUV Kelly)의 이름은 그해 PEO가 아니다
        names.append(f.text)
    anchored = {id(a.row) for a in anchors}
    return any(
        id(r) not in anchored and any(peo_name_matches(n, r.name) for n in names) for r in rows
    )


def _zero_members(parsed: ParsedDef14A, year: int) -> set[str]:
    """그해 ecd:PeoTotalCompAmt가 모두 0인 IndividualAxis 멤버 (그해 PEO 아님으로 태그)."""
    seen: dict[str, bool] = {}
    for f in parsed.facts:
        if f.name != PEO_TOTAL_TAG:
            continue
        ctx = parsed.contexts.get(f.context_ref)
        if ctx is None or _fiscal_year(ctx) != year or len(ctx.dims) != 1:
            continue
        axis, member = next(iter(ctx.dims.items()))
        if axis.endswith(":IndividualAxis"):
            seen[member] = seen.get(member, True) and f.value == 0
    return {m for m, z in seen.items() if z}


def _nil_members(parsed: ParsedDef14A, year: int) -> bool:
    """그해 ecd:PeoTotalCompAmt가 모두 nil인 IndividualAxis 멤버가 있는가."""
    seen: dict[str, bool] = {}
    for f in parsed.facts:
        if f.name != PEO_TOTAL_TAG:
            continue
        ctx = parsed.contexts.get(f.context_ref)
        if ctx is None or _fiscal_year(ctx) != year or len(ctx.dims) != 1:
            continue
        axis, member = next(iter(ctx.dims.items()))
        if axis.endswith(":IndividualAxis"):
            seen[member] = seen.get(member, True) and f.value is None
    return any(seen.values())


def _row_matching(rows: list[SctRow], fact: XbrlFact) -> list[SctRow]:
    tol = xbrl_tolerance(fact)
    return [
        r
        for r in rows
        if (t := r.values.get("total")) is not None
        and t.amount is not None
        and abs(t.amount - (fact.value or 0)) <= tol
    ]


class PeoAnchor(BaseModel):
    """XBRL 값으로 찾은 PEO 한 명: SCT 행, IndividualAxis 멤버(없으면 None), 그해 사실(가장 정밀한 것이 첫째)."""

    model_config = {"arbitrary_types_allowed": True}
    row: SctRow
    member: str | None
    facts: list[XbrlFact]
    xbrl_year: int


def anchor_peo_rows(ex: CompExtraction, parsed: ParsedDef14A) -> list[PeoAnchor] | None:
    """XBRL ecd:PeoTotalCompAmt 값으로 SCT의 PEO 행을 찾는다.

    PVP 표의 'SCT Total for PEO'는 규정상(Item 402(v)) SCT Total과 같은 값이라, 이름 표기
    ("Badri"↔"Badrinarayanan", "John"↔"J.")나 연도 표기에 기대지 않고 행을 정할 수 있다.
    XBRL 최근 회계연도의 PEO마다 SCT 최근 연도 행 중 Total이 허용치 안에서 맞는 행이 정확히 하나여야
    한다. 1~2월에 끝나는 52/53주 회계연도를 시작 연도로 부르는 공시(lululemon·Ross: 2025-02-01에 끝난
    해 = SCT '2024')는 XBRL 연도가 하나 크다 — 그때는 전년 값도 같은 사람의 SCT 전년 행과 맞아야
    한다 (연도 정렬 확인). 정할 수 없으면 None (이름 기준 방식으로 넘어간다).
    값으로 행을 고르므로 이 행의 Total 대조는 자명하다 — 추출 검증은 구성 항목 합계(_check)가 맡는다.
    """
    if not ex.rows:
        return None
    by_year = _peo_total_facts(parsed)
    if not by_year:
        return None
    latest = max(by_year)
    if _nil_members(parsed, latest):
        return None  # 값이 nil인 PEO 멤버: 일부 기간 PEO였을 수 있다 (SNOW) → 이름 기준 방식이 판단
    ys = max(r.year for r in ex.rows)
    offset = latest - ys
    if offset not in (0, 1):
        return None
    reps = _peo_values(by_year[latest])
    if not reps:
        return None
    rows = [r for r in ex.rows if r.year == ys]
    anchors = []
    for member, facts in reps:
        hit = _row_matching(rows, facts[0])
        if len(hit) != 1:
            return None
        anchors.append(PeoAnchor(row=hit[0], member=member, facts=facts, xbrl_year=latest))
    anchors = _merge_same_person(anchors)
    if anchors is None:
        return None
    if _named_peo_elsewhere(parsed, latest, rows, anchors):
        return None
    if offset and not _prior_year_agrees(ex, by_year.get(ys, {}), anchors, ys):
        return None
    return anchors


def _prior_year_agrees(
    ex: CompExtraction, prior: dict[str | None, list[XbrlFact]], anchors: list[PeoAnchor], ys: int
) -> bool:
    """연도 표기가 하나 어긋난 공시: 적어도 한 PEO의 XBRL 전년 값이 그 사람 SCT 전년 행과 맞고,
    어긋나는 PEO는 없다."""
    agreed = False
    for a in anchors:
        prev_facts = prior.get(a.member)
        prev_row = next((r for r in ex.rows if r.name == a.row.name and r.year == ys - 1), None)
        if not prev_facts or prev_row is None:
            continue
        if not _row_matching([prev_row], prev_facts[0]):
            return False
        agreed = True
    return agreed


def peo_rows(ex: CompExtraction, parsed: ParsedDef14A) -> list[SctRow]:
    """PEO로 보이는 SCT 행 중 최근 연도 행 전부 (같은 해 PEO가 여럿이면 여럿, #85).

    XBRL PEO 총보수 값으로 행을 정할 수 있으면 그 행(anchor_peo_rows). 아니면
    PEO는 XBRL ecd:PeoName, 없으면 CEO 직함으로만 찾는다. ecd:PeoName은 "Mr. Cook"·"Lisa Su"처럼
    줄여 쓰므로 경칭·이니셜을 뺀 단어가 모두 SCT 이름에 있으면 같은 사람으로 본다.
    PeoName context의 회계연도가 SCT 행 연도와 같으면 그 해 이름만 쓴다.
    """
    anchors = anchor_peo_rows(ex, parsed)
    if anchors:
        return [a.row for a in anchors]
    amt_years_by_indiv: dict[str, set[int]] = {}
    for f in parsed.facts:
        if f.name != "ecd:PeoTotalCompAmt":
            continue
        ctx = parsed.contexts.get(f.context_ref)
        indiv = ctx.dims.get("ecd:IndividualAxis") if ctx else None
        year = _fiscal_year(ctx)
        if indiv and year and f.value:  # 0·nil(N/A 칸)은 그 해 PEO가 아니다
            amt_years_by_indiv.setdefault(indiv, set()).add(year)

    names: list[str] = []
    by_year: dict[int, list[str]] = {}
    for f in parsed.facts:
        if f.name != "ecd:PeoName" or not f.text:
            continue
        ctx = parsed.contexts.get(f.context_ref)
        if ctx and "NonPeo" in ctx.dims.get("ecd:ExecutiveCategoryAxis", ""):
            continue  # PeoName 태그를 PEO 아닌 NEO에도 쓴 공시 (AAPL)
        names.append(f.text)
        indiv = ctx.dims.get("ecd:IndividualAxis") if ctx else None
        if indiv and indiv in amt_years_by_indiv:
            for y in amt_years_by_indiv[indiv]:
                by_year.setdefault(y, []).append(f.text)
            continue
        year = _fiscal_year(ctx)
        if year:
            by_year.setdefault(year, []).append(f.text)
    rows = [
        r
        for r in ex.rows
        if (
            any(peo_name_matches(n, r.name) for n in by_year.get(r.year, names))
            if names
            else _PEO.search(r.name)
        )
    ]
    year = max((r.year for r in rows), default=None)
    return [r for r in rows if r.year == year]


def peo_total(ex: CompExtraction, parsed: ParsedDef14A) -> SctValue | None:
    """PEO의 최근 연도 Total (peo_rows). 같은 해 PEO가 여럿이면 고르지 않고 None."""
    latest = peo_rows(ex, parsed)
    if len({r.name for r in latest}) != 1:
        return None  # 같은 해 PEO가 여럿이면 고르지 않는다
    return latest[0].values.get("total")


def peo_pay_yoy(ex: CompExtraction, parsed: ParsedDef14A) -> dict[str, Any]:
    """같은 PEO의 연속 2개년 Total → ceo_pay_prev/curr_usd·ceo_pay_yoy_pct (L2-COMP-01, #72).

    신뢰도가 낮거나, PEO가 바뀌었거나(이름 불일치), 전년 값이 없거나 0 이하면 빈 dict.
    """
    if ex.confidence != "high":
        return {}
    curr = peo_total(ex, parsed)
    if curr is None or curr.amount is None:
        return {}
    curr_row = next(r for r in ex.rows if r.values.get("total") is curr)
    prev_row = next(
        (r for r in ex.rows if r.name == curr_row.name and r.year == curr_row.year - 1), None
    )
    prev = prev_row.values.get("total") if prev_row else None
    if prev is None or prev.amount is None or prev.amount <= 0:
        return {}
    return {
        "ceo_pay_curr_usd": curr.amount,
        "ceo_pay_prev_usd": prev.amount,
        "ceo_pay_yoy_pct": round((curr.amount - prev.amount) / prev.amount * 100, 2),
        "ceo_pay_sources": [
            {
                "year": curr_row.year,
                "doc_id": curr.doc_id,
                "section": curr.section,
                "row": curr.row,
                "col": curr.col,
            },
            {
                "year": prev_row.year,
                "doc_id": prev.doc_id,
                "section": prev.section,
                "row": prev.row,
                "col": prev.col,
            },
        ],
    }


_CO_TSR = "ecd:TotalShareholderRtnAmt"
_PEER_TSR = "ecd:PeerGroupTotalShareholderRtnAmt"


def pvp_tsr(parsed: ParsedDef14A, year: int | None) -> dict[str, Any]:
    """PvP 표의 차원 없는 누적 TSR($100 투자 기준) → company_tsr_pct·peer_median_tsr_pct (#133).

    year(peo_pay_yoy 기준 연도)에 두 태그가 다 있으면 그해, 없으면 둘 다 있는 최신 회계연도.
    같은 회계연도에 사실이 여럿이면 end_date가 늦은 것. 둘 중 하나라도 없으면 빈 dict.
    PvP 피어 TSR은 피어그룹 지수 수익률이다(중앙값 아님) — 키 이름은 tier_engine 입력에 맞춘다.
    """
    found: dict[str, dict[int, tuple[str, XbrlFact]]] = {_CO_TSR: {}, _PEER_TSR: {}}
    for f in parsed.ecd_facts():
        ctx = parsed.contexts.get(f.context_ref)
        if f.name not in found or f.value is None or ctx is None or ctx.dims:
            continue
        end = (ctx.end_date or ctx.instant or "").strip()
        fy = fiscal_year_of(end)
        if fy is None:
            continue
        prev = found[f.name].get(fy)
        if prev is None or end > prev[0]:
            found[f.name][fy] = (end, f)
    years = set(found[_CO_TSR]) & set(found[_PEER_TSR])
    if not years:
        return {}
    fy = year if year in years else max(years)
    co, peer = found[_CO_TSR][fy][1], found[_PEER_TSR][fy][1]
    return {
        "company_tsr_pct": round(co.value - 100.0, 2),
        "peer_median_tsr_pct": round(peer.value - 100.0, 2),
        "tsr_sources": [
            {
                "tag": f.name,
                "context_ref": f.context_ref,
                "end_date": end,
                "fiscal_year": fy,
                "raw_value": f.value,
                "doc_id": f.doc_id,
                "section": f.section,
                "row": f.row,
                "col": f.col,
            }
            for end, f in (found[_CO_TSR][fy], found[_PEER_TSR][fy])
        ],
    }


def enrich_say_on_pay(agenda: AgendaItem, parsed: ParsedDef14A, ex: CompExtraction) -> AgendaItem:
    """보수 안건에 SCT 추출 결과·레드 플래그(CDA·SCT 각주 원문)·원문 ID를 붙인 사본."""
    hits = []
    # CD&A 본문은 굵은 소제목으로 잘게 나뉘므로 하위 섹션까지 각자의 doc_id로 본다 (#86)
    for cda in parsed.section_span("CDA"):
        hits += detect_red_flags(cda.text, doc_id=cda.doc_id, section=cda.name)
    for fn in (f for f in parsed.footnotes if f.owner_doc_id == ex.table_doc_id):
        hits += detect_red_flags(fn.text, doc_id=fn.doc_id, section=fn.section)
    peo = peo_total(ex, parsed)
    facts = dict(agenda.extracted_facts)
    yoy = peo_pay_yoy(ex, parsed)
    facts.update(yoy)
    yoy_year = yoy["ceo_pay_sources"][0]["year"] if yoy else None
    anchors = anchor_peo_rows(ex, parsed) if yoy else None
    if anchors:
        # TSR은 XBRL 회계연도로 찾는다: 1~2월 결산 공시는 SCT '2025' = XBRL 2026 (lululemon·Ross)
        yoy_year = anchors[0].xbrl_year
    facts.update(pvp_tsr(parsed, yoy_year))
    facts["sct"] = {
        "confidence": ex.confidence,
        "source": ex.source,
        "issues": ex.issues,
        "peo_total_usd": peo.amount if peo else None,
        "doc_ids": ex.doc_ids(),
        "extraction": ex.model_dump(),
    }
    sources = [*agenda.source_doc_ids, *ex.doc_ids()[:1], *(h.doc_id for h in hits if h.doc_id)]
    return agenda.model_copy(
        update={
            "extracted_facts": facts,
            "detected_red_flags": sorted({*agenda.detected_red_flags, *detected_flag_ids(hits)}),
            "source_doc_ids": list(dict.fromkeys(sources)),
        }
    )


class JsonExtractor(Protocol):
    """RealAgentLLMClient.extract_json과 같은 모양 (llm/은 여기서 import하지 않는다)."""

    def extract_json(self, system_prompt: str, user_prompt: str, **kwargs: Any) -> dict: ...


_SYSTEM = (
    "You extract a Summary Compensation Table. Reply JSON only: "
    '{"rows":[{"name":[row,col],"year":[row,col],"values":{"<column key>":[amount,row,col]}}]}. '
    f"Column keys: {', '.join(k for k, _ in COLUMNS[2:])}. "
    "row/col are the [r][c] indexes of the source cell (name, year, amount). Never invent values."
)


def _row_keys(table: ParsedTable, head: _Head, r: int) -> dict[int, tuple[int, str | None]]:
    """행 r의 칸 번호 → (머리말 칸 번호, 열 KEY). _parse_table과 같은 위치 맞춤, 안 맞으면 빈 dict."""
    hr, _ = head
    if not hr < r < len(table.rows):
        return {}
    lay = _layout(table, head, r)
    return lay[0] if lay else {}


def _cell(table: ParsedTable, rc: Any) -> tuple[int, int, str]:
    r, c = int(rc[0]), int(rc[1])
    if not (0 <= r < len(table.rows) and 0 <= c < len(table.rows[r])):
        raise ValueError(f"원문에 없는 칸 [{r}][{c}]")
    return r, c, table.rows[r][c]


class MiniJsonFallback:
    """mini LLM 폴백. 이름·연도·값마다 [r][c] 원문 칸과 그 칸의 머리말 열을 다시 확인해 받는다.

    숫자가 원문 칸과 다르거나, 칸의 머리말 열 KEY가 답의 KEY와 다르면 None(파서 결과 유지).
    머리행을 못 찾아 열 KEY를 확인할 수 없으면 결과를 low confidence로 둔다.
    """

    def __init__(self, client: JsonExtractor) -> None:
        self.client = client

    def extract(self, table: ParsedTable) -> CompExtraction | None:
        grid = json.dumps(table.rows, ensure_ascii=False)
        try:
            data = self.client.extract_json(_SYSTEM, f"table_doc_id={table.doc_id}\ncells={grid}")
        except Exception:  # noqa: BLE001 — LLM·네트워크·JSON 오류 → 파서 결과(low) 유지
            return None
        ex = CompExtraction(table_doc_id=table.doc_id, section=table.section, source="mini")
        head = _header(table)
        if head is None:
            ex.issues.append(f"{table.doc_id}: 머리행 없음 — 열 KEY 확인 불가")

        def key_of(r: int, c: int) -> tuple[int, str | None] | None:
            return _row_keys(table, head, r).get(c) if head else None

        def key_ok(r: int, c: int, key: str) -> bool:
            return head is None or (key_of(r, c) or (-1, None))[1] == key

        try:
            for item in data["rows"]:
                nr, nc, raw_name = _cell(table, item["name"])
                yr, yc, raw_year = _cell(table, item["year"])
                name = _MARKERS.sub("", raw_name).strip()
                year = parse_number(raw_year)
                if not name or year is None or year != int(year) or not 1990 <= year <= 2100:
                    return None  # 원문 칸이 이름·연도가 아님
                if not (key_ok(nr, nc, "name") and key_ok(yr, yc, "year")):
                    return None
                vals = {}
                for key, (amount, r, c) in item["values"].items():
                    r, c, _ = _cell(table, (r, c))
                    if key not in _VALUE_KEYS or r != yr or not key_ok(r, c, key):
                        return None  # 다른 행이거나, 숫자는 같아도 다른 열(라벨 틀림)
                    hk = key_of(r, c)
                    v = _value(table, r, c, (head[0], hk[0]) if head and hk else (-1, -1))
                    if v.amount is None or abs(v.amount - float(amount)) > _SUM_TOLERANCE:
                        return None  # 원문 칸에 없는 값
                    vals[key] = v
                fns = _fns(table, (nr, nc))
                ex.rows.append(SctRow(name=name, year=int(year), values=vals, footnote_doc_ids=fns))
        except (KeyError, TypeError, ValueError, IndexError):
            return None
        for row in ex.rows:
            _check(row, ex.issues)
        ex.confidence = "low" if ex.issues else "high"
        return ex
