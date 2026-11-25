"""8-K Item 5.07 파서 실데이터 측정 (이슈 #6) — EDGAR 캐시만 읽는 오프라인 재생, 네트워크 없음.

사용: python scripts/measure_vote_results.py <EDGAR 캐시 폴더> <CIK 목록 폴더|CIK ...> [--json 출력]
CIK 목록 폴더를 주면 그 안의 <CIK>.json 파일 이름을 표본으로 쓴다 (예: data/cache/kic/vote_results).

submissions JSON은 캐시하지 않으므로(use_cache=False) load_vote_results를 그대로 재생할 수 없다.
대신 캐시의 8-K 원문 중 Item 5.07이 있는 문서를 인라인 XBRL 표지(dei:EntityCentralIndexKey·
DocumentType·DocumentPeriodEndDate)로 회사·날짜에 묶어 parse_item_507에 넣는다.
표지 태그가 없는 문서는 회사를 알 수 없어 "표지 없음"으로 센다. 캐시는 읽기만 한다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kic_proxy_agent.ingest.vote_results import parse_item_507
from kic_proxy_agent.schemas import AgendaType

_DEI = r'name="dei:{}"[^>]*>(.*?)</ix:nonNumeric>'


def _dei(html: str, name: str) -> str | None:
    m = re.search(_DEI.format(name), html, re.DOTALL)
    return re.sub(r"<[^>]+>|&#160;|&nbsp;", " ", m.group(1)).strip() if m else None


def _reason(skip: str) -> str:
    """'위치: 사유'에서 숫자·머리행 내용을 지운 사유 유형."""
    reason = skip.split(": ", 1)[-1]
    return re.sub(r"\d+", "N", re.sub(r"\[.*\]", "[…]", reason))


Docs = dict[str, list[tuple[str, str, Path]]]


def scan(cache_dir: Path, since: str) -> tuple[Docs, int]:
    """{cik_int: [(문서 날짜, html, 경로)]}, 표지 없는 5.07 문서 수."""
    docs: Docs = defaultdict(list)
    no_cover = 0
    for path in sorted(p for p in cache_dir.rglob("*") if p.is_file()):
        html = path.read_bytes().decode("utf-8", errors="replace")
        if "5.07" not in html:
            continue
        cik, form = _dei(html, "EntityCentralIndexKey"), _dei(html, "DocumentType")
        if not cik or not form or not form.startswith("8-K"):
            no_cover += form is None
            continue
        raw = " ".join((_dei(html, "DocumentPeriodEndDate") or "").split()).replace(" ,", ",")
        try:
            date = datetime.strptime(raw, "%B %d, %Y").strftime("%Y-%m-%d")
        except ValueError:
            date = "?"
        if date != "?" and date < since:
            continue
        docs[str(int(cik))].append((date, html, path))
    return docs, no_cover


def measure(docs: Docs, ciks: list[str]) -> tuple[dict[str, dict[str, object]], Counter[str]]:
    reasons: Counter[str] = Counter()
    rows: dict[str, dict[str, object]] = {}
    for cik in ciks:
        n_docs = n_results = 0
        skipped_all: list[str] = []
        sops: list[list[object]] = []
        for date, html, path in sorted(docs.get(str(int(cik)), [])):
            doc_id = f"{date}:{path.name[:12]}"
            skipped: list[str] = []
            try:
                results = parse_item_507(html, cik=cik, accession_number=doc_id, skipped=skipped)
            except ValueError as e:
                results, skipped = [], [f"{doc_id}: {e}"]
            n_docs += 1
            n_results += len(results)
            skipped_all += skipped
            reasons.update(_reason(s) for s in skipped)
            sops += [
                [doc_id, r.meeting_date, r.votes_for, r.votes_against, r.abstentions]
                + [r.broker_non_votes, r.support_pct(), r.source_section]
                for r in results
                if r.agenda_type is AgendaType.SAY_ON_PAY
            ]
        rows[cik] = {"docs": n_docs, "results": n_results, "skipped": skipped_all, "sop": sops}
    return rows, reasons


def main(argv: list[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(
            encoding="utf-8", errors="replace"
        )  # cp949 콘솔에서 '•' 등으로 죽지 않게
    ap = argparse.ArgumentParser(description="8-K Item 5.07 파서 오프라인 측정")
    ap.add_argument("cache_dir", type=Path)
    ap.add_argument("ciks", nargs="+")
    ap.add_argument("--since", default="2024-01-01")
    ap.add_argument("--json", type=Path, help="회사별 결과를 JSON으로 저장")
    args = ap.parse_args(argv)
    ciks: list[str] = []
    for c in args.ciks:
        p = Path(c)
        ciks += sorted((f.stem for f in p.glob("*.json")), key=int) if p.is_dir() else [c]

    docs, no_cover = scan(args.cache_dir, args.since)
    rows, reasons = measure(docs, ciks)
    with_docs = [r for r in rows.values() if r["docs"]]
    print(
        f"표본 {len(rows)}곳 · 5.07 8-K 캐시 있는 회사 {len(with_docs)} · 표지 없는 문서 {no_cover}"
    )
    print(
        f"say-on-pay 있음 {sum(bool(r['sop']) for r in with_docs)} · "
        f"결과 0건(문서 있음) {sum(r['results'] == 0 for r in with_docs)} · "
        f"결과 0건(문서 없음 포함) {sum(r['results'] == 0 for r in rows.values())}"
    )
    print(f"결과 합계 {sum(r['results'] for r in rows.values())} · 제외 표 {sum(reasons.values())}")  # type: ignore[misc]
    print("\n[제외 사유 유형]")
    for reason, n in reasons.most_common(40):
        print(f"{n:6d}  {reason[:150]}")
    if args.json:
        args.json.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
