"""DEF 14A 안건 목록 생성 (Block 2~3 · 이슈 #16 마무리).

#12 파서의 Proposal 섹션(SEC-PROP-n)을 AgendaItem으로 만든다.
- 유형: 헤딩(없으면 본문 앞부분) 문구로 분류. say-on-frequency·주식 보상 계획은 AgendaType에 없어
  OTHER + extracted_facts["proposal_kind"]로 구분하고, 분류 못 한 안건은 OTHER + 경고.
- 이사 선임은 샘플 규약대로 후보별 안건(1A, 1B…)으로 펼치고 #14 추출 결과를 붙인다.
- 이사회 권고: 본문의 "recommends … vote FOR/AGAINST" 문장. 못 찾으면 경고 (management_rec은 스키마 기본값).
- say-on-pay ← enrich_say_on_pay(#13), 감사인 ← 감사 보수 표의 비감사 보수 비율(표 없으면 키 없음).
모든 값은 원문 위치(doc_id·section)와 함께 두고, 원문에 없는 값은 만들지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from kic_proxy_agent.ingest.comp_extract import CompExtraction, enrich_say_on_pay
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A, ParsedTable, Section, parse_number
from kic_proxy_agent.ingest.director_extract import DirectorExtraction, DirectorRecord
from kic_proxy_agent.schemas import AgendaItem, AgendaType, VoteChoice

_I = re.IGNORECASE
_PROP_KEY = re.compile(r"^PROP-(\d+)(?:-\d+)?$")
_PREFIX = re.compile(r"^(?:proposal|item)\s*(?:no\.?|number|#)?\s*\w+\s*[:.\-–—]*\s*", _I)
# (패턴, 유형, proposal_kind) — 위에서부터 먼저 맞는 것. 주주제안은 보수 문구가 있어도 먼저 본다.
_T = AgendaType
_KINDS = [
    (re.compile(pat, _I), kind, name)
    for pat, kind, name in [
        (r"(?:share|stock)holder proposal", _T.SHAREHOLDER_PROPOSAL, "shareholder_proposal"),
        # 보수 문맥의 빈도 투표만 (일반 본문의 "frequency"로 오분류하지 않게, #69 리뷰)
        (
            r"say[- ]on[- ]frequency|frequency\b.*(?:compensation|say[- ]on[- ]pay|advisory)",
            _T.OTHER,
            "say_on_frequency",
        ),
        (r"executive (?:officer )?compensation|say[- ]on[- ]pay", _T.SAY_ON_PAY, "say_on_pay"),
        (
            r"ratif\w*.*(?:auditor|accounting firm|accountants)",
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
_REC = re.compile(r"\brecommends?\b.{0,160}?\bvot(?:e|es|ing)\s+[\"“”']?\s*(FOR|AGAINST)\b", _I)
_FIRM = re.compile(r"\b(?:LLP|LLC|L\.L\.P\.)")
_YEAR = re.compile(r"\b((?:19|20)\d\d)\b")
_DASH = {"—", "–", "-", "--"}
_FEE_ROWS = [
    (re.compile(r"^audit[- ]related", _I), "audit_related_fees_usd"),
    (re.compile(r"^audit fees?\b", _I), "audit_fees_usd"),
    (re.compile(r"^tax\b", _I), "tax_fees_usd"),
    (re.compile(r"^all other", _I), "all_other_fees_usd"),
]


@dataclass
class AgendaBuildResult:
    agendas: list[AgendaItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _src(doc_id: str, section: str) -> dict[str, str]:
    return {"doc_id": doc_id, "section": section}


def _proposals(parsed: ParsedDef14A) -> list[tuple[int, Section]]:
    """안건 번호별 섹션 하나 (같은 번호가 여럿이면 본문·표가 가장 많은 것 — 요약표 대신 본문)."""
    best: dict[int, tuple[int, Section]] = {}
    for s in parsed.sections:
        m = _PROP_KEY.match(s.key)
        if not m:
            continue
        num = int(m.group(1))
        size = len(s.text) + sum(
            len(str(t.rows)) for t in parsed.tables if t.section_doc_id == s.doc_id
        )
        if num not in best or size > best[num][0]:
            best[num] = (size, s)
    return [(n, best[n][1]) for n in sorted(best)]


def classify(sec: Section) -> tuple[AgendaType, str] | None:
    """헤딩(못 맞추면 본문 앞 300자) → (유형, proposal_kind). 못 하면 None."""
    for text in (sec.heading, sec.text[:300]):
        for pat, kind, name in _KINDS:
            if pat.search(text):
                return kind, name
    return None


def board_recommendation(
    sec: Section, parsed: ParsedDef14A
) -> tuple[VoteChoice | None, dict[str, Any] | None]:
    """본문(→ 그 섹션 표 칸)의 이사회 권고 문장. (FOR/AGAINST 또는 None, 문장·위치)."""
    texts = [(sec.text, sec.doc_id)]
    texts += [
        (" ".join(c for r in t.rows for c in r), t.doc_id)
        for t in parsed.tables
        if t.section_doc_id == sec.doc_id
    ]
    for text, doc_id in texts:
        for sent in _SENT.split(text):
            if not re.search(r"\brecommend", sent, _I):
                continue
            m = _REC.search(sent)
            info = {"sentence": sent.strip()[:300], **_src(doc_id, sec.name)}
            if m:
                vote = VoteChoice(m.group(1).lower())
                return vote, {"vote": vote.value, **info}
            if re.search(r"\b(?:board|directors)\b", sent, _I):
                return None, {"vote": None, **info}
    return None, None


def _title(sec: Section) -> str:
    return _PREFIX.sub("", sec.heading).strip() or sec.heading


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


def _fee_values(row: list[str]) -> list[float]:
    out = []
    for c in row[1:]:
        c = c.strip()
        if c in ("", "$"):
            continue
        n = 0.0 if c in _DASH else parse_number(c)
        if n is not None:
            out.append(n)
    return out


def audit_fees(tables: list[ParsedTable], warns: list[str]) -> dict[str, Any] | None:
    """감사 보수 표 → 최근 연도 감사·비감사 보수와 비율. 'Audit Fees' 행이 있는 첫 표만 본다.

    비감사 = Audit-Related + Tax + All Other (Audit Fees 외 전부, 위험 쪽으로 넓게).
    """
    for t in tables:
        labels = [re.sub(r"\(.*?\)|[*†‡§]", "", r[0]).strip() if r else "" for r in t.rows]
        if not any(_FEE_ROWS[1][0].match(lb) for lb in labels):
            continue
        header = next((r for r in t.rows if len(_YEAR.findall(" ".join(r[1:]))) >= 1), [])
        years = [int(y) for c in header[1:] for y in _YEAR.findall(c)[:1]]
        pick = years.index(max(years)) if years else 0
        values: dict[str, float] = {}
        for label, row in zip(labels, t.rows, strict=True):
            key = next((k for pat, k in _FEE_ROWS if pat.match(label)), None)
            if key is None:
                continue
            nums = _fee_values(row)
            if (years and len(nums) != len(years)) or (not years and len(nums) != 1):
                warns.append(
                    f"감사 보수 표 {t.doc_id} '{label}' 행의 연도·값 칸이 맞지 않음 — 미추출"
                )
                return None
            values[key] = nums[pick]
        audit = values.get("audit_fees_usd")
        non_audit = sum(v for k, v in values.items() if k != "audit_fees_usd")
        if audit is None or audit + non_audit <= 0:
            return None
        src = _src(t.doc_id, t.section)
        return {
            "audit_fees_usd": audit,
            "non_audit_fees_usd": non_audit,
            "non_audit_fee_ratio": round(non_audit / (audit + non_audit), 4),
            "fee_year": max(years) if years else None,
            "fee_components": values,
            "fact_sources": {
                k: src for k in ("audit_fees_usd", "non_audit_fees_usd", "non_audit_fee_ratio")
            },
        }
    return None


def _nominees(
    sec: Section, parsed: ParsedDef14A, directors: DirectorExtraction, only_director_prop: bool
) -> list[DirectorRecord]:
    own = {sec.doc_id} | {t.doc_id for t in parsed.tables if t.section_doc_id == sec.doc_id}
    named = [d for d in directors.directors if "name" in d.sources]
    hits = [d for d in named if d.sources["name"].doc_id in own]
    if hits or not only_director_prop:
        return hits
    nominee_secs = {s.doc_id for s in parsed.sections if s.key.startswith("DIRECTOR-NOMINEES")}
    nominee_ids = nominee_secs | {
        t.doc_id for t in parsed.tables if t.section_doc_id in nominee_secs
    }
    return [d for d in named if d.sources["name"].doc_id in nominee_ids]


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
        return out
    classified = [(n, s, classify(s)) for n, s in props]
    n_dir = sum(1 for *_, c in classified if c and c[0] is AgendaType.DIRECTOR_ELECTION)

    def add(**kw: Any) -> AgendaItem:
        item = AgendaItem(agenda_id=f"AG-{len(out.agendas) + 1:02d}", **kw)
        out.agendas.append(item)
        return item

    for num, sec, cls in classified:
        kind, pkind = cls or (AgendaType.OTHER, "unclassified")
        if cls is None:
            out.warnings.append(
                f"Proposal {num} ({sec.doc_id}) 유형 분류 실패 — OTHER: {sec.heading[:80]}"
            )
        vote, rec = board_recommendation(sec, parsed)
        if pkind == "say_on_frequency" and rec:  # 빈도(1·2·3년) 권고는 FOR/AGAINST로 읽지 않는다
            vote, rec = None, {**rec, "vote": None}
        if vote is None:
            why = "FOR/AGAINST 아님" if rec else "문장 없음"
            out.warnings.append(f"Proposal {num} ({sec.doc_id}) 이사회 권고 {why} — 기본값 유지")
        facts: dict[str, Any] = {"proposal_kind": pkind, "board_recommendation": rec}
        base: dict[str, Any] = {
            "title": _title(sec),
            "agenda_type": kind,
            "source_doc_ids": [sec.doc_id],
        }
        if vote is not None:  # 원문 권고가 있을 때만 — 없으면 B0가 기본값을 쓰지 않는다
            base["management_rec"] = vote

        if kind is AgendaType.DIRECTOR_ELECTION:
            noms = _nominees(sec, parsed, directors, n_dir == 1) if directors else []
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
            fee_tables = [t for t in parsed.tables if t.section_doc_id == sec.doc_id]
            fee_tables += [
                t
                for s in parsed.sections
                if s.key.startswith("AUDIT-FEES")
                for t in parsed.tables
                if t.section_doc_id == s.doc_id
            ]
            fees = audit_fees(fee_tables, out.warnings)
            if fees is None:
                out.warnings.append(
                    f"Proposal {num}: 감사·비감사 보수 표 없음 — 비감사 보수 비율 미기재"
                )
            else:
                src = next(iter(fees["fact_sources"].values()))["doc_id"]
                base["source_doc_ids"] = [sec.doc_id, src]
                facts.update(fees)
            name = auditor_name(sec.text)
            if name:
                facts["auditor_name"] = name
                facts.setdefault("fact_sources", {})["auditor_name"] = _src(sec.doc_id, sec.name)

        item = add(**base, proposal_number=str(num), extracted_facts=facts)
        if kind is AgendaType.SAY_ON_PAY and comp is not None:
            out.agendas[-1] = enrich_say_on_pay(item, parsed, comp)
    return out
