"""이슈 #88: 비-DEF 14A 해외 발행사(FPI) 제외 필터 및 평가 표본 1:1 재균형 단위 테스트."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path

import pytest

from eval.build_targets import _load_sec_user_agent, build_targets, main
from eval.npx_matcher import (
    SUBMISSIONS_BASE,
    SUBMISSIONS_URL,
    fetch_def14a_eligibility,
    filter_us_npx_records,
    has_def14a_in_submissions,
    load_def14a_eligibility_from_cache,
    load_non_def14a_ciks_from_batch_summary,
)
from eval.sample_selector import select_eval_sample, select_pilot_targets
from kic_proxy_agent.schemas import AgendaType, NpxVoteRecord, VoteChoice


def _sub(forms: list[str], dates: list[str], files: list[dict] | None = None) -> dict:
    return {"filings": {"recent": {"form": forms, "filingDate": dates}, "files": files or []}}


def _put(root: Path, url: str, payload: dict) -> None:
    key = hashlib.sha256(url.encode()).hexdigest()
    p = root / key[:2] / key
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload), encoding="utf-8")


def _npx(i: int, vote: VoteChoice) -> NpxVoteRecord:
    return NpxVoteRecord(
        issuer_name=f"Co {i}",
        cik=f"{i:010d}",
        cusip=f"{300000000 + i}",
        meeting_date="2026-05-14",
        proposal_desc="Advisory Vote on Executive Compensation",
        agenda_type=AgendaType.SAY_ON_PAY,
        management_rec=VoteChoice.FOR,
        kic_vote=vote,
        filing_year=2026,
    )


def _fail(cik: str, err: str) -> dict[str, str]:
    return {"key": f"{int(cik)}_2026", "status": "failed", "cik": cik, "error": err}


def test_def14a_submissions_cache_and_older_pages(tmp_path: Path) -> None:
    assert has_def14a_in_submissions(_sub(["DEF 14A"], ["2025-12-10"]), since="2024-01-01")
    assert not has_def14a_in_submissions(_sub(["20-F"], ["2025-03-01"]), since="2024-01-01")
    assert not has_def14a_in_submissions(_sub(["DEF 14A"], ["2021-04-01"]), since="2024-01-01")

    cdir = tmp_path / "edgar"
    us, fpi, bank, miss = "0000320193", "0000814052", "0000019617", "0000999999"
    pg = "CIK0000019617-submissions-001.json"
    bsub = _sub(["424B2"], ["2026-05-20"], [{"name": pg, "filingTo": "2026-05-10"}])
    _put(cdir, SUBMISSIONS_URL.format(cik=us), _sub(["DEF 14A"], ["2026-01-09"]))
    _put(cdir, SUBMISSIONS_URL.format(cik=fpi), _sub(["20-F", "6-K"], ["2026-02-20", "2026-04-01"]))
    _put(cdir, SUBMISSIONS_URL.format(cik=bank), bsub)
    # 424B2 대량 발행 은행은 미캐시 older page가 있으면 오탐 제외하지 않고 unknown 유지
    e1, x1, u1 = load_def14a_eligibility_from_cache([us, fpi, bank, miss], cdir, since="2024-01-01")
    assert e1 == {us} and x1 == {fpi} and u1 == {bank, miss}

    routes = {
        SUBMISSIONS_URL.format(cik=bank): bsub,
        SUBMISSIONS_BASE + pg: {"form": ["DEF 14A"], "filingDate": ["2026-04-07"]},
        SUBMISSIONS_URL.format(cik=fpi): _sub(["40-F"], ["2026-03-01"]),
    }

    class Fake:
        def get(self, url: str, *, use_cache: bool = True) -> bytes:
            return json.dumps(routes[url]).encode()

    e2, x2, u2 = fetch_def14a_eligibility([bank, fpi, miss], Fake(), since="2024-01-01")
    assert e2 == {bank} and x2 == {fpi} and u2 == {miss}


def test_batch_summary_and_rebalanced_sampling(tmp_path: Path) -> None:
    p = tmp_path / "summary.json"
    companies = [_fail("0000814052", "DEF 14A가 없습니다"), _fail("0000045012", "주총일 불일치")]
    failures = [{"key": "1648416_2026", "error": "CIK 0001648416의 DEF 14A가 없습니다"}]
    p.write_text(json.dumps({"companies": companies, "failures": failures}), encoding="utf-8")
    assert load_non_def14a_ciks_from_batch_summary(p) == {"0000814052", "0001648416"}

    # 반대 5곳 중 2곳·찬성 6곳 중 1곳 FPI → 제외 후 3:3=6곳 재균형
    recs = [_npx(i, VoteChoice.AGAINST if i <= 5 else VoteChoice.FOR) for i in range(1, 12)]
    fpi = {"0000000004", "0000000005", "0000000006"}
    assert len(filter_us_npx_records(recs, exclude_ciks=fpi)) == 8
    sel = select_eval_sample(recs, target_year=2026, seed=2026, exclude_ciks=fpi)
    assert sel.against_count == 3 and sel.for_sampled_count == 3 and len(sel.rows) == 6
    assert sel.excluded_non_def14a_against == 2 and sel.excluded_non_def14a_for == 1
    assert not ({r.cik for r in sel.rows} & fpi)
    assert not (
        {r.cik for r in select_pilot_targets(recs, target_year=2026, count=5, exclude_ciks=fpi)}
        & fpi
    )


def test_build_targets_cache_summary_and_live_check(tmp_path: Path) -> None:
    kic, out, cdir = tmp_path / "kic", tmp_path / "targets", tmp_path / "edgar"
    kic.mkdir(parents=True)
    recs = [_npx(i, VoteChoice.AGAINST if i <= 3 else VoteChoice.FOR) for i in range(1, 9)]
    (kic / "13f_2025-12-31.json").write_text(json.dumps({"holdings": []}), encoding="utf-8")
    (kic / "npx_2026.json").write_text(
        json.dumps({"records": [r.model_dump() for r in recs]}), encoding="utf-8"
    )

    _put(cdir, SUBMISSIONS_URL.format(cik="0000000001"), _sub(["20-F"], ["2026-03-01"]))
    _put(cdir, SUBMISSIONS_URL.format(cik="0000000002"), _sub(["DEF 14A"], ["2026-04-01"]))
    sm = tmp_path / "summary.json"
    sm.write_text(
        json.dumps({"companies": [_fail("0000000004", "DEF 14A가 없습니다")]}), encoding="utf-8"
    )

    argv = ["--kic-dir", str(kic), "--out-dir", str(out), "--year", "2026", "--pilot-count", "4"]
    assert main([*argv, "--edgar-cache-dir", str(cdir), "--batch-summary", str(sm)]) == 0
    rows = list(csv.DictReader((out / "eval_2026.csv").open(encoding="utf-8-sig", newline="")))
    assert len(rows) == 4 and not ({"0000000001", "0000000004"} & {r["cik"] for r in rows})
    mf = json.loads((out / "eval_2026.manifest.json").read_text(encoding="utf-8"))
    assert mf["excluded_non_def14a_against"] == 1 and mf["excluded_non_def14a_for"] == 1

    class LiveFake:
        def get(self, url: str, *, use_cache: bool = True) -> bytes:
            form = "20-F" if url.endswith("CIK0000000003.json") else "DEF 14A"
            return json.dumps(_sub([form], ["2026-04-01"])).encode()

    kw = {"kic_dir": kic, "out_dir": tmp_path / "live", "target_year": 2026, "pilot_count": 4}
    live = build_targets(
        **kw, edgar_cache_dir=cdir, batch_summary=sm, check_def14a=True, edgar_client=LiveFake()
    )
    assert live["eval_against"] == 1 and live["eval_for_sampled"] == 1
    assert live["excluded_non_def14a_against"] == 2


def test_build_targets_loads_sec_user_agent_from_dotenv_and_handles_edgar_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('SEC_USER_AGENT="Dokseo Team test@school.ac.kr"\n', encoding="utf-8")
    _load_sec_user_agent(paths=(env_file,))
    assert os.environ["SEC_USER_AGENT"] == "Dokseo Team test@school.ac.kr"

    # SEC_USER_AGENT가 없으면 트레이스백 대신 [실패] 메시지와 종료 코드 1 반환
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.chdir(tmp_path)
    env_file.unlink()
    kic = tmp_path / "kic"
    kic.mkdir()
    (kic / "13f_2025-12-31.json").write_text(json.dumps({"holdings": []}), encoding="utf-8")
    (kic / "npx_2026.json").write_text(
        json.dumps({"records": [_npx(1, VoteChoice.AGAINST).model_dump()]}), encoding="utf-8"
    )
    monkeypatch.setattr("eval.build_targets.ROOT", tmp_path)
    rc = main(
        [
            "--kic-dir",
            str(kic),
            "--out-dir",
            str(tmp_path / "out"),
            "--edgar-cache-dir",
            str(tmp_path / "empty_cache"),
            "--check-def14a",
        ]
    )
    assert rc == 1
    assert "[실패]" in capsys.readouterr().err
