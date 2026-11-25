"""실제 DEF 14A 원문 폴더로 XBRL 보수 대조(#15)를 회사별로 측정한다 (네트워크 없음).

    PYTHONPATH=src python scripts/measure_xbrl_reconcile.py <폴더>   (없으면 KIC_DEF14A_DIR)

회사마다 ecd:PeoTotalCompAmt 발견 여부·최근 연도·IndividualAxis 사용, SCT PEO Total,
reconcile status, missing 원인 분류(SCT 쪽 / XBRL 쪽)를 한 줄씩 출력한다.
"""

from __future__ import annotations

import os
import sys
from collections import Counter
from pathlib import Path

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def measure(path: Path) -> dict[str, object]:
    parsed = parse_def14a(path.read_bytes())
    ex = extract_sct(parsed)
    rec = reconcile_xbrl(parsed, ex)
    facts = [f for f in parsed.facts if f.name == "ecd:PeoTotalCompAmt"]
    ctxs = [c for f in facts if (c := parsed.contexts.get(f.context_ref))]
    years = sorted({(c.end_date or "")[:4] for c in ctxs if c.end_date})
    cause = rec.missing_reason or ("값 불일치" if rec.status == "mismatch" else "")
    if facts and all(f.value is None for f in facts):
        cause += " (XBRL PeoTotalCompAmt 전부 xsi:nil)"
    return {
        "file": path.name,
        "xbrl_facts": len(facts),
        "xbrl_years": f"{years[0]}-{years[-1]}" if years else "",
        "individual_axis": any(c.dims for c in ctxs),
        "sct_conf": ex.confidence,
        "sct": rec.ceo_total_comp_sct_usd,
        "xbrl": rec.ceo_total_comp_xbrl_usd,
        "status": rec.status,
        "cause": cause,
    }


def main() -> None:
    root = Path(sys.argv[1] if len(sys.argv) > 1 else os.environ.get("KIC_DEF14A_DIR", ""))
    paths = sorted(p for p in root.glob("*") if p.suffix.lower() in {".htm", ".html"})
    if not paths:
        sys.exit(f"원문(*.htm) 없음: {root}")
    rows = [measure(p) for p in paths]
    print("| 파일 | XBRL 사실 | 연도 | 차원 | SCT conf | SCT | XBRL | status | 원인 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        print("| " + " | ".join(str(r[k]) for k in r) + " |")
    print(dict(Counter(str(r["status"]) for r in rows)))


if __name__ == "__main__":
    main()
