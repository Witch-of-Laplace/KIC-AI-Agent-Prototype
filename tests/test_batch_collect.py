"""이슈 #28: 평가 표본 일괄 수집·추출 (가짜 EDGAR 전송 + 합성 fixture, 실제 SEC 접속 없음)."""

import json
from pathlib import Path

import pytest

from kic_proxy_agent.engine import quality_gate
from kic_proxy_agent.ingest.__main__ import main
from kic_proxy_agent.ingest.batch import (
    SampleEntry,
    StageSkipped,
    default_stages,
    load_sample_list,
    run_batch,
)
from kic_proxy_agent.ingest.edgar_client import HttpResponse
from kic_proxy_agent.ingest.edgar_filings import SUBMISSIONS_BASE, archive_url
from kic_proxy_agent.ingest.security_map import COMPANY_TICKERS_URL
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider
from tests.edgar_fakes import FakeTransport, fake_submissions, make_client

FIXTURE = (Path(__file__).parent / "fixtures" / "def14a_tables.htm").read_bytes()


def _routes(*ciks: str) -> dict[str, list[HttpResponse]]:
    """가짜 회사들: submissions + DEF 14A 원문(올해·작년 모두 합성 fixture)."""
    routes: dict[str, list[HttpResponse]] = {}
    for cik in ciks:
        sub = fake_submissions(cik, f"CORP {cik}")
        recent = sub["filings"]["recent"]
        routes[f"{SUBMISSIONS_BASE}CIK{int(cik):010d}.json"] = [
            HttpResponse(200, json.dumps(sub).encode())
        ]
        for acc, doc in zip(recent["accessionNumber"], recent["primaryDocument"], strict=True):
            routes[archive_url(cik, acc, doc)] = [HttpResponse(200, FIXTURE)]
    return routes


def _ok_stage(parsed, bundle) -> dict:
    return {"tables": len(parsed.tables), "meeting_id": bundle.meeting_id}


def _boom_stage(parsed, bundle) -> dict:
    raise RuntimeError("추출기 버그")


def _skip_stage(parsed, bundle) -> dict:
    raise StageSkipped("선행 모듈 없음")


# --- 표본 목록 읽기 -------------------------------------------------------------


def test_load_sample_list_csv_and_json(tmp_path: Path) -> None:
    csv = tmp_path / "s.csv"
    csv.write_text("cik,ticker,year\n320193,,2025\n,msft,2024\n320193,,2025\n", encoding="utf-8")
    assert load_sample_list(csv) == [SampleEntry("320193", 2025), SampleEntry("MSFT", 2024)]

    js = tmp_path / "s.json"
    js.write_text(json.dumps({"companies": [{"ticker": "AAPL"}, {"cik": 1, "year": "2025"}]}))
    assert load_sample_list(js) == [SampleEntry("AAPL", None), SampleEntry("1", 2025)]


def test_load_sample_list_rejects_bad_rows(tmp_path: Path) -> None:
    bad = tmp_path / "s.csv"
    bad.write_text("cik,year\n,2025\n", encoding="utf-8")
    with pytest.raises(ValueError, match="2행"):
        load_sample_list(bad)
    bad.write_text("cik,year\n123,25년\n", encoding="utf-8")
    with pytest.raises(ValueError, match="연도"):
        load_sample_list(bad)


def test_entry_key_is_file_safe() -> None:
    assert SampleEntry("BRK-B", 2025).key == "BRK-B_2025"
    assert SampleEntry("320193").key == "320193_latest"
    assert SampleEntry("../x").key == "x_latest"


# --- 연도별 DEF 14A 선택 ---------------------------------------------------------


def test_provider_picks_def14a_of_year(tmp_path: Path) -> None:
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    assert provider.fetch_meeting("111", year=2025).filing_url.endswith("def14a_25.htm")
    assert provider.fetch_meeting("111").filing_url.endswith("/def14a.htm")
    with pytest.raises(LookupError, match="2019"):
        provider.fetch_meeting("111", year=2019)


def test_provider_picks_def14a_before_meeting_date(tmp_path: Path) -> None:
    """N-PX 연도(7월~6월) ≠ 접수 연도: 주총일 이전 1년 안의 가장 최근 DEF 14A를 고른다."""
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    # 2025-11 주총 → 2025-04-01 접수분 (2026-04-01 접수분은 주총 뒤라 제외)
    b = provider.fetch_meeting("111", year=2026, meeting_date="2025-11-06")
    assert b.filing_url.endswith("def14a_25.htm")
    assert provider.fetch_meeting("111", meeting_date="2026-05-20").filing_url.endswith(
        "/def14a.htm"
    )
    with pytest.raises(LookupError, match="2024-03-01"):
        provider.fetch_meeting("111", meeting_date="2024-03-01")


@pytest.mark.parametrize(
    ("meeting_date", "doc"),
    [
        ("2026-04-01", "/def14a.htm"),  # 주총일 당일 접수 포함
        ("2026-03-31", "def14a_25.htm"),  # 하루 전이면 작년 접수분
        ("2025-04-01", "def14a_25.htm"),  # 작년 접수분도 당일 포함
    ],
)
def test_meeting_date_window_upper_bound(tmp_path: Path, meeting_date: str, doc: str) -> None:
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    assert provider.fetch_meeting("111", meeting_date=meeting_date).filing_url.endswith(doc)


def test_meeting_date_window_lower_bound(tmp_path: Path) -> None:
    """2025-04-01 접수분: 주총일 365일 전이면 포함, 366일 전이면 제외."""
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    # 2026-04-01 접수분이 창에 들어오지 않게 그 전날까지로 본다
    assert provider.fetch_meeting("111", meeting_date="2026-03-31").filing_url.endswith(
        "def14a_25.htm"
    )
    with pytest.raises(LookupError):
        provider.fetch_meeting("111", meeting_date="2024-03-31")


def test_mismatched_source_meeting_date_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """원문 주총일이 표본 주총일과 45일 넘게 다르면 다른 주총으로 보고 고르지 않는다."""
    import kic_proxy_agent.tools.sec_ingest as si

    real = si.parse_def14a
    monkeypatch.setattr(
        si,
        "parse_def14a",
        lambda body: real(body).model_copy(update={"meeting_date_candidates": ["2026-05-14"]}),
    )
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    assert provider.fetch_meeting("111", meeting_date="2026-05-20").meeting_date == "2026-05-14"
    with pytest.raises(LookupError, match="다른 주총"):
        provider.fetch_meeting("111", meeting_date="2026-08-01")


def test_missing_source_meeting_date_warns_and_is_not_filled(tmp_path: Path) -> None:
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    b = provider.fetch_meeting("111", meeting_date="2026-05-20")
    assert b.meeting_date == ""
    assert any("2026-05-20" in w for w in provider.agenda_warnings[b.meeting_id])


def test_sample_csv_meeting_date_reaches_fetch(tmp_path: Path) -> None:
    """표본 CSV → run_batch → fetch_meeting까지 meeting_date가 전달된다 (year=2026이어도 작년 위임장)."""
    f = tmp_path / "s.csv"
    f.write_text("cik,ticker,year,meeting_date\n111,,2026,2025-11-06\n", encoding="utf-8")
    provider = EdgarSecProvider(make_client(tmp_path / "e", FakeTransport(_routes("111"))))
    run_batch(load_sample_list(f), provider, tmp_path / "o", stages={})
    assert next(iter(provider.bundles.values())).filing_url.endswith("def14a_25.htm")


def test_sample_list_reads_meeting_date(tmp_path: Path) -> None:
    f = tmp_path / "s.csv"
    f.write_text("cik,ticker,year,meeting_date\n111,,2026,2025-11-06\n", encoding="utf-8")
    assert load_sample_list(f) == [SampleEntry("111", 2026, "2025-11-06")]
    for bad in ("11/06/2025", "2025-13-45", "2025-02-30"):
        f.write_text(f"cik,year,meeting_date\n111,2026,{bad}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="meeting_date"):
            load_sample_list(f)


# --- 일괄 실행 -----------------------------------------------------------------


def test_one_failure_does_not_stop_batch(tmp_path: Path) -> None:
    provider = EdgarSecProvider(make_client(tmp_path / "edgar", FakeTransport(_routes("111"))))
    entries = [SampleEntry("999", 2026), SampleEntry("111", 2026)]
    stages = {"ok": _ok_stage, "boom": _boom_stage, "skip": _skip_stage}
    summary = run_batch(entries, provider, tmp_path / "out", stages=stages)

    assert (summary["total"], summary["ok"], summary["partial"], summary["failed"]) == (2, 0, 1, 1)
    assert [f["key"] for f in summary["failures"]] == ["999_2026", "111_2026"]
    res = json.loads((tmp_path / "out" / "111_2026.json").read_text(encoding="utf-8"))
    assert res["status"] == "partial"
    assert res["stages"]["fetch"]["status"] == "ok"
    assert res["stages"]["parse"]["tables"] >= 1
    assert res["stages"]["ok"] == {
        "status": "ok",
        "data": {"tables": res["stages"]["parse"]["tables"], "meeting_id": res["meeting_id"]},
    }
    assert res["stages"]["boom"]["error"] == "RuntimeError: 추출기 버그"
    assert res["stages"]["skip"] == {"status": "skipped", "reason": "선행 모듈 없음"}
    assert (tmp_path / "out" / "111_2026.meeting.json").exists()
    failed = json.loads((tmp_path / "out" / "999_2026.json").read_text(encoding="utf-8"))
    assert failed["status"] == "failed" and "HTTP 404" in failed["error"]
    assert json.loads((tmp_path / "out" / "summary.json").read_text(encoding="utf-8")) == summary


def test_rerun_reuses_ok_results_without_network(tmp_path: Path) -> None:
    entries = [SampleEntry("111", 2026), SampleEntry("999", 2026)]
    t1 = FakeTransport(_routes("111"))
    run_batch(
        entries,
        EdgarSecProvider(make_client(tmp_path / "e", t1)),
        tmp_path / "o",
        stages={"ok": _ok_stage},
    )
    t2 = FakeTransport(_routes("111"))
    summary = run_batch(
        entries,
        EdgarSecProvider(make_client(tmp_path / "e", t2)),
        tmp_path / "o",
        stages={"ok": _ok_stage},
    )
    assert summary["from_cache"] == 1 and summary["ok"] == 1 and summary["failed"] == 1
    assert all("CIK0000000111" not in url for url, _ in t2.calls)  # 성공분은 재요청 없음
    assert any("CIK0000000999" in url for url, _ in t2.calls)  # 실패분만 다시 시도

    t3 = FakeTransport(_routes("111"))
    forced = run_batch(
        entries[:1],
        EdgarSecProvider(make_client(tmp_path / "e", t3)),
        tmp_path / "o",
        stages={"ok": _ok_stage},
        force=True,
    )
    assert forced["from_cache"] == 0 and t3.calls


def test_ticker_is_resolved_via_company_tickers(tmp_path: Path) -> None:
    routes = _routes("111")
    tickers = {"0": {"cik_str": 111, "ticker": "TST", "title": "CORP 111"}}
    routes[COMPANY_TICKERS_URL] = [HttpResponse(200, json.dumps(tickers).encode())]
    provider = EdgarSecProvider(make_client(tmp_path / "e", FakeTransport(routes)))
    summary = run_batch(
        [SampleEntry("TST", 2026), SampleEntry("NOPE", 2026)], provider, tmp_path / "o", stages={}
    )
    assert summary["ok"] == 1 and summary["failed"] == 1
    assert summary["companies"][0]["cik"] == "0000000111"
    assert "NOPE" in summary["failures"][0]["error"]


def test_default_stages_never_crash_on_fixture(tmp_path: Path) -> None:
    """#13·#14 미머지면 skipped, 머지되면 ok — 예외로 죽지 않는다. 게이트 불통과는 정상 결과."""
    provider = EdgarSecProvider(make_client(tmp_path / "e", FakeTransport(_routes("111"))))
    run_batch([SampleEntry("111", 2026)], provider, tmp_path / "o", stages=default_stages())
    res = json.loads((tmp_path / "o" / "111_2026.json").read_text(encoding="utf-8"))
    assert set(res["stages"]) == {"fetch", "parse", "comp", "directors", "gate"}
    stages = res["stages"]
    assert all(
        stages[k]["status"] in ("ok", "skipped") for k in ("fetch", "parse", "comp", "directors")
    )
    # fixture에는 XBRL이 없으므로 게이트는 Tier 1 사유로 불통과할 수 있다 (예외로 죽는 것과 구분)
    gate = stages["gate"]
    assert gate["status"] in ("ok", "skipped") or gate["error"].startswith("품질 게이트 불통과")


def test_gate_not_passed_is_listed_as_failure_and_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """게이트 불통과(XBRL mismatch)는 ok가 아니라 실패 목록에 오르고, 재실행 때 다시 돈다."""
    monkeypatch.setattr(quality_gate, "reconcile_xbrl", lambda *a, **k: None, raising=False)

    def mismatch_gate(parsed, bundle):
        bundle.xbrl_reconciliation.status = "mismatch"
        return default_stages()["gate"](parsed, bundle)

    entries = [SampleEntry("111", 2026)]
    for _ in range(2):
        provider = EdgarSecProvider(make_client(tmp_path / "e", FakeTransport(_routes("111"))))
        summary = run_batch(entries, provider, tmp_path / "o", stages={"gate": mismatch_gate})
        assert (summary["ok"], summary["partial"]) == (0, 1)
        assert summary["companies"][0]["from_cache"] is False
        assert [f["key"] for f in summary["failures"]] == ["111_2026"]
        assert "품질 게이트 불통과" in summary["failures"][0]["error"]
    res = json.loads((tmp_path / "o" / "111_2026.json").read_text(encoding="utf-8"))
    gate = res["stages"]["gate"]
    assert gate["status"] == "failed" and gate["data"]["passed"] is False


def test_cli_batch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    samples = tmp_path / "s.csv"
    samples.write_text("cik,year\n111,2026\n999,2026\n", encoding="utf-8")
    client = make_client(tmp_path / "e", FakeTransport(_routes("111")))
    code = main(["batch", str(samples), "--out", str(tmp_path / "o")], client=client)
    out = capsys.readouterr()
    assert code == 1  # 실패 1건이 있으면 1
    assert "[실패] 999_2026" in out.err
    assert "합계 2곳" in out.out
    assert (tmp_path / "o" / "summary.json").exists()


def test_cli_batch_offline_replays_recorded_submissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """온라인 batch가 submissions까지 남기면 --offline --force로 SEC_USER_AGENT 없이 재추출된다."""
    from kic_proxy_agent.ingest.edgar_client import recording_transport

    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.chdir(tmp_path)  # .env를 읽지 않게
    cache, samples = tmp_path / "e", tmp_path / "s.csv"
    samples.write_text("cik,year\n111,2026\n", encoding="utf-8")
    args = ["batch", str(samples), "--out", str(tmp_path / "o"), "--cache-dir", str(cache)]

    assert main([*args, "--offline"]) == 1  # 기록 전: 캐시에 submissions 없음 → 실패
    assert "오프라인 모드" in capsys.readouterr().err

    recorded = recording_transport(cache, FakeTransport(_routes("111")))
    online = make_client(cache, FakeTransport({}))
    online.transport = recorded
    run_batch([SampleEntry("111", 2026)], EdgarSecProvider(online), tmp_path / "first")

    assert main([*args, "--offline", "--force"]) == 0
    summary = json.loads((tmp_path / "o" / "summary.json").read_text(encoding="utf-8"))
    assert summary["failed"] == 0 and summary["companies"][0]["from_cache"] is False


def test_meeting_date_long_after_filing_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """원문에서 다음 해 주총 날짜만 잡히면(접수 후 270일 초과) 주총일을 모름으로 두고 경고."""
    import kic_proxy_agent.tools.sec_ingest as si

    real = si.parse_def14a
    monkeypatch.setattr(
        si,
        "parse_def14a",
        lambda body: real(body).model_copy(update={"meeting_date_candidates": ["2027-05-19"]}),
    )
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    b = provider.fetch_meeting("111", meeting_date="2026-05-20")  # 2026-04-01 접수분
    assert b.meeting_date == ""
    assert any("이번 주총일로 쓰지 않음" in w for w in provider.agenda_warnings[b.meeting_id])


def test_meeting_date_before_filing_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """접수일(2026-04-01) 이전 날짜는 주총일이 될 수 없다 — 범위 안 후보만 쓴다."""
    import kic_proxy_agent.tools.sec_ingest as si

    real = si.parse_def14a
    monkeypatch.setattr(
        si,
        "parse_def14a",
        lambda body: real(body).model_copy(
            update={"meeting_date_candidates": ["2026-01-05", "2026-05-14", "2027-05-13"]}
        ),
    )
    provider = EdgarSecProvider(make_client(tmp_path, FakeTransport(_routes("111"))))
    b = provider.fetch_meeting("111", meeting_date="2026-05-20")
    assert b.meeting_date == "2026-05-14"
    assert any(
        "2026-01-05" in w and "2027-05-13" in w for w in provider.agenda_warnings[b.meeting_id]
    )
