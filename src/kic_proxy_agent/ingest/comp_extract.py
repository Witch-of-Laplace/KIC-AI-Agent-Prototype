"""Block 3 보수 표·각주 추출 (이슈 #13): 결정론 SCT 파서 + mini 폴백 훅.

#12 파서(ParsedDef14A)의 Summary Compensation Table을 행(이름·연도·열 값)으로 읽는다.
값마다 표 doc_id·섹션·행·열·각주 doc_id를 붙이고, 원문 칸에 없는 값은 만들지 않는다.
열 정렬이 깨지거나 합계가 맞지 않으면 low confidence → 폴백(있으면)에 넘긴다.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from kic_proxy_agent.engine.red_flags import detect_red_flags, detected_flag_ids
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, ParsedTable, parse_number
from kic_proxy_agent.schemas import AgendaItem

# 열 KEY와 머리말 패턴 (위에서부터 먼저 맞는 것). total 외 7개가 SCT 구성 항목.
COLUMNS: list[tuple[str, re.Pattern[str]]] = [
    ("name", re.compile(r"\bname\b", re.IGNORECASE)),
    ("year", re.compile(r"^(fiscal )?year\b", re.IGNORECASE)),
    ("non_equity_incentive", re.compile(r"non[- ]?equity", re.IGNORECASE)),
    ("pension_nqdc_change", re.compile(r"pension|nonqualified|deferred comp", re.IGNORECASE)),
    ("all_other", re.compile(r"all other", re.IGNORECASE)),
    ("stock_awards", re.compile(r"stock awards?", re.IGNORECASE)),
    ("option_awards", re.compile(r"option awards?", re.IGNORECASE)),
    ("salary", re.compile(r"\bsalary\b", re.IGNORECASE)),
    ("bonus", re.compile(r"\bbonus\b", re.IGNORECASE)),
    ("total", re.compile(r"^total\b", re.IGNORECASE)),
]
_VALUE_KEYS = {k for k, _ in COLUMNS[2:]}
COMPONENTS = [k for k, _ in COLUMNS if k not in ("name", "year", "total")]
_DASH = re.compile(r"^[—–-]+$")
_MARKERS = re.compile(r"\(\d{1,2}\)|[*†‡§]")
_PEO = re.compile(r"\bCEO\b|chief executive|principal executive", re.IGNORECASE)
_SUM_TOLERANCE = 1.0  # SCT는 달러 단위 반올림


class SctValue(BaseModel):
    amount: float | None  # 대시(—)·빈 값은 None (raw로 구분)
    raw: str
    doc_id: str
    section: str
    row: int
    col: int
    footnote_doc_ids: list[str] = Field(default_factory=list)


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


def _value(table: ParsedTable, r: int, c: int, header: tuple[int, int] = (-1, -1)) -> SctValue:
    """[r][c] 칸 값. header = 그 열 머리말 칸 (머리말 각주도 이 값에 붙인다)."""
    raw = table.rows[r][c]
    return SctValue(
        amount=parse_number(raw),
        raw=raw,
        doc_id=table.doc_id,
        section=table.section,
        row=r,
        col=c,
        footnote_doc_ids=_fns(table, (r, c), header),
    )


def _header(table: ParsedTable) -> tuple[int, list[tuple[int, str | None]]] | None:
    for r, row in enumerate(table.rows):
        cells = [(c, t) for c, t in enumerate(row) if t and t != "$"]
        keys = [next((k for k, p in COLUMNS if p.search(t)), None) for _, t in cells]
        if "total" in keys and "year" in keys:
            return r, [(c, k) for (c, _), k in zip(cells, keys, strict=True)]
    return None


def _check(row: SctRow, issues: list[str]) -> None:
    total = row.values.get("total")
    where = f"{row.name} {row.year}"
    if total is None or total.amount is None:
        issues.append(f"{where}: Total 값을 읽지 못함")
        return
    for k, v in row.values.items():
        if v.amount is None and not _DASH.match(v.raw):
            issues.append(f"{where}: {k} 칸 숫자 아님 ({v.raw!r})")
    if all(k in row.values for k in COMPONENTS):
        s = sum(row.values[k].amount or 0.0 for k in COMPONENTS)
        if abs(s - total.amount) > _SUM_TOLERANCE:
            issues.append(f"{where}: 구성 항목 합계 {s:,.0f} ≠ Total {total.amount:,.0f}")


def _parse_table(table: ParsedTable) -> CompExtraction:
    ex = CompExtraction(table_doc_id=table.doc_id, section=table.section)
    head = _header(table)
    if head is None:
        ex.issues.append(f"{table.doc_id}: Year·Total 머리행 없음")
        return ex
    hr, cols = head
    name = ""
    name_fns: list[str] = []
    for r in range(hr + 1, len(table.rows)):
        cells = [c for c, t in enumerate(table.rows[r]) if t and t != "$"]
        if len(cells) == len(cols) - 1 and cols[0][1] == "name" and name:
            cells = [-1, *cells]  # 같은 사람의 다음 연도 행 (이름 칸 빔)
        if len(cells) != len(cols):
            ex.issues.append(f"{table.doc_id} 행 {r}: 칸 수 {len(cells)} ≠ 머리행 {len(cols)}")
            continue
        vals: dict[str, SctValue] = {}
        for c, (hc, key) in zip(cells, cols, strict=True):
            if key == "name" and c >= 0:
                name = _MARKERS.sub("", table.rows[r][c]).strip()
                name_fns = _fns(table, (r, c))
            elif key not in (None, "name"):
                vals[key] = _value(table, r, c, (hr, hc))
        year = vals.pop("year", None)
        if year is None or year.amount is None or not 1990 <= year.amount <= 2100:
            ex.issues.append(f"{table.doc_id} 행 {r}: 연도 없음")
            continue
        row = SctRow(name=name, year=int(year.amount), values=vals, footnote_doc_ids=name_fns)
        _check(row, ex.issues)
        ex.rows.append(row)
    if not ex.rows:
        ex.issues.append(f"{table.doc_id}: 데이터 행 없음")
    ex.confidence = "low" if ex.issues else "high"
    return ex


def extract_sct(parsed: ParsedDef14A, fallback: CompFallback | None = None) -> CompExtraction:
    """SCT 섹션의 첫 보수 표를 추출. low confidence면 폴백을 한 번 시도한다."""
    tables = parsed.tables_in("SCT")
    if not tables:
        return CompExtraction(issues=["Summary Compensation Table 섹션·표 없음"])
    results = [_parse_table(t) for t in tables]
    ex = next((x for x in results if x.rows), results[0])
    if ex.confidence == "low" and fallback is not None:
        table = next(t for t in tables if t.doc_id == ex.table_doc_id)
        alt = fallback.extract(table)
        if alt is not None and alt.rows:
            return alt
    return ex


_HONORIFIC = {"mr", "mrs", "ms", "dr", "miss", "mx", "jr", "sr", "ii", "iii", "iv", "md", "phd"}


def _name_tokens(name: str) -> list[str]:
    words = re.findall(r"[a-z]+(?:['’-][a-z]+)*", name.lower())
    return [w for w in words if w not in _HONORIFIC]


def peo_name_matches(peo_name: str, row_name: str) -> bool:
    """XBRL ecd:PeoName("Mr. Ricks", "Jen-Hsun Huang")이 SCT 이름 칸("David A. Ricks")과 같은 사람인가.

    PeoName의 경칭을 뺀 단어가 모두 이름 칸 단어에 있어야 한다 (성만 쓴 "Mr. Ricks"도 성으로 맞춘다).
    """
    want = _name_tokens(peo_name)
    have = set(_name_tokens(row_name))
    return bool(want) and all(w in have for w in want)


def peo_total(ex: CompExtraction, parsed: ParsedDef14A) -> SctValue | None:
    """PEO의 최근 연도 Total. PEO는 XBRL ecd:PeoName, 없으면 CEO 직함으로만 찾는다."""
    names = [f.text for f in parsed.facts if f.name == "ecd:PeoName" and f.text]
    rows = [
        r
        for r in ex.rows
        if (any(peo_name_matches(n, r.name) for n in names) if names else _PEO.search(r.name))
    ]
    if not rows:
        return None
    year = max(r.year for r in rows)
    latest = [r for r in rows if r.year == year]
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


def enrich_say_on_pay(agenda: AgendaItem, parsed: ParsedDef14A, ex: CompExtraction) -> AgendaItem:
    """보수 안건에 SCT 추출 결과·레드 플래그(CDA·SCT 각주 원문)·원문 ID를 붙인 사본."""
    hits = []
    cda = parsed.section("CDA")
    if cda:
        hits += detect_red_flags(cda.text, doc_id=cda.doc_id, section=cda.name)
    for fn in (f for f in parsed.footnotes if f.owner_doc_id == ex.table_doc_id):
        hits += detect_red_flags(fn.text, doc_id=fn.doc_id, section=fn.section)
    peo = peo_total(ex, parsed)
    facts = dict(agenda.extracted_facts)
    facts.update(peo_pay_yoy(ex, parsed))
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

_Head = tuple[int, list[tuple[int, str | None]]]


def _row_keys(table: ParsedTable, head: _Head, r: int) -> dict[int, tuple[int, str | None]]:
    """행 r의 칸 번호 → (머리말 칸 번호, 열 KEY). _parse_table과 같은 위치 맞춤, 안 맞으면 빈 dict."""
    hr, cols = head
    if not hr < r < len(table.rows):
        return {}
    cells = [c for c, t in enumerate(table.rows[r]) if t and t != "$"]
    if len(cells) == len(cols) - 1 and cols[0][1] == "name":
        cols = cols[1:]  # 이름 칸이 빈 다음 연도 행
    if len(cells) != len(cols):
        return {}
    return dict(zip(cells, cols, strict=True))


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
