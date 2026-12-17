"""로그인은 선택 기능 (#267): 로그인 없이도 모두 쓰고, 로그인하면 그 계정이 담당자가 된다."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

st = pytest.importorskip("streamlit")
pytest.importorskip("authlib")
testing = pytest.importorskip("streamlit.testing.v1")

ROOT = Path(__file__).resolve().parents[1]
APP = str(ROOT / "app" / "streamlit_app.py")
AUTH = {
    "redirect_uri": "http://localhost:8501/oauth2callback",
    "cookie_secret": "test-cookie",
    "client_id": "test-client",
    "client_secret": "test-value",
    "server_metadata_url": "http://localhost:9/.well-known/openid-configuration",
}


class _User(dict):
    @property
    def is_logged_in(self) -> bool:
        return bool(self)


def _open(monkeypatch, tmp_path, *, user: dict | None = None, auth: dict | None = AUTH, **env):
    monkeypatch.setenv("KIC_APP_LLM", "mock")
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path))
    for key in ("DATABASE_URL", "KIC_REVIEWERS", "KIC_REQUIRE_LOGIN"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(st, "user", _User(user or {}))
    at = testing.AppTest.from_file(APP, default_timeout=60)
    if auth is not None:
        at.secrets["auth"] = auth
    at.run()
    assert not at.exception
    return at


def _labels(at) -> list[str]:
    return [b.label for b in at.sidebar.button]


def _approve_first(at):
    next(b for b in at.button if b.label == "주총 분석 시작").click().run()
    box = next(t for t in at.text_area if t.key.startswith("rat_"))
    box.input("원문 위치 확인 후 초안 동의").run()
    return next(b for b in at.button if b.key == "approve_" + box.key[len("rat_") :])


def test_guest_can_save_when_login_is_on(monkeypatch, tmp_path) -> None:
    at = _open(monkeypatch, tmp_path)
    assert "로그인" in _labels(at) and "로그아웃" not in _labels(at)
    button = _approve_first(at)
    assert not button.disabled
    button.click().run()
    (decision,) = at.session_state["state"]["human_decisions"].values()
    assert decision.reviewer == "스튜어드십 담당자"


def test_logged_in_account_becomes_reviewer(monkeypatch, tmp_path) -> None:
    at = _open(monkeypatch, tmp_path, user={"name": "김담당", "email": "kim@kic.test"})
    assert "로그아웃" in _labels(at) and "로그인" not in _labels(at)
    assert not [s for s in at.sidebar.selectbox if s.key == "reviewer"]
    _approve_first(at).click().run()
    (decision,) = at.session_state["state"]["human_decisions"].values()
    assert decision.reviewer == "김담당"


def test_required_login_locks_only_saving(monkeypatch, tmp_path) -> None:
    at = _open(monkeypatch, tmp_path, KIC_REQUIRE_LOGIN="1")
    assert "로그인" in _labels(at)
    assert _approve_first(at).disabled


def test_no_auth_config_hides_button_unless_required(monkeypatch, tmp_path) -> None:
    at = _open(monkeypatch, tmp_path, auth=None)
    assert "로그인" not in _labels(at) and at.session_state["reviewer_name"]
    locked = _open(monkeypatch, tmp_path, auth=None, KIC_REQUIRE_LOGIN="1")
    assert locked.session_state["reviewer_name"] is None and locked.sidebar.warning


def test_incomplete_auth_keeps_app_usable(monkeypatch, tmp_path) -> None:
    for bad in ({"client_id": "x"}, {**AUTH, "client_id": "   "}):
        at = _open(monkeypatch, tmp_path, auth=bad)
        assert "로그인" not in _labels(at)
        assert at.sidebar.warning and at.session_state["reviewer_name"]


def test_role_uses_verified_email_not_display_name(monkeypatch) -> None:
    """표시 이름을 승인자 이름으로 바꿔도 권한을 얻지 못한다."""
    sys.path.insert(0, str(ROOT / "app"))
    spec = importlib.util.spec_from_file_location("kic_app_267", APP)
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)
    boss = "boss@kic.test"
    monkeypatch.setenv("KIC_REVIEWERS", f"{boss}:approver")
    fake = {"name": boss, "email": "other@kic.test", "sub": "1"}
    assert app._role_of(app._login_name(fake)) == "viewer"
    assert app._role_of(app._login_name({"name": "누구", "email": boss})) == "approver"
    unverified = {"name": "누구", "email": boss, "email_verified": False, "sub": "2"}
    assert app._role_of(app._login_name(unverified)) == "viewer"
    monkeypatch.delenv("KIC_REVIEWERS")
    assert app._login_name({"name": "김담당", "email": boss}) == "김담당"
