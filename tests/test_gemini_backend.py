"""LLM_BACKEND=gemini: 가짜 전송으로만 검증한다 (실제 Gemini 호출 0회)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from kic_proxy_agent.llm import ModelRole, RealAgentLLMClient, estimate_cost
from kic_proxy_agent.llm import gemini as gm
from kic_proxy_agent.llm import runtime as rt

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import llm_mode

KEY = "AIza-super-secret-value"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    names = ["LLM_BACKEND", "GEMINI_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"]
    names += [*rt.MODEL_ENV_VARS.values(), *rt.LEGACY_MODEL_ENV_VARS.values()]
    for name in [*names, "KIC_APP_LLM", "SEC_USER_AGENT"]:
        monkeypatch.delenv(name, raising=False)


def _ok(text: str = '{"ok": true}', finish: str = "STOP") -> dict[str, Any]:
    parts = [{"text": "생각 요약", "thought": True}, {"text": text}]
    return {
        "candidates": [{"content": {"parts": parts}, "finishReason": finish}],
        "usageMetadata": {
            "promptTokenCount": 100,
            "candidatesTokenCount": 20,
            "thoughtsTokenCount": 30,
        },
    }


def _call(handler: Any, *, key: str = KEY, user: str = "USER", **kw: Any) -> rt.RawLLMResponse:
    caller = gm.gemini_caller(key, transport=httpx.MockTransport(handler), **kw)
    return caller("gemini-4-neon", "SYS 한글 JSON", user, 0.0, 2048)


def test_request_shape_and_usage() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=_ok())

    resp = _call(handler, thinking_level="low")
    req = seen[0]
    assert str(req.url) == f"{gm.API_BASE}/gemini-4-neon:generateContent"  # URL에 키 없음
    assert req.headers["x-goog-api-key"] == KEY
    assert json.loads(req.content) == {
        "systemInstruction": {"parts": [{"text": "SYS 한글 JSON"}]},
        "contents": [{"role": "user", "parts": [{"text": "USER"}]}],
        "generationConfig": {
            "maxOutputTokens": gm.MIN_OUTPUT_TOKENS,
            "thinkingConfig": {"thinkingLevel": "low"},
            "responseMimeType": "application/json",
        },
        "store": False,
    }
    assert resp.text == '{"ok": true}'  # 생각 요약은 답에 섞지 않는다
    assert (resp.input_tokens, resp.output_tokens, resp.provider) == (100, 50, "gemini")


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_ok(finish="MAX_TOKENS"), "finishReason=MAX_TOKENS"),
        (_ok(finish="SAFETY"), "finishReason=SAFETY"),
        ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "blockReason=PROHIBITED"),
    ],
)
def test_truncated_or_blocked_answer_fails_with_reason(body: dict[str, Any], reason: str) -> None:
    with pytest.raises(gm.GeminiError, match=reason) as exc:
        _call(lambda _req: httpx.Response(200, json=body))
    assert isinstance(exc.value, rt.LLMStoppedError)  # B2 기준선이 미응답으로 처리한다
    assert not rt.is_retryable_llm_error(exc.value)


@pytest.mark.parametrize(("status", "retry"), [(400, False), (403, False), (503, True)])
def test_http_error_retry_decision_and_key_redaction(status: int, retry: bool) -> None:
    err = {"error": {"status": "SOME_STATUS", "message": f"bad key {KEY}"}}
    with pytest.raises(gm.GeminiError, match="SOME_STATUS") as exc:
        _call(lambda _req: httpx.Response(status, json=err))
    assert exc.value.status_code == status
    assert rt.is_retryable_llm_error(exc.value) is retry
    assert KEY not in str(exc.value)


def test_network_bad_body_and_bad_key_errors_hide_the_key() -> None:
    def broken(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed with {KEY}", request=req)

    with pytest.raises(gm.GeminiError, match="ConnectError") as exc:
        _call(broken)
    assert KEY not in str(exc.value) and rt.is_retryable_llm_error(exc.value)
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    with pytest.raises(gm.GeminiError, match="502"):
        _call(lambda _req: httpx.Response(502, text="<html>bad gateway</html>"))
    with pytest.raises(gm.GeminiError, match="형식") as exc:
        _call(lambda _req: httpx.Response(200, json=_ok()), key=f"{KEY}\nX: 1")
    assert KEY not in str(exc.value)


def test_read_timeout_is_not_retried() -> None:
    def slow(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(gm.GeminiError, match="ReadTimeout") as exc:
        _call(slow)
    assert not rt.is_retryable_llm_error(exc.value)


def test_rate_limit_waits_longer_then_stops_the_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr(gm.time, "sleep", waits.append)
    statuses = [429, 200]
    assert _call(lambda _req: httpx.Response(statuses.pop(0), json=_ok())).text
    assert waits == [10]
    waits.clear()
    with pytest.raises(rt.LLMQuotaError, match="429") as exc:  # 일괄 실행이 멈추는 오류
        _call(lambda _req: httpx.Response(429, json={}))
    assert waits == [10, 20, 40] and not rt.is_retryable_llm_error(exc.value)


def test_client_uses_gemini_for_all_roles_and_retries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BACKEND", "gemini")
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("KIC_CLAUDE_MODEL", "claude-sonnet-5-5")  # 다른 회사 모델은 건너뛴다
    monkeypatch.setenv("KIC_MINI_MODEL", " gemini-4-hydrogen ")
    statuses, real = [503, 200], gm.gemini_caller
    fake = httpx.MockTransport(lambda _req: httpx.Response(statuses.pop(0), json=_ok()))
    monkeypatch.setattr(gm, "gemini_caller", lambda k, **kw: real(k, transport=fake, **kw))
    client = RealAgentLLMClient(cache_dir=tmp_path)
    assert client.models == {
        ModelRole.CLAUDE: "gemini-4-neon",
        ModelRole.GPT: "gemini-4-carbon",
        ModelRole.MINI: "gemini-4-hydrogen",
    }
    assert client.retry_delay_sec == gm.MIN_RETRY_DELAY_SEC
    client.retry_delay_sec = 0
    assert all(client.has_live_backend(r) for r in ModelRole)
    assert client.complete(ModelRole.GPT, "s", "u").text == '{"ok": true}'
    rec = client.cost_tracker.records()[0]
    assert (rec.provider, rec.model, rec.cost_usd) == ("gemini", "gemini-4-carbon", 0.0014)
    assert all(estimate_cost(m, 1_000_000, 0)[0] > 0 for m in gm.GEMINI_DEFAULT_MODELS.values())


def test_key_from_dotenv_and_no_fallback_to_other_vendors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env = tmp_path / "fake_settings"
    env.write_text(f"LLM_BACKEND=gemini\nGEMINI_API_KEY={KEY}\n", encoding="utf-8")
    client = RealAgentLLMClient(load_dotenv=True, dotenv_path=env)
    assert client.backend == "gemini" and client.has_live_backend(ModelRole.GPT)

    monkeypatch.setenv("LLM_BACKEND", "gemini")
    other = RealAgentLLMClient(anthropic_api_key="a", openai_api_key="b", use_cache=False)
    assert not any(other.has_live_backend(r) for r in ModelRole)
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        other.complete(ModelRole.CLAUDE, "s", "u")


def test_unset_backend_is_unchanged_even_with_gemini_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    client = RealAgentLLMClient()
    assert client.backend == "api" and client.models == rt.DEFAULT_MODELS
    assert client.retry_delay_sec == 0.05 and client._callers == {}
    assert not any(client.has_live_backend(r) for r in ModelRole)


def test_preflight_and_make_llm(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("KIC_APP_LLM", "real")
    monkeypatch.setenv("LLM_BACKEND", "gemini")
    assert llm_mode.main(["--offline"]) == 1
    assert "[MISSING] GEMINI_API_KEY" in capsys.readouterr().out
    with pytest.raises(llm_mode.LLMUnavailable, match="키"):
        llm_mode.make_llm()

    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    real_find = importlib.util.find_spec
    monkeypatch.setattr(  # anthropic·openai 없이도 켜진다
        importlib.util,
        "find_spec",
        lambda name: None if name in ("anthropic", "openai") else real_find(name),
    )
    assert llm_mode.main(["--offline"]) == 0
    out = capsys.readouterr().out
    assert "[OK] GEMINI_API_KEY: 설정됨" in out and KEY not in out
    assert "ANTHROPIC" not in out
    assert llm_mode.make_llm()[1] == "real"
