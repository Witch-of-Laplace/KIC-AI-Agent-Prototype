"""평가 표본 일괄 수집·추출 (블록 1~4 · 이슈 #28).

표본 목록(CSV/JSON: cik 또는 ticker, year)을 받아 회사마다
EDGAR 수집 → DEF 14A 파서(#12) → 보수 표(#13)·이사(#14) 추출 → 품질 게이트(#15)를 돌리고,
회사별 결과 JSON(`{key}.json`)·MeetingBundle(`{key}.meeting.json`)·`summary.json`을 쓴다.

- 이미 status=ok인 결과가 있으면 다시 돌리지 않는다 (`force=True`로 무시). 실패·부분 성공은 재시도.
- 한 회사·한 단계의 예외는 기록만 하고 다음으로 넘어간다.
- 선행 추출기 모듈이 아직 없으면 그 단계는 skipped(사유 포함)로 남는다. 값을 지어내지 않는다.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from kic_proxy_agent.engine import quality_gate
from kic_proxy_agent.ingest.def14a_parser import ParsedDef14A
from kic_proxy_agent.ingest.edgar_client import DEFAULT_CACHE_DIR
from kic_proxy_agent.ingest.security_map import load_ticker_ciks, normalize_ticker
from kic_proxy_agent.schemas import MeetingBundle, normalize_cik
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider

DEFAULT_BATCH_DIR = DEFAULT_CACHE_DIR.parent / "batch"
Stage = Callable[[ParsedDef14A, MeetingBundle], Any]


class StageSkipped(Exception):
    """선행 모듈·입력이 없어 이 단계를 돌릴 수 없음 (실패가 아니라 보류)."""


class StageFailed(Exception):
    """단계는 돌았지만 결과가 실패(예: 품질 게이트 불통과). data는 기록용으로 남긴다."""

    def __init__(self, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.data = data


@dataclass(frozen=True)
class SampleEntry:
    ref: str  # CIK(숫자) 또는 ticker(대문자)
    year: int | None = None  # 주총 연도 = DEF 14A 접수 연도. None이면 최신
    # 주총일(YYYY-MM-DD). 있으면 year보다 우선해 그 주총의 DEF 14A를 고른다 (N-PX 연도 ≠ 접수 연도)
    meeting_date: str | None = None

    @property
    def key(self) -> str:
        safe = re.sub(r"[^A-Za-z0-9-]", "", self.ref)
        return f"{safe}_{self.year or 'latest'}"


def _entry(row: dict[str, Any], where: str) -> SampleEntry:
    cik = str(row.get("cik") or "").strip()
    ticker = str(row.get("ticker") or "").strip()
    if not cik and not ticker:
        raise ValueError(f"{where}: cik 또는 ticker가 필요합니다")
    if cik and not cik.isdigit():
        raise ValueError(f"{where}: cik는 숫자여야 합니다 ({cik})")
    raw_year = str(row.get("year") or row.get("meeting_year") or "").strip()
    if raw_year and not re.fullmatch(r"\d{4}", raw_year):
        raise ValueError(f"{where}: 연도는 4자리 숫자여야 합니다 ({raw_year})")
    raw_date = str(row.get("meeting_date") or "").strip()
    if raw_date:
        try:
            if date.fromisoformat(raw_date).isoformat() != raw_date:
                raise ValueError(raw_date)
        except ValueError as e:
            raise ValueError(f"{where}: meeting_date는 YYYY-MM-DD여야 합니다 ({raw_date})") from e
    ref = str(int(cik)) if cik else normalize_ticker(ticker)
    return SampleEntry(ref, int(raw_year) if raw_year else None, raw_date or None)


def load_sample_list(path: Path) -> list[SampleEntry]:
    """CSV(머리행 cik,ticker,year) 또는 JSON(목록 또는 {"companies": [...]}) → 중복 없는 목록."""
    if path.suffix.lower() == ".json":
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("companies", []) if isinstance(data, dict) else data
        entries = [_entry(r, f"{i + 1}번째 항목") for i, r in enumerate(rows)]
    else:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            entries = [_entry(r, f"{i + 2}행") for i, r in enumerate(reader)]
    return list(dict.fromkeys(entries))


# --- 블록 3·4 단계 (선행 PR이 머지되기 전에는 skipped) ---------------------------------


def _comp_stage(parsed: ParsedDef14A, bundle: MeetingBundle) -> Any:
    try:
        from kic_proxy_agent.ingest.comp_extract import extract_sct
    except ImportError as e:
        raise StageSkipped("보수 표 추출기(#13 comp_extract) 없음") from e
    return extract_sct(parsed).model_dump(mode="json")


def _director_stage(parsed: ParsedDef14A, bundle: MeetingBundle) -> Any:
    try:
        from kic_proxy_agent.ingest.director_extract import extract_directors
    except ImportError as e:
        raise StageSkipped("이사 추출기(#14 director_extract) 없음") from e
    return extract_directors(parsed).model_dump(mode="json")


def _gate_stage(parsed: ParsedDef14A, bundle: MeetingBundle) -> Any:
    # XBRL 대조(#13 reconcile_xbrl)가 없으면 bundle의 기본값(matched)만 보고 통과해 버린다
    if not hasattr(quality_gate, "reconcile_xbrl"):
        raise StageSkipped("XBRL 대조(#13 reconcile_xbrl) 없음")
    gate = quality_gate.run_quality_gate(bundle)
    data = {
        "xbrl_reconciliation": bundle.xbrl_reconciliation.model_dump(mode="json"),
        **gate.model_dump(mode="json"),
    }
    if not gate.passed:  # 불통과는 실패 건으로 목록화하고 재실행 때 다시 시도한다
        raise StageFailed("품질 게이트 불통과: " + "; ".join(gate.reasons), data)
    return data


def default_stages(provider: EdgarSecProvider | None = None) -> dict[str, Stage]:
    """provider를 주면 fetch_meeting이 이미 만든 SCT·이사 추출(comp_fallback 포함)을 재사용한다."""
    if provider is None:
        return {"comp": _comp_stage, "directors": _director_stage, "gate": _gate_stage}

    def comp(parsed: ParsedDef14A, bundle: MeetingBundle) -> Any:
        ex = provider.comp_extractions.get(bundle.meeting_id)
        return ex.model_dump(mode="json") if ex is not None else _comp_stage(parsed, bundle)

    def directors(parsed: ParsedDef14A, bundle: MeetingBundle) -> Any:
        ex = provider.director_extractions.get(bundle.meeting_id)
        return ex.model_dump(mode="json") if ex is not None else _director_stage(parsed, bundle)

    return {"comp": comp, "directors": directors, "gate": _gate_stage}


# --- 실행 ----------------------------------------------------------------------


def _error(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def collect_one(
    entry: SampleEntry,
    provider: EdgarSecProvider,
    stages: dict[str, Stage],
    resolve_ticker: Callable[[str], str],
) -> tuple[dict[str, Any], MeetingBundle | None]:
    result: dict[str, Any] = {"key": entry.key, "ref": entry.ref, "year": entry.year}
    result.update(status="failed", cik=None, error=None, stages={})
    try:
        cik = entry.ref if entry.ref.isdigit() else resolve_ticker(entry.ref)
        result["cik"] = normalize_cik(cik)
        bundle = provider.fetch_meeting(cik, year=entry.year, meeting_date=entry.meeting_date)
    except Exception as e:  # noqa: BLE001 — 회사 하나의 실패가 일괄 실행을 멈추지 않게
        result["error"] = _error(e)
        result["stages"]["fetch"] = {"status": "failed", "error": result["error"]}
        return result, None
    parsed = provider.parsed_documents[bundle.meeting_id]
    result.update(
        meeting_id=bundle.meeting_id,
        company_name=bundle.company_name,
        ticker=bundle.ticker,
        meeting_date=bundle.meeting_date or None,
        filing_url=bundle.filing_url,
        filing_hash=bundle.filing_hash,
    )
    result["stages"]["fetch"] = {"status": "ok"}
    result["stages"]["parse"] = {
        "status": "ok",
        "sections": [s.doc_id for s in parsed.sections],
        "tables": len(parsed.tables),
        "footnotes": len(parsed.footnotes),
        "xbrl_facts": len(parsed.facts),
    }
    for name, stage in stages.items():
        try:
            result["stages"][name] = {"status": "ok", "data": stage(parsed, bundle)}
        except StageSkipped as e:
            result["stages"][name] = {"status": "skipped", "reason": str(e)}
        except StageFailed as e:
            result["stages"][name] = {"status": "failed", "error": str(e), "data": e.data}
        except Exception as e:  # noqa: BLE001 — 실데이터에서 추출기 예외가 나도 다음 단계·회사로
            result["stages"][name] = {"status": "failed", "error": _error(e)}
    ok = all(s["status"] == "ok" for s in result["stages"].values())
    result["status"] = "ok" if ok else "partial"
    return result, bundle


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def _cached(out_dir: Path, entry: SampleEntry) -> dict[str, Any] | None:
    path = out_dir / f"{entry.key}.json"
    if not path.exists() or not (out_dir / f"{entry.key}.meeting.json").exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if data.get("status") == "ok" else None


def _problem(res: dict[str, Any]) -> str:
    if res.get("error"):
        return res["error"]
    bad = {
        k: s.get("error") or s.get("reason")
        for k, s in res["stages"].items()
        if s["status"] != "ok"
    }
    return "; ".join(f"{k}: {v}" for k, v in bad.items())


def run_batch(
    entries: list[SampleEntry],
    provider: EdgarSecProvider,
    out_dir: Path = DEFAULT_BATCH_DIR,
    *,
    stages: dict[str, Stage] | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """표본 전체를 돌리고 요약(summary.json과 같은 dict)을 돌려준다."""
    stages = default_stages(provider) if stages is None else stages
    ticker_ciks: dict[str, str] | None = None

    def resolve_ticker(ticker: str) -> str:
        nonlocal ticker_ciks
        if ticker_ciks is None:
            ticker_ciks = load_ticker_ciks(provider.client)
        if ticker not in ticker_ciks:
            raise LookupError(f"ticker {ticker}의 CIK를 company_tickers.json에서 찾지 못함")
        return ticker_ciks[ticker]

    rows: list[dict[str, Any]] = []
    for entry in entries:
        res = None if force else _cached(out_dir, entry)
        from_cache = res is not None
        if res is None:
            res, bundle = collect_one(entry, provider, stages, resolve_ticker)
            _write(out_dir / f"{entry.key}.json", json.dumps(res, ensure_ascii=False, indent=1))
            if bundle is not None:
                _write(out_dir / f"{entry.key}.meeting.json", bundle.model_dump_json(indent=1))
        rows.append(
            {
                "key": entry.key,
                "status": res["status"],
                "cik": res.get("cik"),
                "meeting_id": res.get("meeting_id"),
                "from_cache": from_cache,
                "stages": {k: s["status"] for k, s in res["stages"].items()},
                "error": None if res["status"] == "ok" else _problem(res),
            }
        )
    count = {s: sum(r["status"] == s for r in rows) for s in ("ok", "partial", "failed")}
    summary = {
        "total": len(rows),
        **count,
        "from_cache": sum(r["from_cache"] for r in rows),
        "companies": rows,
        "failures": [{"key": r["key"], "error": r["error"]} for r in rows if r["status"] != "ok"],
    }
    _write(out_dir / "summary.json", json.dumps(summary, ensure_ascii=False, indent=1))
    return summary
