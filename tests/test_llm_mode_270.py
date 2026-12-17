"""배포 직전 실제 LLM 0원 점검 명령과 make_llm() 사전 검증 테스트 (#270)."""

from __future__ import annotations

import importlib.util
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import llm_mode


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "KIC_APP_LLM",
        "LLM_BACKEND",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "SEC_USER_AGENT",
        "CLAUDE_CLI_BIN",
    ):
        monkeypatch.delenv(var, raising=False)


def test_check_cli_reports_missing_items_without_leaking_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_env(monkeypatch)
    assert llm_mode.main([]) == 1
    out = capsys.readouterr().out
    for item in ("KIC_APP_LLM", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SEC_USER_AGENT"):
        assert f"[MISSING] {item}" in out

    # 키가 있어도 비밀 문자열 자체는 절대 출력하지 않는다
    secret_a, secret_o = "sk-ant-super-secret-value", "sk-openai-super-secret-value"
    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setenv("ANTHROPIC_API_KEY", secret_a)
    monkeypatch.setenv("OPENAI_API_KEY", secret_o)
    monkeypatch.setenv("SEC_USER_AGENT", "KIC Test test@example.com")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    assert llm_mode.main([]) == 0
    ok_out = capsys.readouterr().out
    assert secret_a not in ok_out and secret_o not in ok_out
    assert "[OK] ANTHROPIC_API_KEY: 설정됨" in ok_out


def test_check_cli_offline_and_claude_cli_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setenv("LLM_BACKEND", "claude_cli")
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert llm_mode.main(["--offline"]) == 1
    assert "claude" in capsys.readouterr().out

    monkeypatch.setattr(shutil, "which", lambda _cmd: "/usr/bin/claude")
    assert llm_mode.main(["--offline"]) == 0
    assert "[OK] claude 실행 파일" in capsys.readouterr().out


def test_value_only_in_dotenv_is_missing_for_both_check_and_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """점검은 통과하는데 앱은 안 켜지는 일이 없게 둘 다 환경 변수만 본다 (#277)."""
    _clear_env(monkeypatch)
    (tmp_path / ".env").write_text("LLM_BACKEND=gemini\nGEMINI_API_KEY=fake\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())
    assert llm_mode.main(["--offline"]) == 1
    assert "LLM_BACKEND=api" in capsys.readouterr().out
    monkeypatch.setenv("LLM_BACKEND", "gemini")
    assert llm_mode.main(["--offline"]) == 1
    assert "[MISSING] GEMINI_API_KEY" in capsys.readouterr().out
    with pytest.raises(llm_mode.LLMUnavailable):
        llm_mode.make_llm()


def test_make_llm_fails_upfront_when_library_or_cli_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name: None if name == "anthropic" else real_find_spec(name),
    )
    with pytest.raises(llm_mode.LLMUnavailable, match="anthropic"):
        llm_mode.make_llm()

    monkeypatch.setenv("LLM_BACKEND", "claude_cli")
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    with pytest.raises(llm_mode.LLMUnavailable, match="claude"):
        llm_mode.make_llm()
