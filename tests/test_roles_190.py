"""권한 역할 (#190): 열람자·작성자·승인자."""

from __future__ import annotations

from kic_proxy_agent.engine import approval as ap


def test_roles_parse_with_korean_aliases_and_defaults() -> None:
    roles = ap.reviewer_roles("김영건:approver, 박승호:작성자 ,감사팀:열람자, 기존,이상:boss")
    assert roles == {
        "김영건": ap.APPROVER,
        "박승호": ap.AUTHOR,
        "감사팀": ap.VIEWER,
        "기존": ap.APPROVER,  # 역할 없으면 #183 이전처럼 모두 가능
        "이상": ap.VIEWER,  # 모르는 역할은 가장 좁게
    }
    assert ap.reviewer_roles(None) == {ap.DEFAULT_REVIEWER: ap.APPROVER}


def test_reviewer_options_drop_role_suffix() -> None:
    assert ap.reviewer_options("김영건:approver,박승호") == ["김영건", "박승호"]


def test_permissions() -> None:
    assert not ap.can_decide(ap.VIEWER) and not ap.can_decide(None)
    assert ap.can_decide(ap.AUTHOR) and ap.can_decide(ap.APPROVER)
    raw = "김:approver,박:author,이:approver"
    assert ap.second_approver_options(raw, "김") == ["이"]  # 본인·작성자 역할 제외
    assert ap.second_approver_options(None, "누구") == []  # 기본 이름은 실제 사람이 아님


def test_login_user_role(monkeypatch) -> None:
    import sys
    from pathlib import Path

    import pytest

    pytest.importorskip("streamlit")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
    import streamlit_app as app

    monkeypatch.delenv("KIC_REVIEWERS", raising=False)
    assert app._role_of("anyone@kic") == ap.APPROVER  # 목록이 없으면 #183처럼 모두 승인자
    monkeypatch.setenv("KIC_REVIEWERS", "kim@kic:author")
    assert app._role_of("kim@kic") == ap.AUTHOR
    assert app._role_of("stranger@kic") == ap.VIEWER  # 목록에 없는 로그인 사용자
    assert app._role_of(None) is None


def _app(monkeypatch, tmp_path, reviewers: str, dual: bool):
    import sys
    from pathlib import Path

    import pytest

    testing = pytest.importorskip("streamlit.testing.v1")
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root / "app"))
    monkeypatch.setenv("KIC_DEMO_CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path / "rt"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("KIC_REVIEWERS", reviewers)
    if dual:
        monkeypatch.setenv("KIC_DUAL_APPROVAL", "1")
    else:
        monkeypatch.delenv("KIC_DUAL_APPROVAL", raising=False)
    at = testing.AppTest.from_file(str(root / "app" / "streamlit_app.py"), default_timeout=60)
    at.run()
    at.sidebar.button[0].click().run()  # A사 분석
    return at


def _approve_button(at, aid: str):
    return next(b for b in at.button if b.key.startswith(f"approve_{aid}@"))


def test_viewer_cannot_save(monkeypatch, tmp_path) -> None:
    at = _app(monkeypatch, tmp_path, "감사팀:viewer", dual=False)
    assert not at.exception
    assert any("열람자" in w.value for w in at.warning)
    box = next(t for t in at.text_area if t.key.startswith("rat_AG-04@"))
    box.input("감사인 비감사 보수 확인").run()
    assert _approve_button(at, "AG-04").disabled
    assert next(b for b in at.button if b.key.startswith("reinv_AG-04@")).disabled


def test_tier1_needs_second_approver_when_dual_on(monkeypatch, tmp_path) -> None:
    at = _app(monkeypatch, tmp_path, "김영건:approver,박승호:approver,인턴:author", dual=True)
    assert not at.exception
    results = at.session_state["state"]["agenda_results"]
    t1 = next(a for a, r in results.items() if int(r.final_tier) == 1)
    next(t for t in at.text_area if t.key.startswith(f"rat_{t1}@")).input("원문 확인 완료").run()
    assert _approve_button(at, t1).disabled  # 2차 승인자 미선택
    pick = next(s for s in at.selectbox if s.key.startswith(f"second_{t1}@"))
    assert pick.options == ["선택하세요", "박승호"]  # 본인·작성자 역할 제외
    pick.select("박승호").run()
    assert not _approve_button(at, t1).disabled
    _approve_button(at, t1).click().run()
    assert not at.exception
    dec = at.session_state["state"]["human_decisions"][t1]
    assert dec.reviewer == "김영건" and dec.second_reviewer == "박승호"
