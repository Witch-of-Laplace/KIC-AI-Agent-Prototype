"""Claude Code CLI(`claude -p`) 헤드리스 백엔드 (#30·#33): API 키 없이 Claude 구독으로 실모델 호출.

`LLM_BACKEND=claude_cli`이면 RealAgentLLMClient가 세 역할 모두 이 caller를 쓴다.
- 시스템 프롬프트는 임시 파일(`--system-prompt-file`)로 Claude Code 기본 프롬프트를 대체하고,
  사용자 프롬프트는 stdin으로 넘긴다 (Windows 명령줄 길이·인용 문제 회피).
- 도구·MCP·설정·세션 저장을 끄고, 저장소 CLAUDE.md를 읽지 않도록 빈 임시 폴더에서 실행한다.
- `temperature`·`max_tokens`는 CLI가 받지 않으므로 무시된다 (캐시 키에는 그대로 들어간다).
- 비용은 CLI `total_cost_usd`(API 정가 환산, 구독 실청구 아님)를 그대로 기록한다.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kic_proxy_agent.llm.runtime import LLMQuotaError, ModelRole, ProviderCaller, RawLLMResponse

BACKEND_ENV_VAR = "LLM_BACKEND"
BACKEND_NAME = "claude_cli"
PROVIDER = "claude_cli"
DEFAULT_CLI_TIMEOUT_SEC = 600.0
# GPT 교차 검토 슬롯은 다른 Claude 모델(Opus)로 대체한다 (docs/decisions.md 기획서 이탈 기록).
CLAUDE_CLI_DEFAULT_MODELS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "sonnet",
    ModelRole.GPT: "opus",
    ModelRole.MINI: "haiku",
}
# Case A (#150): Planner·Drafter·Extractor는 low effort, Auditor(Opus)는 기본값 유지
CLAUDE_CLI_DEFAULT_EFFORTS: dict[ModelRole, str | None] = {
    ModelRole.CLAUDE: "low",
    ModelRole.GPT: None,
    ModelRole.MINI: "low",
}
CLAUDE_CLI_EFFORT_ENV_VARS: dict[ModelRole, str] = {
    ModelRole.CLAUDE: "CLAUDE_CLI_AGENT_EFFORT",
    ModelRole.GPT: "CLAUDE_CLI_AUDITOR_EFFORT",
    ModelRole.MINI: "CLAUDE_CLI_EXTRACTOR_EFFORT",
}
_CLAUDE_MODEL_HINTS = ("claude", "sonnet", "opus", "haiku", "fable")

Runner = Callable[..., Any]


_QUOTA_LIMIT_HINTS = (
    "5-hour limit",
    "five-hour limit",
    "hit your limit",
    "reached your limit",
    "limit reached",
    "usage limit",
    "session limit",
    "weekly limit",
    "out of extra usage",
    "spending cap",
    "credit balance is too low",
)


class ClaudeCLIError(RuntimeError):
    """CLI 실패. `status_code`가 4xx(429 제외)면 재시도하지 않는다 (runtime.is_retryable_llm_error)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ClaudeCLIQuotaError(ClaudeCLIError, LLMQuotaError):
    """구독 사용량 한도 도달(예: 5-hour limit) — 재시도하지 않고 즉시 중단한다."""


def is_quota_limit_message(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in _QUOTA_LIMIT_HINTS)


def is_claude_model(model: str) -> bool:
    return any(h in model.lower() for h in _CLAUDE_MODEL_HINTS)


def resolve_role_effort(role: ModelRole, dotenv_vals: dict[str, str] | None = None) -> str | None:
    """역할별 `--effort` 값 결정 (역할 전용 env > 전역 CLAUDE_CLI_EFFORT > Case A 기본값)."""
    dv = dotenv_vals or {}
    role_var = CLAUDE_CLI_EFFORT_ENV_VARS[role]
    raw = (
        os.environ.get(role_var)
        or dv.get(role_var)
        or os.environ.get("CLAUDE_CLI_EFFORT")
        or dv.get("CLAUDE_CLI_EFFORT")
    )
    if raw is not None:
        cleaned = raw.strip().lower()
        return None if cleaned in ("", "none", "default") else cleaned
    return CLAUDE_CLI_DEFAULT_EFFORTS[role]


def resolve_claude_executable(explicit: str | None = None) -> list[str]:
    """`claude` 실행 파일 경로. Windows npm shim(.cmd)이면 같은 패키지의 claude.exe를 직접 쓴다."""
    path = explicit or os.environ.get("CLAUDE_CLI_PATH") or shutil.which("claude")
    if not path:
        raise ClaudeCLIError("claude CLI를 찾지 못했습니다 (PATH 또는 CLAUDE_CLI_PATH 확인)")
    p = Path(path)
    if p.suffix.lower() in (".cmd", ".bat"):
        exe = p.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        if exe.is_file():
            return [str(exe)]
        return ["cmd.exe", "/c", str(p)]  # 인자는 모두 단순 토큰이라 cmd 인용 문제가 없다
    return [str(p)]


def build_args(model: str, system_file: Path, *, effort: str | None = None) -> list[str]:
    args = [
        "-p",
        "--output-format",
        "json",
        "--model",
        model,
        "--system-prompt-file",
        str(system_file),
        "--tools",
        "",
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
    ]
    if effort:
        args += ["--effort", effort]
    return args


def _parse_status_code(status: Any) -> int | None:
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    if isinstance(status, str) and status.strip().isdigit():
        return int(status.strip())
    return None


def parse_cli_output(stdout: str, model: str, *, stderr: str = "") -> RawLLMResponse:
    """`--output-format json` 결과 → RawLLMResponse (입력 토큰은 캐시 생성·읽기 포함 합계)."""
    try:
        d = json.loads(stdout)
    except ValueError as exc:
        combined = f"{stdout}\n{stderr}".strip()
        msg = f"claude CLI JSON 파싱 실패: {combined[:240]!r}"
        if is_quota_limit_message(combined):
            raise ClaudeCLIQuotaError(msg) from exc
        raise ClaudeCLIError(msg) from exc
    if not isinstance(d, dict):
        raise ClaudeCLIError("claude CLI 응답이 객체가 아닙니다")
    if d.get("is_error") or d.get("subtype") not in (None, "success"):
        status = d.get("api_error_status")
        raw_res = str(d.get("result") or "")
        msg = f"claude CLI 오류({d.get('subtype')}, status={status}): {raw_res[:300]}"
        code = _parse_status_code(status)
        if is_quota_limit_message(f"{raw_res}\n{stderr}"):
            raise ClaudeCLIQuotaError(msg, status_code=code)
        raise ClaudeCLIError(msg, status_code=code)
    u = d.get("usage") or {}
    in_tok = sum(
        int(u.get(k) or 0)
        for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
    )
    used = list((d.get("modelUsage") or {}).keys())
    cost = d.get("total_cost_usd")
    return RawLLMResponse(
        str(d.get("result") or ""),
        used[0] if len(used) == 1 else model,
        in_tok,
        int(u.get("output_tokens") or 0),
        False,
        PROVIDER,
        float(cost) if isinstance(cost, (int, float)) else None,
    )


_EFFORT_UNSET = object()


def claude_cli_caller(
    *,
    timeout: float = DEFAULT_CLI_TIMEOUT_SEC,
    executable: str | None = None,
    effort: str | None | object = _EFFORT_UNSET,
    runner: Runner | None = None,
) -> ProviderCaller:
    """`claude -p` 헤드리스 호출 caller (runner 주입으로 단위 테스트에서 실제 CLI를 띄우지 않음)."""
    run = runner or subprocess.run
    resolved_effort: str | None = (
        (os.environ.get("CLAUDE_CLI_EFFORT") or None)
        if effort is _EFFORT_UNSET
        else (str(effort) if effort else None)
    )

    def _call(model: str, system: str, user: str, temp: float, max_tok: int) -> RawLLMResponse:
        del temp, max_tok  # CLI 미지원
        cmd = resolve_claude_executable(executable)
        with tempfile.TemporaryDirectory(prefix="kic_claude_cli_") as tmp:
            sys_file = Path(tmp) / "system.txt"
            sys_file.write_text(system, encoding="utf-8")
            try:
                proc = run(
                    cmd + build_args(model, sys_file, effort=resolved_effort),
                    input=user.encode("utf-8"),
                    capture_output=True,
                    cwd=tmp,
                    timeout=timeout,
                )
            except subprocess.TimeoutExpired as exc:
                raise ClaudeCLIError(f"claude CLI 시간 초과({timeout:.0f}s)") from exc
        out = (proc.stdout or b"").decode("utf-8", errors="replace")
        err = (proc.stderr or b"").decode("utf-8", errors="replace")
        if proc.returncode != 0 and not out.strip():
            msg = f"claude CLI 종료 코드 {proc.returncode}: {err[:300]}"
            if is_quota_limit_message(err):
                raise ClaudeCLIQuotaError(msg)
            raise ClaudeCLIError(msg)
        return parse_cli_output(out, model, stderr=err)

    return _call
