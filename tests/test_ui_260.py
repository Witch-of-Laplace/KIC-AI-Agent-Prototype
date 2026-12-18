"""배포 화면 (#260): 실제 LLM 결과만 목록에 → 열어서 승인 → 결정 이력에서 수정. LLM은 부르지 않는다."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest
from langgraph.types import Command

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
MOCK_BUNDLES = ROOT / "tests" / "fixtures" / "demo_cache"

import llm_mode
import saved_results
from ui_text import display_title

from kic_proxy_agent.db import make_vote_record_store
from kic_proxy_agent.db.vote_records import latest_records
from kic_proxy_agent.schemas import HumanAction, HumanDecision


@pytest.fixture
def app(monkeypatch, tmp_path):
    testing = pytest.importorskip("streamlit.testing.v1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("KIC_APP_LLM")  # 배포 기본값: 새 분석 없음
    monkeypatch.setenv("KIC_DEMO_CACHE_DIR", str(tmp_path / "none"))
    at = testing.AppTest.from_file(str(ROOT / "app" / "streamlit_app.py"), default_timeout=120)
    at.run()
    assert not at.exception
    return at


def _keys(at, prefix: str) -> list[str]:
    return [b.key for b in at.button if (b.key or "").startswith(prefix)]


def _type_reason(at, text: str) -> str:
    box = next(t for t in at.text_area if t.key.startswith("rat_"))
    box.input(text).run()
    return "approve_" + box.key[4:]


def test_list_shows_only_real_results_and_no_mock(app) -> None:
    assert set(_keys(app, "open_")) >= {
        "open_saved:real_AMZN.json.gz",
        "open_saved:real_MRVL.json.gz",
        "open_saved:real_MU.json.gz",
    }
    assert app.session_state["can_analyze"] is False
    assert not [b for b in app.button if b.label == "주총 분석 시작"]
    assert all(b.disabled for b in app.button if b.label in ("분석 시작", "새 공시 가져오기"))
    shown = " ".join(e.value for kind in (app.caption, app.markdown, app.title) for e in kind)
    assert "Mock" not in shown and "샘플" not in shown


def test_mock_bundles_are_filtered_even_if_placed_in_cache_dir(monkeypatch, tmp_path) -> None:
    shutil.copy(MOCK_BUNDLES / "acorp.json.gz", tmp_path)
    shutil.copy(MOCK_BUNDLES / "real_TSLA.json.gz", tmp_path)
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    monkeypatch.setenv("KIC_DEMO_CACHE_DIR", str(tmp_path))
    found = saved_results.saved_meetings()
    tickers = {s.record.ticker for s in found}
    assert all(s.path.parent != tmp_path for s in found)
    assert "ACRP" not in tickers
    assert {"AMZN", "LLY", "MRVL", "MU", "NVDA", "ORCL", "PANW", "TSLA", "WFC"} <= tickers


@pytest.mark.parametrize("ticker", ["AMZN", "MRVL", "MU"])
def test_open_approve_then_edit_from_history(app, ticker) -> None:
    at = app
    at.button(key=f"open_saved:real_{ticker}.json.gz").click().run()
    assert not at.exception
    total = len(at.session_state["state"]["agenda_results"])
    assert len([m for m in at.markdown if m.value == "**요약**"]) == total
    assert all(b.disabled for b in at.button if (b.key or "").startswith("reinv_"))

    approve = _type_reason(at, "원문 확인 후 동의")
    at.button(key=approve).click().run()
    assert not at.exception
    run = at.session_state["run"]
    # 나머지는 그래프로 한 번에 승인한다 (화면 저장과 같은 명령)
    state = at.session_state["state"]
    rest = [
        HumanDecision(
            agenda_id=a, reviewer="김영건", action=HumanAction.APPROVE, rationale="원문 확인"
        ).model_dump()
        for a in state["agenda_results"]
        if a not in state["human_decisions"]
    ]
    at.session_state["state"] = at.session_state["graph"].invoke(
        Command(resume=rest), config={"configurable": {"thread_id": run.thread_id}}
    )
    at.run()
    assert at.session_state["run"].finished

    # 처리한 주총은 목록에서 빠지고 결정 이력에 안건마다 한 줄
    at.button(key="back_to_inbox").click().run()
    assert not [k for k in _keys(at, "open_") if ticker in k]
    at.sidebar.radio[0].set_value("history").run()
    edits = _keys(at, "edit_")
    assert len(edits) == total

    # 안건을 누르면 그 안건만 열리고, 고치면 끝난 상태를 유지한 채 이력이 남는다
    at.button(key=edits[0]).click().run()
    aid = at.session_state["focus_agenda"]
    assert len([e for e in at.expander if "Tier " in e.label]) == 1
    approve = _type_reason(at, "추가 확인 뒤 사유를 고침")
    assert at.button(key=approve).label == "결정 수정 저장"
    at.button(key=approve).click().run()
    assert not at.exception
    state = at.session_state["state"]
    assert state["human_decisions"][aid].rationale == "추가 확인 뒤 사유를 고침"
    assert state["deliverable"] and at.session_state["run"].finished
    records = make_vote_record_store(base_dir=llm_mode.runtime_dir()).list_records(
        state["meeting"].meeting_id
    )
    last = next(r for r in latest_records(records) if r.agenda_id == aid)
    assert last.rationale == "추가 확인 뒤 사유를 고침"  # 안건 하나만 열어 고쳐도 남는다
    logs = at.session_state["memory"].list_audit_logs()
    assert len([e for e in logs if e.agenda_id == aid and e.event == "approve"]) == 2


def test_stale_window_does_not_overwrite_or_claim_success(app) -> None:
    """다른 창에서 먼저 결정한 안건은 덮어쓰지 않고, 저장했다고 말하지 않는다."""
    at = app
    at.button(key="open_saved:real_MRVL.json.gz").click().run()
    approve = _type_reason(at, "늦게 저장하는 창의 사유")
    aid = approve[len("approve_") :].split("@")[0]
    other = HumanDecision(
        agenda_id=aid, reviewer="박승호", action=HumanAction.APPROVE, rationale="먼저 저장한 사유"
    )
    at.session_state["graph"].invoke(
        Command(resume=[other.model_dump()]), config=at.session_state["thread_cfg"]
    )
    at.button(key=approve).click().run()
    assert not at.exception
    assert any("다른 창에서" in e.value for e in at.error)
    assert at.session_state["state"]["human_decisions"][aid].rationale == "먼저 저장한 사유"


def test_second_approver_is_asked_again_when_editing(monkeypatch, app) -> None:
    monkeypatch.setenv("KIC_DUAL_APPROVAL", "1")
    monkeypatch.setenv("KIC_REVIEWERS", "김영건,박승호")
    at = app
    at.run()
    at.button(key="open_saved:real_MRVL.json.gz").click().run()
    second = next(s for s in at.selectbox if s.key.startswith("second_"))
    wid = second.key[len("second_") :]
    second.select("박승호").run()
    at.text_area(key=f"rat_{wid}").input("원문 확인 후 동의").run()
    if at.selectbox(key=f"vote_{wid}").value is None:  # 판단 보류 안건은 결정을 직접 고른다
        at.selectbox(key=f"vote_{wid}").select("for").run()
    at.button(key=f"approve_{wid}").click().run()
    assert not at.exception
    aid = wid.split("@")[0]
    assert at.session_state["state"]["human_decisions"][aid].second_reviewer == "박승호"
    at.selectbox(key=f"tier_{wid}").select(3).run()
    at.text_area(key=f"rat_{wid}").input("Tier를 낮춰 고침").run()
    again = next(s for s in at.selectbox if s.key.startswith("second_") and s.key.endswith(wid))
    assert again.value is None and at.button(key=f"approve_{wid}").disabled


def test_real_mode_without_backend_does_not_fall_back_to_mock(monkeypatch) -> None:
    from kic_proxy_agent.llm.real_client import RealAgentLLMClient

    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setattr(RealAgentLLMClient, "has_live_backend", lambda self, role: False)
    with pytest.raises(llm_mode.LLMUnavailable):
        llm_mode.make_llm()


def test_runtime_dir_keeps_mock_records_apart(monkeypatch) -> None:
    monkeypatch.delenv("KIC_RUNTIME_DIR")
    mock_dir = llm_mode.runtime_dir()
    monkeypatch.delenv("KIC_APP_LLM")
    assert llm_mode.runtime_dir() == mock_dir / "app"


def test_display_title_only_softens_all_caps() -> None:
    assert (
        display_title("AMENDMENT OF CERTIFICATE OF INCORPORATION")
        == "Amendment of Certificate of Incorporation"
    )
    assert display_title("— Election of Director: Andrew Y. Ng") == (
        "Election of Director: Andrew Y. Ng"
    )
