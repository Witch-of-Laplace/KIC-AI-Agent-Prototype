"""DEF 14A 안건 목록 생성 (Block 2~3 · 이슈 #16 마무리).

#12 파서의 Proposal 섹션(SEC-PROP-n)을 AgendaItem으로 만든다.
- 유형: 헤딩(없으면 본문 앞부분) 문구로 분류. say-on-frequency·주식 보상 계획은 AgendaType에 없어
  OTHER + extracted_facts["proposal_kind"]로 구분하고, 분류 못 한 안건은 OTHER + 경고.
- 이사 선임은 샘플 규약대로 후보별 안건(1A, 1B…)으로 펼치고 #14 추출 결과를 붙인다.
- 이사회 권고: 본문의 "recommends … vote FOR/AGAINST" 문장. 못 찾으면 경고하고 management_rec은 None (#53).
- say-on-pay ← enrich_say_on_pay(#13), 감사인 ← 감사 보수 표의 비감사 보수 비율(표 없으면 키 없음).
모든 값은 원문 위치(doc_id·section)와 함께 두고, 원문에 없는 값은 만들지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from kic_proxy_agent.ingest.comp_extract import CompExtraction, enrich_say_on_pay
from kic_proxy_agent.ingest.def14a_parser import (
    _WORD_NUM,
    PROP_TAIL,
    ParsedDef14A,
    ParsedTable,
    Section,
    parse_number,
)
from kic_proxy_agent.ingest.director_extract import (
    DirectorExtraction,
    DirectorRecord,
    full_name_in,
    mentioned,
)
from kic_proxy_agent.schemas import AgendaItem, AgendaType, VoteChoice

_I = re.IGNORECASE
_PROP_KEY = re.compile(r"^PROP-(\d+)(?:-\d+)?$")
_PREFIX = re.compile(
    r"^(?:\d{1,2}\.\s+)?\(?(?:proxy\s+)?(?:proposal|item)\s*(?:no\.?|number|#)?\s*\w+\s*\)?"
    r"[\s:.\-–—]*",
    _I,
)
# (패턴, 유형, proposal_kind) — 위에서부터 먼저 맞는 것. 주주제안은 보수 문구가 있어도 먼저 본다.
_T = AgendaType
_KINDS = [
    (re.compile(pat, _I), kind, name)
    for pat, kind, name in [
        (r"(?:share|stock)holder proposal", _T.SHAREHOLDER_PROPOSAL, "shareholder_proposal"),
        # 보수 문맥의 빈도 투표만 (일반 본문의 "frequency"로 오분류하지 않게, #69 리뷰)
        (
            (
                r"say[- ]on[- ]frequency|frequency\b.*(?:compensation|say[- ]on[- ]pay|advisory)|"
                # "vote FOR an advisory vote on executive compensation every ONE year"(THG, #123)
                r"(?:compensation|say[- ]on[- ]pay)\b.*\bevery\s+(?:one|two|three|[123])\s+years?\b"
            ),
            _T.OTHER,
            "say_on_frequency",
        ),
        (
            (
                r"executive (?:officer )?compensation|say[- ]on[- ]pay|"
                r"compensation (?:paid to |of )?(?:our |the )?named executive|"
                # 소유격·연도가 낀 "compensation of the Company's Named Executive Officers",
                # "2025 compensation of Skyworks’ named executive officers" (#123)
                r"compensation (?:paid to |awarded to |of )[^.;:]{0,60}?named executive|"
                r"named executive officers?['’]? compensation"
            ),
            _T.SAY_ON_PAY,
            "say_on_pay",
        ),
        (
            r"ratif\w*.*(?:auditor|accounting firm|accountants|\bLLP\b)",
            _T.AUDITOR_RATIFICATION,
            "auditor_ratification",
        ),
        # 정관·내규 변경을 이사 선임보다 먼저 본다 ("... Annual Election of Directors" 시차임기제 폐지)
        (
            r"amend\w*.*(?:certificate of incorporation|charter|articles|bylaws)",
            _T.CHARTER_AMENDMENT,
            "charter_amendment",
        ),
        (r"elect\w*\b.*\bdirectors?\b", _T.DIRECTOR_ELECTION, "director_election"),
        (r"(?:stock|equity|incentive|omnibus|share)\b.*\bplan\b", _T.OTHER, "equity_plan"),
    ]
]
_SENT = re.compile(r"(?<=[.!?])\s+")
# 마지막 안건 범위를 끝내는 일반 섹션 (Q&A·기타 안건·부록 등)
_STOP = re.compile(
    r"other matters|questions and answers|general information|frequently asked|"
    r"information about (?:the|this|our) (?:annual )?meeting|annual meeting information|"
    r"householding|^appendix|^annex\b|^exhibit\b|"
    r"(?:share|stock)holder proposals?\b.{0,40}\b(?:20\d\d|next year)",
    _I,
)
_NON_PROP_KEYS = frozenset({"CDA", "SCT", "PVP", "AUDIT-FEES"})
_NON_PROP_BOUNDARY = re.compile(
    r"compensation discussion|executive compensation|named executive|"
    r"beneficial ownership|security ownership|corporate governance|"
    r"related[- ]person|related transactions|why are you holding|how can i ask|"
    r"principal (?:stock|share)holders|directors and officers|executive officers|"
    r"back to contents|summary compensation table|pay versus performance",
    _I,
)


def _proposal_source_ids(prop: _Prop, kind: AgendaType) -> list[str]:
    """SEC-PROP-n 본문이 0자일 때(AMZN·MU·PANW형) 직후 본문 하위 섹션(최대 3건)을 함께 연결."""
    ids = [prop.head.doc_id]
    if kind is AgendaType.DIRECTOR_ELECTION or prop.head.text.strip():
        return ids
    for s in prop.span[1:]:
        if re.sub(r"-\d+$", "", s.key) in _NON_PROP_KEYS or _NON_PROP_BOUNDARY.search(s.heading):
            break
        if s.text.strip():
            ids.append(s.doc_id)
            if len(ids) >= 4:
                break
    return ids


_PROPONENT = re.compile(
    r"\bproponents?\b|rule 14a-8|(?:has|have) (?:advised|notified) (?:us|the company)"
    r"|(?:submitted|intends to present) (?:the following|a|this) "
    r"(?:shareholder |stockholder )?proposal",
    _I,
)
_PROPONENT_WINDOW = 3000
_SOP_MARK = re.compile(r"advisory|non-?binding|say[- ]on[- ]pay|approv", _I)
_PROP_REF = re.compile(
    rf"\b(?:proposals?|items?)\s+(?:no\.?\s*|number\s+)?(\d{{1,2}}|{'|'.join(_WORD_NUM)})\b", _I
)
_ROW_NUM = re.compile(
    r"^\W*(?:(?:proposal|item)s?\s*(?:no\.?\s*)?)?(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?(?![\d,])", _I
)
_BOARD = r"\b(?:board|directors)\b"
_NUMW = rf"\d{{1,2}}|{'|'.join(_WORD_NUM)}"
# 후보 수 문구: "the following eleven nominees", "each of the 13 director nominees",
# "the Board’s eight nominees", "Election of 12 Directors", "Elect Three Class III Directors"
_COUNT = re.compile(
    rf"\b(?:the|our|all|following|these|board[’']s)\s+({_NUMW})\s+(?:board\s+|director\s+)?"
    r"nominees\b"
    rf"|\b(?:elect(?:ion\s+of)?|nominated)\s+({_NUMW})\s+(?:\(\d{{1,2}}\)\s+)?"
    r"(?:class\s+[ivx]+\s+)?(?:director\s+)?(?:directors|nominees|individuals|persons)\b",
    _I,
)
_NOMINATED = re.compile(
    r"\bnominees?\b|\bnominated\b|\bstand(?:ing)?\s+for\s+(?:re-?)?election", _I
)
# 특정 이사의 불출마 사실 ("may not stand for re-election after age 75" 같은 일반 규정은 아니다)
_NOT_STANDING = re.compile(
    r"\b(?:will|is|are|was|has|have|had|would|does|did)\s+not\s+(?:be\s+)?(?:stand(?:ing)?|seek(?:ing)?|being\s+(?:re)?nominated|"
    r"been\s+(?:re)?nominated|(?:re)?nominated)\s+(?:for\s+)?re-?\s*election",
    _I,
)
_VOTE_CELL = re.compile(r"^\W*(FOR|AGAINST)\b", _I)
_REC = re.compile(r"\brecommends?\b.{0,160}?\bvot(?:e|es|ing)\s+[\"“”']?\s*(FOR|AGAINST)\b", _I)
_FIRM = re.compile(r"\b(?:LLP|LLC|L\.L\.P\.)")
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b")
_FN_CELL = re.compile(r"\((?:\d|[a-z])\)")
_DASH = {"—", "–", "-", "--"}
_FEE_ROWS = [
    (re.compile(r"^audit[- ]related", _I), "audit_related_fees_usd"),
    (re.compile(r"^audit fees?\b", _I), "audit_fees_usd"),
    (re.compile(r"^tax\b", _I), "tax_fees_usd"),
    (re.compile(r"^all other", _I), "all_other_fees_usd"),
]
# 단위 표기: "(in thousands)", "$ in millions", "amounts ... are in thousands", "($000)", "(000s)"
# ("$2 million" 같은 금액 문장은 단위 표기가 아니다)
_FEE_UNIT = re.compile(
    r"(?:\bin\s+|\(\s*)(?:u\.?s\.?\s*)?(?:\$\s*|dollars?\s+)?(?:(thousands)|(millions))\b"
    r"|(?:[$(]\s*|\bin\s+)[$'‘’]?000['’]?s?\b",
    _I,
)
_MAX_FEE_USD = 1_000_000_000  # 환산값이 이보다 크면 표 앞 문단의 다른 단위 표기를 읽은 것으로 본다
_MIN_PLAIN_FEE_USD = 100_000  # 단위 표기 없이 이보다 작은 감사 보수는 달러 금액으로 보지 않는다


@dataclass
class AgendaBuildResult:
    agendas: list[AgendaItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _src(doc_id: str, section: str) -> dict[str, str]:
    return {"doc_id": doc_id, "section": section}


@dataclass
class _Prop:
    """안건 하나: PROP-n 헤딩부터 다음 안건 헤딩(또는 끝 섹션) 전까지의 섹션들 (소제목·본문 표 포함)."""

    num: int
    span: list[Section]

    @property
    def head(self) -> Section:
        return self.span[0]


def _size(sec: Section, parsed: ParsedDef14A) -> int:
    return len(sec.text) + sum(
        len(str(t.rows)) for t in parsed.tables if t.section_doc_id == sec.doc_id
    )


def _proposals(parsed: ParsedDef14A) -> list[_Prop]:
    """안건 번호별 범위 하나. 같은 번호 헤딩이 이어지면(쪽머리·제안자 제목) 한 범위로 묶고,
    같은 번호 범위가 여럿이면(요약표·목차 대신 본문) 본문·표가 가장 많은 범위를 쓴다."""
    groups: list[_Prop] = []
    cur: _Prop | None = None
    for s in parsed.sections:
        m = _PROP_KEY.match(s.key)
        if m:
            num = int(m.group(1))
            if cur is None or cur.num != num:
                cur = _Prop(num, [])
                groups.append(cur)
            cur.span.append(s)
        elif cur is not None:
            if _STOP.search(s.heading):
                cur = None
            else:
                cur.span.append(s)
    best: dict[int, tuple[int, _Prop]] = {}
    for g in groups:
        size = sum(_size(s, parsed) for s in g.span)
        if g.num not in best or size > best[g.num][0]:
            best[g.num] = (size, g)
    return [best[n][1] for n in sorted(best)]


def _bare(heading: str) -> bool:
    return not _PREFIX.sub("", heading).strip(" —–-:\u200b\ufeff")


def _joined(sec: Section, nxt: Section) -> str:
    return f"{sec.heading} {nxt.heading}"


def classify(sec: Section, nxt: Section | None = None) -> tuple[AgendaType, str] | None:
    """헤딩 → 본문 앞 300자 (번호뿐인 헤딩이면 다음 소제목·본문까지) → (유형, proposal_kind).

    본문 없는 헤딩 뒤 소제목은 두 줄로 나뉜 제목의 나머지로 보고 이어 붙여 본다
    ("PROPOSAL NO. 3 – ADVISORY VOTE ON" / "NAMED EXECUTIVE OFFICER COMPENSATION", #123)."""
    texts = [sec.heading, sec.text[:300]]
    if nxt is not None and _bare(sec.heading):
        texts += [nxt.heading, nxt.text[:300]]
    elif nxt is not None and not sec.text.strip():
        texts += [_joined(sec, nxt), nxt.text[:300]]
    for text in texts:
        text = " ".join(text.split())  # 본문 줄바꿈 "Compensation\nof our Named …"(CME)
        for pat, kind, name in _KINDS:
            if pat.search(text):
                return kind, name
    return None


def _classify_prop(prop: _Prop) -> tuple[AgendaType, str] | None:
    cls = classify(prop.head, prop.span[1] if len(prop.span) > 1 else None)
    # 보수 문구가 있어도 자문·승인 표시가 없는 헤딩("IMPROVE EXECUTIVE COMPENSATION PROGRAM")은
    # 제안자 문구가 있으면 주주제안이다 (#123)
    heads = " ".join(s.heading for s in prop.span[:2])
    sop_like = cls is not None and cls[1] == "say_on_pay" and not _SOP_MARK.search(heads)
    if cls is None or sop_like:
        # 헤딩에 'shareholder proposal'이 없는 주주제안: 범위 앞부분에 제안자·Rule 14a-8 문구
        lead = "\n".join(s.text for s in prop.span)[:_PROPONENT_WINDOW]
        if _PROPONENT.search(lead):
            return AgendaType.SHAREHOLDER_PROPOSAL, "shareholder_proposal"
    return cls


def _mentioned_numbers(sent: str) -> set[int]:
    out = set()
    for m in _PROP_REF.finditer(sent):
        n = m.group(1).lower()
        out.add(int(n) if n.isdigit() else _WORD_NUM.get(n, 0))
    return out


def _rec_vote(sent: str, num: int | None) -> re.Match[str] | None:
    """이 안건의 이사회 권고 문장이면 FOR/AGAINST 매치. 다른 번호만 가리키거나 둘이 섞이면 None."""
    nums = _mentioned_numbers(sent)
    if num is not None and nums and num not in nums:
        return None
    m = _REC.search(sent)
    return m if m and len(set(re.findall(r"\b(FOR|AGAINST)\b", sent))) <= 1 else None


def board_recommendation(
    sec: Section | _Prop, parsed: ParsedDef14A
) -> tuple[VoteChoice | None, dict[str, Any] | None]:
    """안건 범위의 헤딩·본문·표 칸에서 이사회 권고 문장. (FOR/AGAINST 또는 None, 문장·위치).

    다른 안건 번호만 가리키거나 FOR와 AGAINST가 섞인 문장(전체 안건 요약)은 건너뛴다.
    """
    span = sec.span if isinstance(sec, _Prop) else [sec]
    num = sec.num if isinstance(sec, _Prop) else None
    texts: list[tuple[str, str, str]] = []
    for s in span:
        texts += [(s.heading, s.doc_id, s.name), (s.text, s.doc_id, s.name)]
        texts += [
            (" ".join(c for r in t.rows for c in r), t.doc_id, s.name)
            for t in parsed.tables
            if t.section_doc_id == s.doc_id
        ]
    fallback: dict[str, Any] | None = None
    for text, doc_id, name in texts:
        for sent in _SENT.split(text):
            if not re.search(r"\brecommend", sent, _I):
                continue
            nums = _mentioned_numbers(sent)
            if num is not None and nums and num not in nums:
                continue
            info = {"sentence": sent.strip()[:300], **_src(doc_id, name)}
            if m := _rec_vote(sent, num):
                vote = VoteChoice(m.group(1).lower())
                return vote, {"vote": vote.value, **info}
            if not _REC.search(sent) and fallback is None and re.search(_BOARD, sent, _I):
                fallback = {"vote": None, **info}
    return None, fallback


def _invisible(cell: str) -> bool:
    return not cell.strip("\u200b\ufeff ")


def summary_recommendation(parsed: ParsedDef14A, num: int) -> dict[str, Any] | None:
    """요약표(머리행에 'Recommend' 열, 행 첫 칸이 안건 번호 "1"·"Item 1"·"4-7.")의 그 열 값.

    머리행과 데이터 행의 칸 수가 colspan 때문에 다를 수 있어, 빈 칸을 뺀 순서에서 권고 열 위치 ±1
    안의 FOR/AGAINST 칸만 본다 (그 범위에 서로 다른 값이 있거나 표끼리 다르면 None).
    """
    found: dict[str, dict[str, Any]] = {}
    for t in parsed.tables:
        rows = [[c for c in r if not _invisible(c)] for r in t.rows]
        hdr = next(
            (
                (i, j)
                for i, r in enumerate(rows[:2])
                for j, c in enumerate(r)
                if re.search(r"recommend", c, _I) and len(c) <= 40  # 문장 칸은 머리행이 아니다
            ),
            None,
        )
        if hdr is not None and hdr[1] == 0:
            continue
        for row in rows[hdr[0] + 1 :] if hdr else rows:
            m = _ROW_NUM.match(row[0]) if row else None
            if not m:
                continue
            lo = int(m.group(1))
            if not lo <= num <= int(m.group(2) or lo):
                continue
            if hdr:
                near = row[max(1, hdr[1] - 1) : hdr[1] + 2]
                votes = {v.group(1).lower() for c in near if (v := _VOTE_CELL.match(c))}
            else:  # 머리행 없는 안건 상자: 칸 안의 "The Board recommends … vote FOR" 문장
                votes = {v.group(1).lower() for c in row[1:] if (v := _rec_vote(c, num))}
            if len(votes) == 1:
                vote = votes.pop()
                found.setdefault(
                    vote,
                    {
                        "vote": vote,
                        "sentence": " | ".join(row)[:300],
                        "from_summary_table": True,
                        **_src(t.doc_id, t.section),
                    },
                )
    return next(iter(found.values())) if len(found) == 1 else None


def _title(sec: Section) -> str:
    head = PROP_TAIL.sub("", sec.heading)  # "\uc81c\ubaa9 (Item 3)"\uc758 \ub05d \ubc88\ud638
    return _PREFIX.sub("", head).strip(" \u200b\ufeff") or sec.heading


def _prop_title(prop: _Prop) -> str:
    """번호뿐인 헤딩("Proposal One")이면 헤딩 바로 아래 제목 줄("Tesla Proposal to Elect …"),
    없으면 바로 다음 소제목을 제목으로."""
    if _bare(prop.head.heading):
        first = prop.head.text.strip(" \n\u200b\ufeff").split("\n", 1)[0].strip(" \u200b\ufeff")
        if first and len(first) <= 250 and not first.endswith((".", ":", ";")):
            return first
        if len(prop.span) > 1 and len(prop.span[1].heading) <= 150:
            return prop.span[1].heading
    # 본문 없는 헤딩이 다음 소제목과 이어 붙여야 분류되면 두 줄로 나뉜 제목 (#123)
    nxt = prop.span[1] if len(prop.span) > 1 else None
    if (
        nxt is not None
        and not prop.head.text.strip()
        and len(nxt.heading) <= 150
        and classify(prop.head) is None
        and classify(nxt.model_copy(update={"heading": _joined(prop.head, nxt), "text": ""}))
    ):
        return _title(prop.head) + " " + nxt.heading
    return _title(prop.head)


def auditor_name(text: str) -> str | None:
    """'… appointed Synth & Co. LLP as …' → 'Synth & Co. LLP' (LLP/LLC 앞 대문자 단어들)."""
    for m in _FIRM.finditer(text):
        words: list[str] = []
        for w in reversed(text[: m.start()].split()):
            if w == "&" or w[:1].isupper():
                words.insert(0, w)
            else:
                break
        while words and words[0] == "&":
            words.pop(0)
        if words:
            return " ".join([*words, m.group(0)])
    return None


def _fee_values(cells: list[str]) -> list[float]:
    """값 칸들 → 숫자. '$'·빈칸은 건너뛰고, 대시는 0, 숫자 바로 뒤 '(5)'는 각주 마커라 뺀다."""
    out: list[float] = []
    prev_num = False
    for c in cells:
        c = c.strip()
        if c in ("", "$"):
            continue
        if prev_num and _FN_CELL.fullmatch(c):
            prev_num = False
            continue
        n = 0.0 if c in _DASH else parse_number(c)
        prev_num = n is not None
        if n is not None:
            out.append(n)
    return out


def _year_cell(cell: str) -> bool:
    return len(cell) <= 30 and bool(_YEAR.search(cell))


def _fee_label(cell: str) -> str:
    return re.sub(r"\(.*?\)|[*†‡§:]|\d+$", "", cell).strip()


def _fee_unit(table: ParsedTable) -> int | None:
    """감사 보수 표의 단위 배수(1,000·1,000,000). 표 안 → 표 바로 앞 문단 순, 표기가 없으면 None."""
    for text in (" ".join(c for r in table.rows for c in r), table.caption):
        units = {1_000_000 if m.group(2) else 1_000 for m in _FEE_UNIT.finditer(text)}
        if units:
            return units.pop() if len(units) == 1 else None
    return None


def audit_fees(tables: list[ParsedTable], warns: list[str]) -> dict[str, Any] | None:
    """감사 보수 표 → 최근 연도 감사·비감사 보수와 비율. 'Audit Fees' 행이 있는 첫 표만 본다.

    비감사 = Audit-Related + Tax + All Other (Audit Fees 외 전부, 위험 쪽으로 넓게).
    칸은 빈 칸·폭 없는 공백을 뺀 순서로 읽는다(첫 칸 = 행 이름). 값이 하나도 없는 행("Tax Fees:")은
    소제목으로 건너뛰고, 같은 항목 아래 세부 행(Tax Compliance·Tax Planning)은 더한다.
    금액은 원문 단위 표기로 달러 환산한다. 표기가 없는데 달러로 보기엔 작으면 비율만 남긴다 (#150).
    """
    for t in tables:
        rows = [[c for c in r if not _invisible(c)] for r in t.rows]
        labels = [_fee_label(r[0]) if r else "" for r in rows]
        if not any(_FEE_ROWS[1][0].match(lb) for lb in labels):
            continue
        # 연도 머리행: 짧은 연도 칸("2025", "Fiscal 2025")이 있는 첫 행 (설명 문장 칸의 연도는 아니다)
        header = next((r for r in rows if any(_year_cell(c) for c in r)), [])
        years = [int(y) for c in header if _year_cell(c) for y in _YEAR.findall(c)[:1]]
        pick = years.index(max(years)) if years else 0
        values: dict[str, float] = {}
        for label, row in zip(labels, rows, strict=True):
            key = next((k for pat, k in _FEE_ROWS if pat.match(label)), None)
            if key is None:
                continue
            nums = _fee_values(row[1:])
            if not nums:
                continue  # 값 없는 소제목 행
            if (years and len(nums) != len(years)) or (not years and len(nums) != 1):
                warns.append(
                    f"감사 보수 표 {t.doc_id} '{label}' 행의 연도·값 칸이 맞지 않음 — 미추출"
                )
                return None
            values[key] = values.get(key, 0.0) + nums[pick]
        audit = values.get("audit_fees_usd")
        non_audit = sum(v for k, v in values.items() if k != "audit_fees_usd")
        if audit is None or audit + non_audit <= 0:
            return None
        src = _src(t.doc_id, t.section)
        out: dict[str, Any] = {
            "non_audit_fee_ratio": round(non_audit / (audit + non_audit), 4),
            "fee_year": max(years) if years else None,
            "fact_sources": {"non_audit_fee_ratio": src},
        }
        unit = _fee_unit(t)
        if (unit is None and audit < _MIN_PLAIN_FEE_USD) or audit * (unit or 1) > _MAX_FEE_USD:
            warns.append(f"감사 보수 표 {t.doc_id} 단위 확인 불가 — 금액 미추출, 비율만 사용")
            return out
        usd = {k: round(v * (unit or 1), 2) for k, v in values.items()}
        out["audit_fees_usd"] = usd["audit_fees_usd"]
        out["non_audit_fees_usd"] = round(non_audit * (unit or 1), 2)
        out["fee_components"] = usd
        out["fact_sources"] |= {"audit_fees_usd": src, "non_audit_fees_usd": src}
        return out
    return None


def _fee_table_anywhere(parsed: ParsedDef14A, warns: list[str]) -> dict[str, Any] | None:
    """안건 범위·Audit Fees 섹션 밖의 감사 보수 표 ('Audit Fees' + 비감사 항목 행이 다 있는 표).

    그런 표가 여럿이고 결과가 서로 다르면 고르지 않는다 (None + 경고).
    """
    found: dict[float, dict[str, Any]] = {}
    for t in parsed.tables:
        labels = [_fee_label(next((c for c in r if not _invisible(c)), "")) for r in t.rows]
        if not any(_FEE_ROWS[1][0].match(lb) for lb in labels):
            continue
        if not any(pat.match(lb) for pat, k in _FEE_ROWS if k != "audit_fees_usd" for lb in labels):
            continue
        fees = audit_fees([t], warns)
        if fees is not None:
            found.setdefault(fees["non_audit_fee_ratio"], fees)
    if len(found) > 1:
        warns.append(f"감사 보수 표가 여럿이고 비율이 다름 {sorted(found)} — 미추출")
        return None
    return next(iter(found.values()), None)


def _span_ids(prop: _Prop, parsed: ParsedDef14A) -> set[str]:
    secs = {s.doc_id for s in prop.span}
    return secs | {t.doc_id for t in parsed.tables if t.section_doc_id in secs}


def stated_nominee_count(parsed: ParsedDef14A) -> int | None:
    """원문이 밝힌 후보 수 ("the following eleven nominees", "Election of 12 Directors").
    문구가 없거나 서로 다른 수가 나오면 None."""
    found: set[int] = set()
    texts = [t for s in parsed.sections for t in (s.heading, s.text)]
    texts += [c for t in parsed.tables for r in t.rows for c in r]
    for text in texts:
        for m in _COUNT.finditer(text):
            n = (m.group(1) or m.group(2)).lower()
            found.add(int(n) if n.isdigit() else _WORD_NUM[n])
    return found.pop() if len(found) == 1 else None


def not_standing(parsed: ParsedDef14A, roster: list[DirectorRecord]) -> list[DirectorRecord]:
    """ "is not standing for re-election"·"will not be nominated for re-election" 문장에 나온 이사."""
    out: list[DirectorRecord] = []
    for s in parsed.sections:
        for sent in _SENT.split(s.text):
            if _NOT_STANDING.search(sent):
                out += [d for d in mentioned(roster, sent) if d not in out]
    return out


def _span_paras(prop: _Prop, parsed: ParsedDef14A) -> list[str]:
    """안건 범위의 문단(헤딩·본문 줄·표 칸)."""
    secs = {s.doc_id for s in prop.span}
    paras = [p for s in prop.span for p in (s.heading, *s.text.split("\n"))]
    paras += [c for t in parsed.tables if t.section_doc_id in secs for r in t.rows for c in r]
    return [p.replace("\u200b", " ") for p in paras if p.strip("\u200b ")]


def _nominees(
    prop: _Prop,
    parsed: ParsedDef14A,
    directors: DirectorExtraction,
    only_director_prop: bool,
    warns: list[str],
) -> list[DirectorRecord]:
    """이 안건의 후보. 원문에 후보 수가 있으면 그 수와 맞는 후보 목록만 쓰고(안 맞으면 [] + 경고),
    재선임에 나서지 않는다고 적힌 이사는 뺀다."""
    named = [d for d in directors.directors if "name" in d.sources]
    out = not_standing(parsed, named)
    pool = [d for d in named if d not in out]
    own = _span_ids(prop, parsed)
    hits = [d for d in pool if d.sources["name"].doc_id in own]
    nominee_secs = {s.doc_id for s in parsed.sections if s.key.startswith("DIRECTOR-NOMINEES")}
    nominee_ids = nominee_secs | {
        t.doc_id for t in parsed.tables if t.section_doc_id in nominee_secs
    }
    in_nominee_secs = [d for d in pool if d.sources["name"].doc_id in nominee_ids]
    count = stated_nominee_count(parsed) if only_director_prop else None
    if count is None:
        return hits or (in_nominee_secs if only_director_prop else [])
    # 시차 이사회(classified board)처럼 일부만 후보일 때: 범위 안에서 '후보·지명' 문단에 이름이 나온 이사
    # (한 문단이 후보를 모두 나열하면 그 문단, 아니면 그런 문단들의 합집합)
    paras = [p for p in _span_paras(prop, parsed) if _NOMINATED.search(p)]
    per_para = [[d for d in pool if full_name_in(d, p)] for p in paras]
    exact = {tuple(id(d) for d in ms): ms for ms in per_para if len(ms) == count}
    one_para = next(iter(exact.values())) if len(exact) == 1 else []  # 서로 다른 목록이면 안 고른다
    union = [d for d in pool if any(d in ms for ms in per_para)]
    for cands in (hits, in_nominee_secs, one_para, union, pool):
        if len(cands) == count:
            return cands
    warns.append(
        f"Proposal {prop.num} 후보 수 불일치: 원문 {count}명, 추출 로스터 {len(pool)}명 "
        f"(재선임 불출마 {len(out)}명 제외) — 후보별 안건 미생성"
    )
    return []


# 번호 헤딩이 그림·없는 say-on-pay 안건(TSN·TMUS·PRU·JNJ·V·ABBV 등, #123)의 본문 표지:
# 자문 결의문 "RESOLVED, that the stockholders approve, on an advisory basis, the compensation …"
# ("Inc. (the" 같은 약어 마침표는 문장 끝이 아니다)
_RESOLVED = re.compile(r"\bresolved\b(?:[^.]|\.(?!\s+[A-Z])){0,400}", _I)
_ADVISORY = re.compile(r"advisory|non-binding|say[- ]on[- ]pay", _I)
_NUM_TITLE = re.compile(
    rf"\b(?:proposal|item)\s*(?:no\.?\s*)?({_NUMW})\b\s*[:.\-–—|]*\s*"
    rf"((?:(?!\b(?:proposal|item)\s*(?:no\.?\s*)?(?:{_NUMW})\b).){{0,120}})",
    _I,
)


def _only_say_on_pay(text: str) -> bool:
    """say-on-pay 문구만 있고 빈도·주주제안·보상 계획·다른 안건 문구는 없다."""
    return {name for pat, _, name in _KINDS if pat.search(text)} == {"say_on_pay"}


def _sec_texts(sec: Section, parsed: ParsedDef14A) -> list[str]:
    cells = [" | ".join(r) for t in parsed.tables if t.section_doc_id == sec.doc_id for r in t.rows]
    return [" ".join(x.split()) for x in (sec.heading, sec.text, *cells)]


def say_on_pay_anchor(parsed: ParsedDef14A) -> tuple[Section, str] | None:
    """번호 헤딩 없이 남은 say-on-pay 안건 본문 섹션과 그 근거 문장.

    1순위 자문 결의문(RESOLVED … approve … advisory … compensation), 2순위 단일 안건 이사회 권고
    문장("recommends … vote FOR approval of named executive officer compensation"). 빈도·주주제안·
    보상 계획 문구가 섞인 문장은 쓰지 않는다."""
    resolved, rec = _say_on_pay_hits(parsed)
    return resolved or rec


def _say_on_pay_hits(
    parsed: ParsedDef14A,
) -> tuple[tuple[Section, str] | None, tuple[Section, str] | None]:
    """(첫 say-on-pay 자문 결의문, 첫 say-on-pay 단일 안건 권고 문장) — 각각 (섹션, 문장)."""
    res_hit: tuple[Section, str] | None = None
    rec_hit: tuple[Section, str] | None = None
    for sec in parsed.sections:
        for text in _sec_texts(sec, parsed):
            for m in _RESOLVED.finditer(text) if res_hit is None else ():
                g = m.group(0)
                if (
                    re.search(r"\bapprov", g, _I)
                    and _ADVISORY.search(g)
                    and _only_say_on_pay(g)
                    and not re.search(r"\bplan\b", g, _I)
                ):
                    res_hit = (sec, g.strip())
                    break
            if rec_hit is None:
                for sent in _SENT.split(text):
                    if (
                        len(sent) <= 400
                        and _rec_vote(sent, None)
                        and _only_say_on_pay(sent)
                        and not _PROPONENT.search(sent)
                    ):
                        rec_hit = (sec, sent.strip())
                        break
        if res_hit is not None and rec_hit is not None:
            break
    return res_hit, rec_hit


def say_on_pay_number(
    parsed: ParsedDef14A, used: set[str]
) -> tuple[str, str, dict[str, str]] | None:
    """원문의 "Item 3 – Advisory Vote to Approve Named Executive Officer Compensation" 같은 번호 언급이
    한 번호로만 나오면 (번호, 제목, 위치). 여러 번호이거나 이미 쓴 번호면 None (번호를 만들지 않는다)."""
    found: dict[str, tuple[str, dict[str, str]]] = {}
    for sec in parsed.sections:
        for text in _sec_texts(sec, parsed):
            for m in _NUM_TITLE.finditer(text):
                if _only_say_on_pay(m.group(2)):
                    n = m.group(1).lower()
                    num = str(int(n) if n.isdigit() else _WORD_NUM[n])
                    title = re.split(r"\s+\|\s+|[;•]", m.group(2))[0].strip(" .:;|—–-")
                    found.setdefault(num, (title, _src(sec.doc_id, sec.name)))
    if len(found) != 1:
        return None
    num, (title, src) = next(iter(found.items()))
    return None if num in used else (num, title, src)


def build_agendas(
    parsed: ParsedDef14A,
    *,
    directors: DirectorExtraction | None = None,
    comp: CompExtraction | None = None,
) -> AgendaBuildResult:
    """Proposal 섹션 → AgendaItem 목록 (agenda_id AG-01…, 이사는 후보별 1A·1B…)."""
    out = AgendaBuildResult()
    props = _proposals(parsed)
    if not props:
        out.warnings.append("Proposal 섹션(PROP-n)을 찾지 못함 — 안건 없음")
    classified = [(pr.num, pr, _classify_prop(pr)) for pr in props]
    n_dir = sum(1 for *_, c in classified if c and c[0] is AgendaType.DIRECTOR_ELECTION)

    def add(**kw: Any) -> AgendaItem:
        item = AgendaItem(agenda_id=f"AG-{len(out.agendas) + 1:02d}", **kw)
        out.agendas.append(item)
        return item

    for num, prop, cls in classified:
        sec = prop.head
        kind, pkind = cls or (AgendaType.OTHER, "unclassified")
        if cls is None:
            out.warnings.append(
                f"Proposal {num} ({sec.doc_id}) 유형 분류 실패 — OTHER: {sec.heading[:80]}"
            )
        vote, rec = board_recommendation(prop, parsed)
        # 본문에 FOR/AGAINST 문장이 없을 때 안건 요약표의 권고 열
        if (
            vote is None
            and pkind != "say_on_frequency"
            and (summ := summary_recommendation(parsed, num))
        ):
            vote, rec = VoteChoice(summ["vote"]), summ
        if pkind == "say_on_frequency" and rec:  # 빈도(1·2·3년) 권고는 FOR/AGAINST로 읽지 않는다
            vote, rec = None, {**rec, "vote": None}
        if vote is None:
            why = "FOR/AGAINST 아님" if rec else "문장 없음"
            out.warnings.append(
                f"Proposal {num} ({sec.doc_id}) 이사회 권고 {why} — 권고 없음(None)"
            )
        facts: dict[str, Any] = {"proposal_kind": pkind, "board_recommendation": rec}
        base: dict[str, Any] = {
            "title": _prop_title(prop),
            "agenda_type": kind,
            "source_doc_ids": _proposal_source_ids(prop, kind),
            "management_rec": vote,  # 원문 FOR/AGAINST가 없으면 None (FOR로 채우지 않는다)
        }

        if kind is AgendaType.DIRECTOR_ELECTION:
            noms = _nominees(prop, parsed, directors, n_dir == 1, out.warnings) if directors else []
            if not noms:
                out.warnings.append(
                    f"Proposal {num} ({sec.doc_id}) 이사 후보 표를 찾지 못함 — 단일 안건"
                )
            for i, d in enumerate(noms):
                dfacts = {**facts, **d.to_extracted_facts()}
                ids = [sec.doc_id, *(s.doc_id for s in d.sources.values())]
                letter = chr(ord("A") + i) if i < 26 else str(i + 1)
                add(
                    **{
                        **base,
                        "proposal_number": f"{num}{letter}",
                        "title": f"Election of Director: {d.name}",
                        "extracted_facts": dfacts,
                        "source_doc_ids": list(dict.fromkeys(ids)),
                    }
                )
            if noms:
                continue

        if kind is AgendaType.AUDITOR_RATIFICATION:
            span_secs = [s.doc_id for s in prop.span]
            fee_tables = [t for d in span_secs for t in parsed.tables if t.section_doc_id == d]
            fee_tables += [
                t
                for s in parsed.sections
                if s.key.startswith("AUDIT-FEES")
                for t in parsed.tables
                if t.section_doc_id == s.doc_id
            ]
            fees = audit_fees(fee_tables, out.warnings) or _fee_table_anywhere(parsed, out.warnings)
            if fees is None:
                out.warnings.append(
                    f"Proposal {num}: 감사·비감사 보수 표 없음 — 비감사 보수 비율 미기재"
                )
            else:
                src = next(iter(fees["fact_sources"].values()))["doc_id"]
                base["source_doc_ids"] = list(dict.fromkeys([*base["source_doc_ids"], src]))
                facts.update(fees)
            found = next(((n, s) for s in prop.span if (n := auditor_name(s.text))), None)
            if found:
                facts["auditor_name"] = found[0]
                facts.setdefault("fact_sources", {})["auditor_name"] = _src(
                    found[1].doc_id, found[1].name
                )

        item = add(**base, proposal_number=str(num), extracted_facts=facts)
        if kind is AgendaType.SAY_ON_PAY and comp is not None:
            out.agendas[-1] = enrich_say_on_pay(item, parsed, comp)
    if not any(a.agenda_type is AgendaType.SAY_ON_PAY for a in out.agendas):
        _add_unnumbered_say_on_pay(parsed, out, add, comp)
    return out


def _add_unnumbered_say_on_pay(
    parsed: ParsedDef14A, out: AgendaBuildResult, add: Any, comp: CompExtraction | None
) -> None:
    """번호 헤딩을 못 찾은 say-on-pay 안건을 결의문·권고 문장 섹션으로 만든다 (#123).
    번호는 원문 번호 언급이 하나로 모일 때만, 아니면 빈 값 + 경고."""
    resolved, rec_hit = _say_on_pay_hits(parsed)
    anchor = resolved or rec_hit
    if anchor is None:
        return
    sec, sentence = anchor
    used = {a.proposal_number.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for a in out.agendas}
    numbered = say_on_pay_number(parsed, used)
    num, title, num_src = numbered if numbered else ("", "", None)
    # 권고는 say-on-pay만 가리키는 권고 문장에서만 읽는다 (같은 섹션의 다른 안건 권고를 쓰지 않게)
    vote: VoteChoice | None = None
    rec: dict[str, Any] | None = None
    if rec_hit is not None and (m := _rec_vote(rec_hit[1], None)):
        vote = VoteChoice(m.group(1).lower())
        rec = {
            "vote": vote.value,
            "sentence": rec_hit[1][:300],
            **_src(rec_hit[0].doc_id, rec_hit[0].name),
        }
    facts: dict[str, Any] = {
        "proposal_kind": "say_on_pay",
        "board_recommendation": rec,
        "say_on_pay_anchor": {"sentence": sentence[:300], **_src(sec.doc_id, sec.name)},
    }
    if num_src:
        facts["proposal_number_source"] = num_src
    out.warnings.append(
        f"say-on-pay 번호 헤딩 없음 — {sec.doc_id}의 결의문·권고 문장으로 안건 생성"
        + ("" if num else " (번호 미확인)")
    )
    if vote is None:
        out.warnings.append(f"say-on-pay ({sec.doc_id}) 이사회 권고 없음 — 권고 없음(None)")
    item = add(
        title=title or (sec.heading if _only_say_on_pay(sec.heading) else sentence[:150]),
        agenda_type=AgendaType.SAY_ON_PAY,
        source_doc_ids=[sec.doc_id],
        management_rec=vote,
        proposal_number=num,
        extracted_facts=facts,
    )
    if comp is not None:
        out.agendas[-1] = enrich_say_on_pay(item, parsed, comp)
