"""#182 작업함: 주총별 최근 실행, Tier 1 → 13F 비중 → 주총일 순, 목록↔승인 화면 전환."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from kic_proxy_agent.db.runs import LocalJsonRunStore, RunRecord, inbox

APP = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")
T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _rec(ref: str, seq: int = 1, *, t1=0, w=None, date=None, total=3, error=None, minutes=0):
    return RunRecord(
        thread_id=f"meeting:{ref}:{seq}",
        meeting_ref=ref,
        run_seq=seq,
        started_at=T0 + timedelta(minutes=minutes),
        tier_counts={"1": t1, "3": total - t1},
        holding_weight_bps=w,
        meeting_date=date,
        agenda_total=total,
        error=error,
    )


def test_inbox_orders_by_tier1_then_weight_then_date() -> None:
    rows = inbox(
        [
            _rec("a", t1=0, w=50.0, date="2026-05-01"),
            _rec("b", t1=2, w=1.0, date="2026-06-01"),
            _rec("c", t1=0, w=50.0, date="2026-04-01"),
            _rec("d", t1=0, w=None, date="2026-01-01"),  # 비중 미확인은 맨 뒤
            _rec("e", t1=0, w=80.0, date=None),
        ]
    )
    assert [r.meeting_ref for r in rows] == ["b", "e", "c", "a", "d"]


def test_inbox_keeps_latest_run_per_meeting_and_drops_interrupted() -> None:
    rows = inbox(
        [
            _rec("a", 1, minutes=0),
            _rec("a", 2, minutes=5),
            _rec("b", 1, total=0),  # 분석 도중 꺼짐 → 이어서 할 수 없어 뺀다
            _rec(
                "c", 1, total=0, error="AgendasUnknownError: 안건 없음"
            ),  # 실패는 사유와 함께 남김
        ]
    )
    assert [(r.meeting_ref, r.run_seq) for r in rows] == [("a", 2), ("c", 1)]


def test_failed_rerun_does_not_hide_openable_run() -> None:
    rows = inbox([_rec("a", 1, minutes=0), _rec("a", 2, minutes=5, total=0, error="x")])
    assert [(r.run_seq, r.error) for r in rows] == [(1, None)]


def test_inbox_screen_round_trip_and_resume(monkeypatch, tmp_path: Path) -> None:
    """작업함 → 주총 열기 → 2건 승인 → 앱 재시작 → '진행 중 2/n' → 나머지 승인 → '완료'."""
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))

    def approve_one(at) -> None:
        done = set(at.session_state["state"].get("human_decisions") or {})
        box = next(
            t
            for t in at.text_area
            if t.key.startswith("rat_") and t.key[4:].split("@")[0] not in done
        )
        box.input("원문 위치 확인 후 초안 동의").run()
        at.button(key="approve_" + box.key[4:]).click().run()
        assert not at.exception
        assert len(at.session_state["state"]["human_decisions"]) == len(done) + 1

    at = testing.AppTest.from_file(APP, default_timeout=60)
    at.run()
    assert any("처리할 주총이 없습니다" in i.value for i in at.info)
    at.sidebar.selectbox[0].select("bcorp").run()
    at.sidebar.button[0].click().run()
    at.button(key="back_to_inbox").click().run()
    at.sidebar.selectbox[0].select("acorp").run()
    at.sidebar.button[0].click().run()
    total = len(at.session_state["state"]["agenda_results"])
    at.button(key="back_to_inbox").click().run()
    assert at.session_state["state"] is None
    opens = [b.key for b in at.button if (b.key or "").startswith("open_")]
    assert sorted(opens) == ["open_meeting:acorp:1", "open_meeting:bcorp:1"]

    at.button(key="open_meeting:acorp:1").click().run()
    approve_one(at)
    approve_one(at)

    st.cache_resource.clear()  # 앱 재시작
    at2 = testing.AppTest.from_file(APP, default_timeout=60)
    at2.run()
    assert at2.button(key="open_meeting:acorp:1").label == "이어서 검토"
    assert at2.button(key="open_meeting:bcorp:1").label == "검토하기"
    at2.button(key="open_meeting:acorp:1").click().run()
    for _ in range(total - 2):
        approve_one(at2)
    at2.button(key="back_to_inbox").click().run()
    # 끝난 주총은 목록에서 빠지고 결정 이력에 남는다 (#260)
    assert "open_meeting:acorp:1" not in [b.key for b in at2.button]
    at2.sidebar.radio[0].set_value("history").run()
    assert any("처리 완료" in e.label for e in at2.expander)
    run = LocalJsonRunStore(base_dir=tmp_path).get_run("meeting:acorp:1")
    assert run.finished and run.decided == total
