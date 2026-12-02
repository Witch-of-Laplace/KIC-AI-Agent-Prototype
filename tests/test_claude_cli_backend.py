"""#30·#33: Claude Code CLI(`claude -p`) 백엔드 — 가짜 subprocess로만 검증 (실제 CLI 호출 없음)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kic_proxy_agent.llm import ModelRole, RealAgentLLMClient
from kic_proxy_agent.llm import claude_cli as cc
from kic_proxy_agent.llm.runtime import CostTracker


def _ok_payload(text: str = '{"ok": true}', model: str = "claude-sonnet-x") -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": text,
        "total_cost_usd": 0.0123,
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 1000,
            "cache_read_input_tokens": 200,
            "output_tokens": 50,
        },
        "modelUsage": {model: {"inputTokens": 10, "outputTokens": 50, "costUSD": 0.0123}},
    }


class FakeRunner:
    def __init__(
        self, payload: dict[str, Any] | None = None, returncode: int = 0, *, empty: bool = False
    ) -> None:
        self.payload = None if empty else (payload or _ok_payload())
        self.returncode = returncode
        self.calls: list[dict[str, Any]] = []

    def __call__(self, cmd: list[str], **kw: Any) -> SimpleNamespace:
        sys_file = Path(cmd[cmd.index("--system-prompt-file") + 1])
        self.calls.append(
            {"cmd": cmd, "system": sys_file.read_text(encoding="utf-8"), **kw},
        )
        out = json.dumps(self.payload).encode() if self.payload is not None else b""
        return SimpleNamespace(returncode=self.returncode, stdout=out, stderr=b"boom")


def test_caller_builds_headless_command_and_maps_usage() -> None:
    fake = FakeRunner()
    call = cc.claude_cli_caller(executable="claude-bin", runner=fake)
    resp = call("sonnet", "SYS 한글", "USER 프롬프트", 0.0, 2048)
    c = fake.calls[0]
    cmd = c["cmd"]
    assert cmd[0] == "claude-bin" and "-p" in cmd
    assert cmd[cmd.index("--model") + 1] == "sonnet"
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert cmd[cmd.index("--tools") + 1] == ""
    assert {"--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands"} <= set(
        cmd
    )
    assert c["system"] == "SYS 한글" and c["input"] == "USER 프롬프트".encode()
    assert c["cwd"] and not (Path(c["cwd"]) / "CLAUDE.md").exists() and c["timeout"] > 0
    assert resp.text == '{"ok": true}' and resp.provider == "claude_cli"
    assert resp.model == "claude-sonnet-x"
    assert (resp.input_tokens, resp.output_tokens, resp.cost_usd) == (1210, 50, 0.0123)


@pytest.mark.parametrize(
    ("payload", "rc", "retryable"),
    [
        ({**_ok_payload(), "is_error": True, "api_error_status": 429, "result": "limit"}, 1, True),
        ({**_ok_payload(), "is_error": True, "api_error_status": 400, "result": "bad"}, 1, False),
        (None, 2, True),
    ],
)
def test_caller_errors(payload: dict[str, Any] | None, rc: int, retryable: bool) -> None:
    from kic_proxy_agent.llm.runtime import is_retryable_llm_error

    call = cc.claude_cli_caller(
        executable="x", runner=FakeRunner(payload, rc, empty=payload is None)
    )
    with pytest.raises(cc.ClaudeCLIError) as ei:
        call("haiku", "s", "u", 0.0, 10)
    assert is_retryable_llm_error(ei.value) is retryable


def test_caller_timeout() -> None:
    def runner(cmd: list[str], **kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])

    with pytest.raises(cc.ClaudeCLIError, match="시간 초과"):
        cc.claude_cli_caller(executable="x", timeout=1, runner=runner)("opus", "s", "u", 0, 1)


def test_resolve_windows_cmd_shim(tmp_path: Path) -> None:
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off", encoding="utf-8")
    assert cc.resolve_claude_executable(str(shim)) == ["cmd.exe", "/c", str(shim)]
    exe = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert cc.resolve_claude_executable(str(shim)) == [str(exe)]


def test_cost_tracker_prefers_reported_cost() -> None:
    t = CostTracker(usd_to_krw=1000.0)
    live = t.record("claude", "claude_cli", "sonnet", "op", 10, 5, cost_usd=0.5)
    hit = t.record("claude", "cache", "sonnet", "op", 10, 5, cached=True, cost_usd=0.5)
    assert (live.cost_usd, live.cost_krw) == (0.5, 500.0)
    assert (hit.cost_usd, hit.cost_krw) == (0.0, 0.0)


def _clear(mp: pytest.MonkeyPatch) -> None:
    for v in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LLM_BACKEND"):
        mp.delenv(v, raising=False)
    for v in (
        "KIC_CLAUDE_MODEL",
        "KIC_GPT_MODEL",
        "KIC_MINI_MODEL",
        "AGENT_MODEL",
        "AUDITOR_MODEL",
        "EXTRACTOR_MODEL",
    ):
        mp.delenv(v, raising=False)


def test_default_backend_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _clear(monkeypatch)
    llm = RealAgentLLMClient(cache_dir=tmp_path)
    assert llm.backend == "api"
    assert not any(llm.has_live_backend(r) for r in ModelRole)
    assert llm.models[ModelRole.GPT] == "gpt-4o"


def test_llm_backend_claude_cli_routes_all_roles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear(monkeypatch)
    monkeypatch.setenv("LLM_BACKEND", "claude_cli")
    monkeypatch.setenv("AUDITOR_MODEL", "gpt-4o")  # API용 값은 무시
    monkeypatch.setenv("EXTRACTOR_MODEL", "claude-haiku-custom")
    fake = FakeRunner()
    monkeypatch.setattr(cc.subprocess, "run", fake)
    monkeypatch.setattr(cc, "resolve_claude_executable", lambda explicit=None: ["claude"])
    llm = RealAgentLLMClient(cache_dir=tmp_path)
    assert all(llm.has_live_backend(r) for r in ModelRole)
    assert llm.models == {
        ModelRole.CLAUDE: "sonnet",
        ModelRole.GPT: "opus",
        ModelRole.MINI: "claude-haiku-custom",
    }
    assert (
        RealAgentLLMClient(cache_dir=tmp_path, force_mock=True).has_live_backend(ModelRole.CLAUDE)
        is False
    )

    r1 = llm.complete(ModelRole.GPT, "sys", "user")
    r2 = llm.complete(ModelRole.GPT, "sys", "user")  # 디스크 캐시 → CLI 재호출 없음
    assert len(fake.calls) == 1 and not r1.cached and r2.cached
    assert fake.calls[0]["cmd"][fake.calls[0]["cmd"].index("--model") + 1] == "opus"
    sm = llm.cost_tracker.summary()
    assert sm["live_calls"] == 1 and sm["cache_hits"] == 1
    assert sm["total_cost_usd"] == pytest.approx(0.0123)
