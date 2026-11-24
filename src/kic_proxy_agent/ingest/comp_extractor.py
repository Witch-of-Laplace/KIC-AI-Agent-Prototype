"""Block 3 보수 표(SCT) 추출 + Inline XBRL 대조 (이슈 #13).

- 결정론 추출: 헤더 행에서 열 이름을 정규식으로 찾고, 데이터 행의 '$'만 든 칸·빈 칸을 건너뛴
  나머지 칸을 순서대로 짝짓는다. 이름 칸이 빈 다음 연도 행은 위 이름을 이어 쓴다.
- 값마다 원문 위치(doc_id·section·row·col)와 열 머리·셀 각주 ID를 붙인다.
- 열 수 불일치·읽을 수 없는 칸·total 없음·항목 합계와 total이 $1,000 넘게 다르면 confidence="low".
- 폴백(mini 등)은 결정론 결과가 low일 때만 부르고, 표 셀에 실제로 있는 숫자만 받는다.
원문에 없는 값은 만들지 않는다 (대시 칸은 값 없음).
"""

from __future__ import annotations

import re
from typing import Any, Protocol

from pydantic import BaseModel, Field

from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, ParsedTable, parse_number
from kic_proxy_agent.schemas import XBRLReconciliation

TOLERANCE_USD = 1000.0  # 품질 게이트와 같은 기준: $1,000 초과 차이면 실패
_TEXT_FIELDS = {"name", "position"}
_COLUMNS: list[tuple[str, re.Pattern[str]]] = [
    ("name", re.compile(r"\bname\b")),
    ("position", re.compile(r"position|title")),
    ("year", re.compile(r"\byear\b")),
    ("pension_nqdc", re.compile(r"pension|nonqualified|non-qualified|deferred")),
    ("non_equity", re.compile(r"non-?\s?equity")),
    ("stock_awards", re.compile(r"stock award")),
    ("option_awards", re.compile(r"option award")),
    ("bonus", re.compile(r"bonus")),
    ("salary", re.compile(r"salary")),
    ("all_other", re.compile(r"all other")),
    ("total", re.compile(r"\btotal\b")),
]
_YEAR = re.compile(r"^(19|20)\d{2}$")
_DASH = re.compile(r"^[\s$]*[—–\-]+[\s*†‡§]*(\(\d{1,2}\))?$")
_CEO = re.compile(r"chief executive|\bceo\b|principal executive", re.IGNORECASE)


class CompValue(BaseModel):
    field: str
    value: float
    doc_id: str
    section: str
    row: int
    col: int
    footnote_doc_ids: list[str] = Field(default_factory=list)


class SctRow(BaseModel):
    name: str
    year: int
    row: int
    values: dict[str, CompValue] = Field(default_factory=dict)
    confidence: str = "high"  # "high" | "fallback" | "low"
    issues: list[str] = Field(default_factory=list)


class SctExtraction(BaseModel):
    table_doc_id: str | None = None
    rows: list[SctRow] = Field(default_factory=list)


class CompTableFallback(Protocol):
    """mini 모델 등 폴백. 반환: [{"name": str, "year": int, "values": {열: 숫자}}]."""

    def extract_sct(self, table: ParsedTable) -> list[dict[str, Any]]: ...


def _field(header: str) -> str | None:
    low = header.lower()
    return next((f for f, pat in _COLUMNS if pat.search(low)), None)


def _header(table: ParsedTable) -> tuple[int, list[tuple[str, int]]] | None:
    for r, row in enumerate(table.rows):
        cols = [(_field(t), c) for c, t in enumerate(row) if t and t != "$"]
        names = [f for f, _ in cols]
        if "year" in names and "total" in names and None not in names:
            return r, [(f, c) for f, c in cols if f]
    return None


def _check(row: SctRow) -> None:
    total = row.values.get("total")
    if total is None:
        row.issues.append("total 없음")
    else:
        parts = sum(v.value for k, v in row.values.items() if k != "total")
        if abs(parts - total.value) > TOLERANCE_USD:
            row.issues.append(f"항목 합계 {parts:,.0f} ≠ total {total.value:,.0f}")
    if row.issues:
        row.confidence = "low"


def extract_sct(parsed: ParsedDef14A, fallback: CompTableFallback | None = None) -> SctExtraction:
    """SCT 섹션의 첫 보수 표에서 임원·연도별 보수를 뽑는다 (못 찾으면 빈 결과)."""
    found = next(((t, h) for t in parsed.tables_in("SCT") if (h := _header(t))), None)
    if found is None:
        return SctExtraction()
    table, (hdr_row, hdr) = found
    fns: dict[tuple[int, int], list[str]] = {}
    for ref in table.footnote_refs:
        fns.setdefault((ref.row, ref.col), []).append(ref.footnote_doc_id)
    text_n = sum(1 for f, _ in hdr if f in _TEXT_FIELDS)
    value_cols = [(f, c) for f, c in hdr if f not in _TEXT_FIELDS and f != "year"]

    def make(field: str, value: float, r: int, c: int, hcol: int | None) -> CompValue:
        ids = (fns.get((hdr_row, hcol), []) if hcol is not None else []) + fns.get((r, c), [])
        return CompValue(
            field=field,
            value=value,
            doc_id=table.doc_id,
            section=table.section,
            row=r,
            col=c,
            footnote_doc_ids=list(dict.fromkeys(ids)),
        )

    out = SctExtraction(table_doc_id=table.doc_id)
    name = ""
    for r, raw in enumerate(table.rows[hdr_row + 1 :], hdr_row + 1):
        cells = [(c, t) for c, t in enumerate(raw) if t and t.strip() != "$"]
        if not cells:
            continue
        if not _YEAR.match(cells[0][1]):
            name, cells = " ".join(t for _, t in cells[:text_n]) or cells[0][1], cells[text_n:]
        if not cells or not _YEAR.match(cells[0][1]):
            continue  # 이름만 있는 행: 다음 연도 행이 이어 쓴다
        row = SctRow(name=name, year=int(cells[0][1]), row=r)
        values = cells[1:]
        if len(values) != len(value_cols):
            row.issues.append(f"열 수 불일치 ({len(values)} ≠ {len(value_cols)})")
        else:
            for (field, hcol), (c, text) in zip(value_cols, values, strict=True):
                num = parse_number(text)
                if num is not None:
                    row.values[field] = make(field, num, r, c, hcol)
                elif not _DASH.match(text):
                    row.issues.append(f"{field} 칸을 숫자로 읽을 수 없음: {text!r}")
        _check(row)
        out.rows.append(row)

    if fallback and any(r.confidence == "low" for r in out.rows):
        _apply_fallback(out, table, fallback, make)
    return out


def _apply_fallback(out: SctExtraction, table: ParsedTable, fallback, make) -> None:
    cells = [
        (num, r, c)
        for r, row in enumerate(table.rows)
        for c, t in enumerate(row)
        if (num := parse_number(t)) is not None
    ]
    for item in fallback.extract_sct(table):
        target = next(
            (
                r
                for r in out.rows
                if r.confidence == "low"
                and r.year == item.get("year")
                and str(item.get("name", "")).lower() in r.name.lower()
            ),
            None,
        )
        if target is None:
            continue
        values: dict[str, CompValue] = {}
        for field, val in (item.get("values") or {}).items():
            hit = next(((r, c) for num, r, c in cells if abs(num - float(val)) < 0.5), None)
            if hit:  # 표 셀에 없는 숫자는 버린다
                values[field] = make(field, float(val), hit[0], hit[1], None)
        note = f"폴백 대체 (원래: {'; '.join(target.issues)})"
        target.values, target.issues = values, []
        _check(target)
        target.issues.insert(0, note)
        if not target.issues[1:]:
            target.confidence = "fallback"


def _year_of(parsed: ParsedDef14A, context_ref: str) -> int | None:
    ctx = parsed.contexts.get(context_ref)
    end = ctx and (ctx.end_date or ctx.instant)
    return int(end[:4]) if end else None


def _xbrl_fact(parsed: ParsedDef14A, name: str, year: int):
    facts = [
        f
        for f in parsed.facts
        if f.name == name and f.value is not None and _year_of(parsed, f.context_ref) == year
    ]
    # 공동 PEO가 있으면 차원 없는(회사 전체) context를 먼저 본다
    facts.sort(key=lambda f: bool(parsed.contexts[f.context_ref].dims))
    return facts[0] if facts else None


def reconcile_xbrl(parsed: ParsedDef14A, extraction: SctExtraction) -> XBRLReconciliation:
    """CEO(PEO) 최신 연도 SCT total ↔ 같은 연도 ecd:PeoTotalCompAmt 대조."""
    peo_names = [f.text.lower() for f in parsed.facts if f.name == "ecd:PeoName" and f.text]
    ceo_rows = [r for r in extraction.rows if any(n in r.name.lower() for n in peo_names)]
    ceo_rows = ceo_rows or [r for r in extraction.rows if _CEO.search(r.name)]
    # 이름 이어쓰기로 CEO 이름을 가진 이전 연도 행도 포함된다
    if not ceo_rows:
        return XBRLReconciliation(
            status="missing", evidence_doc_ids=[], extraction_confidence="low"
        )
    row = max(ceo_rows, key=lambda r: r.year)
    total = row.values.get("total")
    fact = _xbrl_fact(parsed, "ecd:PeoTotalCompAmt", row.year)
    cap = _xbrl_fact(parsed, "ecd:PeoActuallyPaidCompAmt", row.year)
    sct_usd = total.value if total else None
    xbrl_usd = fact.value if fact else None
    if sct_usd is None or xbrl_usd is None:
        status = "missing"
    elif abs(sct_usd - xbrl_usd) > TOLERANCE_USD:
        status = "mismatch"
    else:
        status = "matched"
    evidence = [total.doc_id, *total.footnote_doc_ids] if total else []
    if fact and fact.doc_id:
        evidence.append(fact.doc_id)
    return XBRLReconciliation(
        ceo_total_comp_sct_usd=sct_usd,
        ceo_total_comp_xbrl_usd=xbrl_usd,
        ceo_cap_xbrl_usd=cap.value if cap else None,
        status=status,
        evidence_doc_ids=list(dict.fromkeys(evidence)),
        extraction_confidence=row.confidence,
    )
