"""이슈 #9·#13·#14·#18 통합 CLI: 검수용 라벨 템플릿 내보내기 & 보수·이사·각주 Recall@5 일괄 채점."""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any

from eval.label_schema import (
    CompLabel,
    DirectorLabel,
    ExtractionLabelSet,
    FootnoteQueryLabel,
    load_label_set,
    save_label_set,
    score_comp_extraction,
    score_director_extraction,
)
from kic_proxy_agent.engine.tier_engine import RuleEngine
from kic_proxy_agent.schemas import AgendaType, DocumentChunk, MeetingBundle, normalize_cik
from kic_proxy_agent.tools.retrieval import ReadOnlyToolkit, evaluate_recall_at_k

_HONORIFICS = {"mr", "ms", "mrs", "dr", "jr", "sr", "ii", "iii", "iv"}
_TITLE_CUT = re.compile(
    r"\b(?:chief|ceo|president|chair(?:man|woman|person)?|executive|vice|senior|"
    r"evp|svp|vp|officer|director|former|interim|founder|co-founder|technoking)\b",
    re.IGNORECASE,
)
_FN_SUFFIX_RE = re.compile(r"\s*[—–-]\s*Footnote\s+(\S+)\s*$", re.IGNORECASE)
_MARKER_SYMBOLS = {"STAR": "*", "STAR2": "**", "STAR3": "***", "DAGGER": "†", "DDAGGER": "‡"}


def _person_tokens(text: str) -> list[str]:
    m = _TITLE_CUT.search(text)
    head = text[: m.start()] if m and m.start() > 0 else text
    folded = unicodedata.normalize("NFKD", head).encode("ascii", "ignore").decode("ascii")
    return [t for t in re.findall(r"[a-z]{2,}", folded.lower()) if t not in _HONORIFICS]


def _names_match(want: str, candidate: str) -> bool:
    wt, ct = _person_tokens(want), _person_tokens(candidate)
    if not wt or not ct:
        return False
    if len(wt) == 1:
        return wt[0] == ct[-1]
    if len(ct) == 1:
        return ct[0] == wt[-1]
    ws, cs = set(wt), set(ct)
    return ws <= cs or cs <= ws or (wt[-1] == ct[-1] and wt[0] == ct[0])


def _footnote_priority(doc: DocumentChunk) -> int:
    did, sec = doc.doc_id.upper(), doc.section.upper()
    if "SCT" in did or "SUMMARY COMPENSATION" in sec:
        return 0
    if any(k in did or k in sec for k in ("CDA", "COMPENSATION", "DIRECTOR", "PROP-")):
        return 1
    if any(k in did or k in sec for k in ("TABLE-OF-CONTENTS", "TABLE OF CONTENTS", "OWNERSHIP")):
        return 3
    return 2


def _build_footnote_query(fn: DocumentChunk) -> str:
    m = _FN_SUFFIX_RE.search(fn.section)
    if m:
        base = fn.section[: m.start()].strip()
        marker = m.group(1)
    else:
        base = fn.section.strip()
        raw_marker = fn.doc_id.rsplit("-", 1)[-1]
        marker = _MARKER_SYMBOLS.get(raw_marker.upper(), raw_marker)
    return f"{base} Footnote {marker}".strip()


def _iter_batch_meetings(batch_dir: Path) -> list[tuple[int, MeetingBundle]]:
    items: list[tuple[int, MeetingBundle]] = []
    for mpath in sorted(batch_dir.glob("*.meeting.json")):
        mtg = MeetingBundle.model_validate_json(mpath.read_text(encoding="utf-8"))
        meta = mpath.with_name(mpath.name.removesuffix(".meeting.json") + ".json")
        yr = None
        if meta.is_file():
            try:
                yr = json.loads(meta.read_text(encoding="utf-8")).get("year")
            except (OSError, ValueError):
                yr = None
        tail = meta.stem.rsplit("_", 1)[-1]
        m_yr = mtg.meeting_date[:4] if mtg.meeting_date else ""
        if yr:
            year = int(yr)
        elif tail.isdigit() and len(tail) == 4:
            year = int(tail)
        elif m_yr.isdigit() and len(m_yr) == 4:
            year = int(m_yr)
        else:
            year = 2026
        items.append((year, mtg))
    return items


def _peo_total(
    facts: dict[str, Any],
    mtg: MeetingBundle | None = None,
    *,
    peo_name: str | None = None,
) -> float | None:
    sct = facts.get("sct")
    if isinstance(sct, dict) and "peo_total_usd" in sct:
        if sct["peo_total_usd"] is not None:
            return float(sct["peo_total_usd"])
        # 같은 해 복수 PEO(#85 AMZN·SNOW)는 sct.peo_total_usd=None이므로 peo_name으로 개별 행 조회
        if peo_name:
            if mtg is not None:
                for rec in getattr(mtg.xbrl_reconciliation, "peo_reconciliations", ()):
                    rname = getattr(rec, "name", None)
                    rtotal = getattr(rec, "sct_usd", None)
                    if rtotal is None:
                        rtotal = getattr(rec, "sct_total_usd", None)
                    if rname and rtotal is not None and _names_match(peo_name, str(rname)):
                        return float(rtotal)
            rows = (sct.get("extraction") or {}).get("rows") or []
            matched = [
                r
                for r in rows
                if isinstance(r, dict) and r.get("name") and _names_match(peo_name, str(r["name"]))
            ]
            if matched:
                latest = max(matched, key=lambda r: int(r.get("year") or 0))
                amt = ((latest.get("values") or {}).get("total") or {}).get("amount")
                return float(amt) if amt is not None else None
        return None
    val = facts.get("ceo_pay_curr_usd")
    return float(val) if val is not None else None


def _peo_name(facts: dict[str, Any], mtg: MeetingBundle, cik: str) -> str:
    if facts.get("peo_name"):
        return str(facts["peo_name"])
    sct = facts.get("sct")
    if isinstance(sct, dict):
        rows = (sct.get("extraction") or {}).get("rows") or []
        target = sct.get("peo_total_usd")
        best = max(
            (r for r in rows if isinstance(r, dict) and r.get("name")),
            key=lambda r: (
                target is not None
                and ((r.get("values") or {}).get("total") or {}).get("amount") == target,
                int(r.get("year") or 0),
                bool(
                    re.search(
                        r"\b(?:ceo|chief executive|principal executive)\b",
                        str(r["name"]),
                        re.IGNORECASE,
                    )
                ),
                "former" not in str(r["name"]).lower(),
            ),
            default=None,
        )
        if best:
            return str(best["name"])
    for rec in getattr(mtg.xbrl_reconciliation, "peo_reconciliations", ()):
        if getattr(rec, "name", None):
            return str(rec.name)
    return f"{mtg.ticker or cik} PEO"


def export_label_template(batch_dir: Path, out_path: Path) -> ExtractionLabelSet:
    """`ingest batch` 산출물에서 사람 수동 검수용 초안(`verified_by_human=False`)을 생성한다."""
    comp_labels: list[CompLabel] = []
    dir_labels: list[DirectorLabel] = []
    fn_queries: list[FootnoteQueryLabel] = []

    for year, mtg in _iter_batch_meetings(batch_dir):
        cik = normalize_cik(mtg.cik)
        fns = [d for d in mtg.documents if d.kind == "footnote"]
        for ag in mtg.agendas:
            facts = ag.extracted_facts
            if ag.agenda_type is AgendaType.SAY_ON_PAY:
                prev = facts.get("ceo_pay_prev_usd")
                sct = facts.get("sct") if isinstance(facts.get("sct"), dict) else {}
                doc_ids = sct.get("doc_ids") or ag.source_doc_ids
                pname = _peo_name(facts, mtg, cik)
                comp_labels.append(
                    CompLabel(
                        cik=cik,
                        year=year,
                        peo_name=pname,
                        peo_total_usd=_peo_total(facts, mtg, peo_name=pname),
                        peo_prev_total_usd=float(prev) if prev is not None else None,
                        table_doc_id=doc_ids[0] if doc_ids else None,
                        footnote_doc_ids=[d.doc_id for d in fns if "SCT" in d.doc_id][:5],
                    )
                )
            elif ag.agenda_type is AgendaType.DIRECTOR_ELECTION:
                dir_labels.append(
                    DirectorLabel(
                        cik=cik,
                        year=year,
                        director_name=str(facts.get("director_name") or ag.title),
                        outside_boards=facts.get("outside_boards"),
                        attendance_pct=facts.get("attendance_pct"),
                        attendance_below_75=facts.get("attendance_below_75"),
                        is_independent=facts.get("is_independent"),
                        is_comp_committee_chair=facts.get("is_comp_committee_chair"),
                        source_doc_id=ag.source_doc_ids[0] if ag.source_doc_ids else None,
                    )
                )
        prioritized_fns = sorted(fns, key=_footnote_priority)
        for idx, fn in enumerate(prioritized_fns[:2], start=1):
            fn_queries.append(
                FootnoteQueryLabel(
                    query_id=f"{mtg.ticker or cik}-{year}-FN-{idx}",
                    cik=cik,
                    year=year,
                    query=_build_footnote_query(fn),
                    expected_doc_ids=[fn.doc_id],
                )
            )

    draft = ExtractionLabelSet(
        verified_by_human=False,
        comp_labels=comp_labels,
        director_labels=dir_labels,
        footnote_queries=fn_queries,
    )
    save_label_set(draft, out_path)
    return draft


def score_batch_against_labels(
    labels_path: Path,
    batch_dir: Path,
    *,
    k: int = 5,
    allow_unverified: bool = False,
) -> dict[str, Any]:
    """검수 확정된 `ExtractionLabelSet`으로 #13(보수)·#14(이사)·#18(각주 Recall@5)을 일괄 채점한다."""
    labels = load_label_set(labels_path)
    if not labels.verified_by_human and not allow_unverified:
        raise ValueError(
            "사람 검수(verified_by_human=true)가 완료되지 않은 초안 파일은 채점할 수 없습니다"
        )

    comp_preds: dict[tuple[str, int], float | None] = {}
    dir_preds: dict[tuple[str, int, str], dict[str, Any]] = {}
    by_cik_year: dict[tuple[str, int], MeetingBundle] = {}
    sop_facts_by_key: dict[tuple[str, int], dict[str, Any]] = {}

    for year, mtg in _iter_batch_meetings(batch_dir):
        cik = normalize_cik(mtg.cik)
        by_cik_year[(cik, year)] = mtg
        for ag in mtg.agendas:
            facts = ag.extracted_facts
            if ag.agenda_type is AgendaType.SAY_ON_PAY:
                sop_facts_by_key[(cik, year)] = facts
                comp_preds[(cik, year)] = _peo_total(facts, mtg)
            elif ag.agenda_type is AgendaType.DIRECTOR_ELECTION:
                name = str(facts.get("director_name") or ag.title)
                dir_preds[(cik, year, name)] = facts

    for lb in labels.comp_labels:
        key = (lb.cik, lb.year)
        if key in sop_facts_by_key:
            comp_preds[key] = _peo_total(
                sop_facts_by_key[key], by_cik_year.get(key), peo_name=lb.peo_name
            )

    eng = RuleEngine()
    fn_total, fn_hits = 0, 0
    fn_missed: list[str] = []
    queries_by_mtg: dict[tuple[str, int], list[tuple[str, set[str]]]] = {}
    for fq in labels.footnote_queries:
        queries_by_mtg.setdefault((fq.cik, fq.year), []).append(
            (fq.query, set(fq.expected_doc_ids))
        )
    for key, qset in queries_by_mtg.items():
        mtg = by_cik_year.get(key)
        if mtg is None:
            fn_total += len(qset)
            fn_missed.extend(q for q, _ in qset)
            continue
        rep = evaluate_recall_at_k(ReadOnlyToolkit(mtg, eng), qset, k=k)
        fn_total += rep.total_queries
        fn_hits += rep.hits
        fn_missed.extend(rep.missed_queries)

    recall_pct = round((fn_hits / fn_total) * 100.0, 2) if fn_total else 0.0
    return {
        "comp": score_comp_extraction(labels.comp_labels, comp_preds),
        "directors": score_director_extraction(labels.director_labels, dir_preds),
        "footnote_recall_at_5": {
            "k": k,
            "total_queries": fn_total,
            "hits": fn_hits,
            "recall_at_k_pct": recall_pct,
            "missed_queries": fn_missed,
        },
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(description="#9·#13·#14·#18 추출 라벨 템플릿 & 일괄 채점 CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_exp = sub.add_parser("export-template")
    p_exp.add_argument("--batch-dir", type=Path, required=True)
    p_exp.add_argument("--out", type=Path, required=True)

    p_sc = sub.add_parser("score")
    p_sc.add_argument("--labels", type=Path, required=True)
    p_sc.add_argument("--batch-dir", type=Path, required=True)
    p_sc.add_argument("--top-k", type=int, default=5)
    p_sc.add_argument("--allow-unverified", action="store_true")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "export-template":
            draft = export_label_template(args.batch_dir, args.out)
            print(
                f"[#9 초안 생성] 보수 {len(draft.comp_labels)} · 이사 {len(draft.director_labels)} · "
                f"각주질의 {len(draft.footnote_queries)} -> {args.out} (원문 검수 후 verified_by_human=true 전환)"
            )
            return 0
        rep = score_batch_against_labels(
            args.labels, args.batch_dir, k=args.top_k, allow_unverified=args.allow_unverified
        )
    except (OSError, ValueError) as exc:
        print(f"[실패] {exc}", file=sys.stderr)
        return 1

    c, d, fn = rep["comp"], rep["directors"], rep["footnote_recall_at_5"]
    print(f"[#13 보수 표] {c['accuracy_pct']:.2f}% ({c['correct']}/{c['total']})")
    print(
        f"[#14 이사 추출] {d['accuracy_pct']:.2f}% ({d['correct']}/{d['total']}) fields={d['field_accuracy']}"
    )
    print(
        f"[#18 각주 Recall@{fn['k']}] {fn['recall_at_k_pct']:.2f}% ({fn['hits']}/{fn['total_queries']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
