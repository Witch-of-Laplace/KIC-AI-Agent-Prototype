"""#181 화면: 앱을 다시 켜도 '이어서 하기'로 같은 실행을 열고 승인 진행이 남는다."""

from __future__ import annotations

from pathlib import Path

import pytest

from kic_proxy_agent.db.runs import LocalJsonRunStore


def test_streamlit_resume_after_restart(monkeypatch, tmp_path: Path) -> None:
    """화면: 분석 시작 → 앱 재시작(새 세션) → '이어서 하기'로 같은 실행을 연다."""
    testing = pytest.importorskip("streamlit.testing.v1")
    import streamlit as st

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))
    app = str(Path(__file__).resolve().parents[1] / "app" / "streamlit_app.py")

    at = testing.AppTest.from_file(app, default_timeout=60)
    at.run()
    next(b for b in at.button if b.label == "주총 분석 시작").click().run()
    assert not at.exception and at.session_state["run"].thread_id == "meeting:acorp:1"

    st.cache_resource.clear()  # 프로세스 재시작 흉내: 공유 저장소도 새로 만든다
    at2 = testing.AppTest.from_file(app, default_timeout=60)
    at2.run()
    assert at2.session_state["state"] is None
    next(b for b in at2.button if b.label == "이 실행 열기").click().run()
    assert not at2.exception
    assert at2.session_state["run"].thread_id == "meeting:acorp:1"
    assert at2.session_state["state"]["agenda_results"]
    rationale = next(t for t in at2.text_area if t.key.startswith("rat_"))
    rationale.input("재시작 후 원문 확인, 초안 동의").run()
    wid = rationale.key[len("rat_") :]
    next(b for b in at2.button if b.key == f"approve_{wid}").click().run()
    assert not at2.exception
    assert LocalJsonRunStore(base_dir=tmp_path).get_run("meeting:acorp:1").decided == 1
