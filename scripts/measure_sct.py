"""실제 DEF 14A 원문 폴더의 SCT 추출 측정 (이슈 #13, 네트워크 없음).

사용: uv run python scripts/measure_sct.py <원문 폴더> [--issues]
파일마다 SCT 표 발견 여부·행 수·confidence·PEO Total·XBRL ecd:PeoTotalCompAmt(같은 연도)를 표로 찍는다.
XBRL 값은 대조용으로만 보여 주고 추출 값에 섞지 않는다.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from kic_proxy_agent.engine.quality_gate import reconcile_xbrl
from kic_proxy_agent.ingest.comp_extract import extract_sct, peo_total
from kic_proxy_agent.ingest.def14a_parser import parse_def14a


def _fmt(v: float | None) -> str:
    return "-" if v is None else f"{v:,.0f}"


def main(argv: list[str]) -> int:
    args = [a for a in argv if not a.startswith("--")]
    if not args:
        print(__doc__)
        return 2
    show = "--issues" in argv
    paths = sorted(p for p in Path(args[0]).iterdir() if p.suffix.lower() in {".htm", ".html"})
    print("ticker | SCT 표 | 행 | conf | PEO Total | XBRL PEO Total | 대조 | 첫 issue")
    high = 0
    for p in paths:
        parsed = parse_def14a(p.read_bytes())
        ex = extract_sct(parsed)
        peo = peo_total(ex, parsed)
        rec = reconcile_xbrl(parsed, ex)
        high += ex.confidence == "high"
        first = ex.issues[0] if ex.issues else ""
        ticker = p.stem.split("_")[-1]
        print(
            f"{ticker} | {ex.table_doc_id or '없음'} | {len(ex.rows)} | {ex.confidence} | "
            f"{_fmt(peo.amount if peo else None)} | {_fmt(rec.ceo_total_comp_xbrl_usd)} | "
            f"{rec.status} | {first[:80]}"
        )
        if show:
            for i in ex.issues:
                print("    -", i)
    print(f"high {high}/{len(paths)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
