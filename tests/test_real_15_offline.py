"""#30·#34: submissions 없는 오프라인 원문 경로, 주총일 안내 칸 형식, 15곳 일괄 완주·Tier 1 대체."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from kic_proxy_agent.ingest.def14a_parser import parse_def14a
from kic_proxy_agent.ingest.edgar_client import cache_path_for
from kic_proxy_agent.tools.sec_ingest import EdgarSecProvider, _pick_near
from tests.test_agenda_builder import DEF14A_URL, HTML
from tests.test_edgar_filings import CIK

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "app"))
import demo_cache
import run_real_15 as r15
import run_real_meeting as rrm


def _p(text: str) -> bytes:
    return f"<html><body><p>{text}</p></body></html>".encode()


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 주소 속 점을 문장 끝으로 보지 않는다 (MSFT·TMO 실원문)
        ("Annual Meeting will be conducted at vsm.com/MSFT25 on December 5, 2025", ["2025-12-05"]),
        ("Meeting to be held at www.vsm.com/TMO2026, on Wednesday, May 20, 2026", ["2026-05-20"]),
        ("When: Monday, May 4, 2026, starting at 9:30 a.m. EDT", ["2026-05-04"]),  # LLY
        ("Date: December 5, 2025", ["2025-12-05"]),
        # 기준일·보상 부여일은 주총일 후보가 아니다 (TSLA 2018 CEO 보상)
        ("Record Date: February 25, 2026", []),
        ("Grant Date: January 21, 2018", []),
    ],
)
def test_meeting_date_label_formats(text: str, expected: list[str]) -> None:
    assert parse_def14a(_p(text)).meeting_date_candidates == expected


def test_pick_near_uses_sample_date_window() -> None:
    cands = ["2025-05-01", "2026-05-04", "2027-05-03"]
    assert _pick_near(cands, "2026-05-10") == ("2026-05-04", ["2025-05-01", "2027-05-03"])
    assert _pick_near(cands, None) == (None, cands)
    assert _pick_near(["2026-01-01"], "2026-05-10") == (None, ["2026-01-01"])


def _offline_cache(tmp_path: Path) -> Path:
    cache = tmp_path / "edgar"
    path = cache_path_for(cache, DEF14A_URL)
    path.parent.mkdir(parents=True)
    path.write_bytes(HTML.encode())
    return cache


def test_fetch_cached_def14a_without_submissions(tmp_path: Path) -> None:
    client = rrm.make_client(_offline_cache(tmp_path), offline=True)
    provider = EdgarSecProvider(client)
    bundle = provider.fetch_cached_def14a(
        CIK,
        source_url=DEF14A_URL,
        company_name="TEST CORP",
        ticker="TES",
        meeting_date="2026-05-20",
    )
    assert client.network_calls == 0
    assert bundle.meeting_id == "MTG-0001234567-0000000003-26-000003"
    assert bundle.meeting_date == "2026-05-14"  # 원문 값 (표본 날짜로 채우지 않음)
    assert bundle.agendas and bundle.filing_url == DEF14A_URL and bundle.filing_hash
    assert any("submissions" in w for w in provider.agenda_warnings[bundle.meeting_id])
    assert provider.check_additional_filings(bundle.meeting_id, bundle) == []
    with pytest.raises(LookupError, match="accession"):
        provider.fetch_cached_def14a(CIK, source_url="https://www.sec.gov/x.htm", company_name="")


def _row(**kw) -> dict:
    return {"cik": CIK, "ticker": "TES", "year": "2026", "meeting_date": "2026-05-20", **kw}


def test_run_company_finishes_and_saves_demo_cache(tmp_path: Path) -> None:
    batch = tmp_path / "batch"
    batch.mkdir()
    meta = {"filing_url": DEF14A_URL, "company_name": "TEST CORP", "ticker": "TES"}
    (batch / f"{CIK}_2026.json").write_text(json.dumps(meta), encoding="utf-8")

    run = r15.run_company(
        _row(),
        cache_dir=_offline_cache(tmp_path),
        batch_dir=batch,
        out_dir=tmp_path / "out",
        demo_dir=tmp_path / "demo",
    )
    assert run.finished and not run.tier1_fallback and sum(run.tiers.values()) > 0
    assert len(list((tmp_path / "out").glob("*_voting_instructions.csv"))) == 1
    assert run.diagnostics_path is not None and run.diagnostics_path.exists()
    diag = json.loads(run.diagnostics_path.read_text(encoding="utf-8"))
    assert diag["ticker"] == "TES" and diag["llm_mode"] == "mock" and diag["cost"] is None
    assert len(diag["agendas"]) == sum(run.tiers.values())
    # 데모 캐시는 승인 대기 상태(사람 결정·산출물 없음)이고 승인 화면이 그대로 읽는다
    state, m = demo_cache.load_cache(run.demo_cache)
    assert m["source"] == "real-offline-mock-llm" and "deliverable" not in state
    assert set(state["agenda_results"]) == {a.agenda_id for a in state["meeting"].agendas}
    assert "| TES | Y |" in r15.markdown_table([run])


def test_run_company_failure_becomes_tier1_not_crash(tmp_path: Path) -> None:
    """submissions도 일괄 수집 메타도 없으면 회사 전체를 Tier 1로 남기고 끝난다."""
    run = r15.run_company(
        _row(),
        cache_dir=tmp_path / "empty",
        batch_dir=tmp_path / "nobatch",
        out_dir=tmp_path / "out",
        demo_dir=tmp_path / "demo",
    )
    assert run.tier1_fallback and run.demo_cache is None
    body = json.loads((tmp_path / "out" / "TES_tier1.json").read_text(encoding="utf-8"))
    assert body["final_tier"] == 1 and "오프라인" in body["notes"][0]
    assert r15.tier_text(run) == "전체 Tier 1"


def test_run_real_15_aborts_immediately_on_quota_error_and_filters_tickers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """ClaudeCLIQuotaError는 Tier 1로 삼키지 않고 즉시 중단(exit 2)하며 --tickers/--limit이 동작한다."""
    from kic_proxy_agent.llm.claude_cli import ClaudeCLIQuotaError

    batch = tmp_path / "batch"
    batch.mkdir()
    meta = {"filing_url": DEF14A_URL, "company_name": "TEST CORP", "ticker": "TES"}
    (batch / f"{CIK}_2026.json").write_text(json.dumps(meta), encoding="utf-8")

    class _QuotaLLM:
        def plan_investigation(self, *args, **kwargs):
            raise ClaudeCLIQuotaError("You've hit your 5-hour limit")

    with pytest.raises(ClaudeCLIQuotaError):
        r15.run_company(
            _row(),
            cache_dir=_offline_cache(tmp_path),
            batch_dir=batch,
            out_dir=tmp_path / "out_q",
            demo_dir=tmp_path / "demo_q",
            llm=_QuotaLLM(),
        )
    assert not (tmp_path / "out_q" / "TES_tier1.json").exists()

    targets = tmp_path / "targets.csv"
    targets.write_text(
        f"cik,ticker,year,meeting_date\n{CIK},TMO,2026,2026-05-20\n{CIK},AMD,2026,2026-05-20\n{CIK},AAPL,2026,2026-05-20\n",
        encoding="utf-8",
    )
    seen: list[str] = []

    def _fake_run_company(row: dict, **kwargs) -> r15.CompanyRun:
        seen.append(row["ticker"])
        if row["ticker"] == "AMD":
            raise ClaudeCLIQuotaError("5-hour limit reached")
        return r15.CompanyRun(ticker=row["ticker"], cik=row["cik"], finished=True)

    monkeypatch.setattr(r15, "run_company", _fake_run_company)
    rc = r15.main(
        [
            "--targets",
            str(targets),
            "--tickers",
            "TMO,AMD,AAPL",
            "--limit",
            "2",
            "--out-dir",
            str(tmp_path / "out_main"),
        ]
    )
    assert rc == 2
    assert seen == ["TMO", "AMD"]
    assert "한도 중단" in capsys.readouterr().err


def test_run_company_sets_real_llm_demo_cache_source(tmp_path: Path) -> None:
    """llm 인스턴스가 주입되면 데모 캐시 출처가 real-offline-real-llm으로 기록된다."""
    from kic_proxy_agent.llm.client import MockAgentLLMClient

    batch = tmp_path / "batch"
    batch.mkdir()
    meta = {"filing_url": DEF14A_URL, "company_name": "TEST CORP", "ticker": "TES"}
    (batch / f"{CIK}_2026.json").write_text(json.dumps(meta), encoding="utf-8")

    run = r15.run_company(
        _row(),
        cache_dir=_offline_cache(tmp_path),
        batch_dir=batch,
        out_dir=tmp_path / "out_real",
        demo_dir=tmp_path / "demo_real",
        llm=MockAgentLLMClient(),
    )
    assert run.finished and run.demo_cache is not None
    _, meta_saved = demo_cache.load_cache(run.demo_cache)
    assert meta_saved["source"] == "real-offline-real-llm"


def test_parse_live_agenda_types_valid_and_invalid() -> None:
    from kic_proxy_agent.schemas import AgendaType

    assert r15.parse_live_agenda_types(None) is None
    assert r15.parse_live_agenda_types("say_on_pay, SHAREHOLDER_PROPOSAL") == frozenset(
        {AgendaType.SAY_ON_PAY, AgendaType.SHAREHOLDER_PROPOSAL}
    )
    with pytest.raises(ValueError, match="지원하지 않는 안건 유형"):
        r15.parse_live_agenda_types("say_on_pay,not_a_type")
    with pytest.raises(ValueError, match="1개 이상"):
        r15.parse_live_agenda_types(" , ")


def test_selective_agenda_llm_routes_and_writes_diagnostics(tmp_path: Path) -> None:
    """_SelectiveAgendaLLM은 지정 유형만 실 LLM으로 라우팅하고 부분 실LLM 출처·진단 JSON을 남긴다."""
    from kic_proxy_agent.llm.client import MockAgentLLMClient
    from kic_proxy_agent.llm.runtime import CostTracker
    from kic_proxy_agent.schemas import AgendaType

    class _SpyLiveLLM:
        def __init__(self) -> None:
            self._delegate = MockAgentLLMClient()
            self.cost_tracker = CostTracker()
            self.calls: list[tuple[str, str]] = []

        def _call(self, op: str, role: str, cost: float, *args, **kwargs):
            ag = args[0] if args else kwargs["agenda"]
            self.calls.append((op, ag.agenda_type.value))
            self.cost_tracker.record(role, "claude_cli", role, op, 600, 150, cost_usd=cost)
            return getattr(self._delegate, op)(*args, **kwargs)

        def plan_investigation(self, *args, **kwargs):
            return self._call("plan_investigation", "claude", 0.01, *args, **kwargs)

        def draft_votes(self, *args, **kwargs):
            return self._call("draft_votes", "claude", 0.02, *args, **kwargs)

        def audit_draft(self, *args, **kwargs):
            return self._call("audit_draft", "gpt", 0.03, *args, **kwargs)

        def check_meeting_synthesis(self, meeting, agenda_results):
            self.calls.append(("check_meeting_synthesis", "meeting"))
            self.cost_tracker.record(
                "claude",
                "claude_cli",
                "claude",
                "check_meeting_synthesis",
                600,
                150,
                cost_usd=0.015,
            )
            return self._delegate.check_meeting_synthesis(meeting, agenda_results)

    batch = tmp_path / "batch"
    batch.mkdir()
    meta = {"filing_url": DEF14A_URL, "company_name": "TEST CORP", "ticker": "TES"}
    (batch / f"{CIK}_2026.json").write_text(json.dumps(meta), encoding="utf-8")
    cache = _offline_cache(tmp_path)

    # 1. say_on_pay만 실 LLM으로 라우팅 (Synthesis는 say_on_pay가 포함되어 실호출)
    spy = _SpyLiveLLM()
    run = r15.run_company(
        _row(),
        cache_dir=cache,
        batch_dir=batch,
        out_dir=tmp_path / "out_partial",
        demo_dir=tmp_path / "demo_partial",
        llm=r15._SelectiveAgendaLLM(spy, frozenset({AgendaType.SAY_ON_PAY})),
    )
    assert run.finished and run.demo_cache is not None and run.diagnostics_path is not None
    agenda_calls = [(op, kind) for op, kind in spy.calls if op != "check_meeting_synthesis"]
    assert agenda_calls and all(kind == "say_on_pay" for _, kind in agenda_calls)
    assert any(op == "check_meeting_synthesis" for op, _ in spy.calls)
    _, meta_saved = demo_cache.load_cache(run.demo_cache)
    assert meta_saved["source"] == "real-offline-partial-real-llm"

    diag = json.loads(run.diagnostics_path.read_text(encoding="utf-8"))
    assert diag["llm_mode"] == "partial_real" and diag["live_agenda_types"] == ["say_on_pay"]
    assert diag["cost"]["total_calls"] == len(spy.calls) and diag["synthesis"] is not None
    assert {"plan_investigation", "draft_votes", "audit_draft", "check_meeting_synthesis"} <= set(
        diag["cost"]["by_operation"]
    )
    required = {
        "pre_tier",
        "final_tier",
        "recommended_vote",
        "confidence",
        "replan_count",
        "sample_agreement",
        "claims_count",
        "evidence_id_count",
        "rule_id_count",
        "judgment_deferred",
        "tier_escalation_reasons",
    }
    for ag in diag["agendas"]:
        assert ag["llm_mode"] == ("live" if ag["agenda_type"] == "say_on_pay" else "mock")
        assert required <= set(ag)

    # 2. 주총에 없는 안건 유형만 지정하면 실 LLM은 Synthesis 포함 0회 호출
    spy_zero = _SpyLiveLLM()
    run_zero = r15.run_company(
        _row(),
        cache_dir=cache,
        batch_dir=batch,
        out_dir=tmp_path / "out_zero",
        demo_dir=None,
        llm=r15._SelectiveAgendaLLM(spy_zero, frozenset({AgendaType.CHARTER_AMENDMENT})),
    )
    assert run_zero.finished and spy_zero.calls == []


def test_run_real_15_cli_live_agenda_types_validation_and_wrapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--live-agenda-types CLI 검증(mock 거부·오타 거부)과 _SelectiveAgendaLLM 래핑을 검증한다."""
    from kic_proxy_agent.llm import RealAgentLLMClient
    from kic_proxy_agent.schemas import AgendaType

    targets = tmp_path / "targets.csv"
    targets.write_text(
        f"cik,ticker,year,meeting_date\n{CIK},TES,2026,2026-05-20\n", encoding="utf-8"
    )
    for bad_argv in (
        ["--targets", str(targets), "--live-agenda-types", "say_on_pay"],
        ["--targets", str(targets), "--llm", "real", "--live-agenda-types", "bad_type"],
    ):
        with pytest.raises(SystemExit) as exc:
            r15.main(bad_argv)
        assert exc.value.code == 2

    captured: list[object] = []

    def _fake_run_company(row: dict, **kwargs) -> r15.CompanyRun:
        captured.append(kwargs.get("llm"))
        return r15.CompanyRun(ticker=row["ticker"], cik=row["cik"], finished=True)

    monkeypatch.setattr(r15, "run_company", _fake_run_company)
    base = ["--targets", str(targets), "--llm", "real", "--no-kic"]

    # 일부 유형 지정 -> _SelectiveAgendaLLM으로 래핑
    assert r15.main([*base, "--live-agenda-types", "say_on_pay"]) == 0
    assert isinstance(captured[-1], r15._SelectiveAgendaLLM)
    assert captured[-1].live_types == frozenset({AgendaType.SAY_ON_PAY})
    assert "LLM=Real(say_on_pay)" in capsys.readouterr().out

    # 전체 6종 모두 지정 -> 래핑 없이 RealAgentLLMClient 그대로 전달
    all_types = ",".join(t.value for t in AgendaType)
    assert r15.main([*base, "--live-agenda-types", all_types]) == 0
    assert isinstance(captured[-1], RealAgentLLMClient)
    assert "LLM=Real\n" in capsys.readouterr().out


def test_selective_llm_delegates_max_retries() -> None:
    """래퍼가 실 클라이언트의 max_retries를 노출해 그래프 바깥 재시도(3x3=9회)를 막는다 (#150)."""
    from kic_proxy_agent.schemas import AgendaType

    class _Live:
        max_retries = 3

    wrapped = r15._SelectiveAgendaLLM(_Live(), frozenset({AgendaType.SAY_ON_PAY}))
    assert wrapped.max_retries == 3
    assert r15._SelectiveAgendaLLM(object(), frozenset({AgendaType.SAY_ON_PAY})).max_retries == 0
