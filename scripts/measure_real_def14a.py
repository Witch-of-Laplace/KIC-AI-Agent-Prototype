"""실원문 DEF 14A 폴더의 안건·이사 추출 품질 측정 (Block 2~3 · 이슈 #14·#16, 네트워크 없음).

    python scripts/measure_real_def14a.py <폴더> [--json 결과.json]

폴더 안 *.htm 마다 parse_def14a → extract_sct → extract_directors → build_agendas를 돌려
회사별 안건 수·유형, 이사회 권고 추출률, 이사 수, 이사 필드 추출률, 비감사 보수 비율 발견 여부를 표로 낸다.
원문 정답(후보 수·주주제안 수)과의 비교는 호출부(opt-in 테스트)가 한다.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

from kic_proxy_agent.ingest.agenda_builder import build_agendas
from kic_proxy_agent.ingest.comp_extract import extract_sct
from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.director_extract import extract_directors
from kic_proxy_agent.schemas import AgendaType

_SHORT = {
    AgendaType.DIRECTOR_ELECTION: "dir",
    AgendaType.SAY_ON_PAY: "sop",
    AgendaType.AUDITOR_RATIFICATION: "aud",
    AgendaType.SHAREHOLDER_PROPOSAL: "shp",
}


def measure(path: Path) -> dict[str, Any]:
    parsed = parse_def14a(path.read_bytes())
    comp = extract_sct(parsed)
    dirs = extract_directors(parsed)
    built = build_agendas(parsed, directors=dirs, comp=comp)
    kinds: Counter[str] = Counter()
    props: set[str] = set()
    rec = 0
    for a in built.agendas:
        pk = a.extracted_facts.get("proposal_kind")
        k = _SHORT.get(a.agenda_type, "unc" if pk == "unclassified" else "oth")
        kinds[k] += 1
        num = a.proposal_number.rstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ")
        if num not in props:
            props.add(num)
            rec += a.extracted_facts.get("board_recommendation", {}) is not None and (
                (a.extracted_facts.get("board_recommendation") or {}).get("vote") is not None
            )
    n = len(dirs.directors)
    fees = next(
        (a.extracted_facts for a in built.agendas if "non_audit_fee_ratio" in a.extracted_facts),
        None,
    )

    def rate(field: str) -> int:
        return sum(1 for d in dirs.directors if field in d.sources)

    return {
        "file": path.name,
        "ticker": path.stem.split("_")[-1],
        "proposals": len(props),
        "agendas": len(built.agendas),
        "kinds": dict(kinds),
        "rec_found": rec,
        "directors": n,
        "director_names": [d.name for d in dirs.directors],
        "indep": rate("is_independent"),
        "boards": rate("outside_boards"),
        "committees": rate("committees"),
        "attendance": sum(
            1
            for d in dirs.directors
            if d.attendance_pct is not None or d.attendance_below_75 is not None
        ),
        "fee_ratio": fees["non_audit_fee_ratio"] if fees else None,
        "titles": [
            f"{a.proposal_number}:{a.agenda_type.value}:{a.title[:60]}" for a in built.agendas
        ],
        "warnings": built.warnings + dirs.warnings,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("folder")
    ap.add_argument("--json")
    args = ap.parse_args(argv)
    rows = [measure(p) for p in sorted(Path(args.folder).glob("*.htm"))]
    print("ticker props agendas kinds rec dirs indep boards comm attend fee_ratio")
    for r in rows:
        kinds = ",".join(f"{k}{v}" for k, v in sorted(r["kinds"].items()))
        print(
            f"{r['ticker']:5} {r['proposals']:5} {r['agendas']:7} {kinds:22} "
            f"{r['rec_found']}/{r['proposals']} {r['directors']:4} {r['indep']:5} "
            f"{r['boards']:6} {r['committees']:4} {r['attendance']:6} {r['fee_ratio']}"
        )
    if args.json:
        Path(args.json).write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
