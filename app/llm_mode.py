"""화면·대기열 워커가 함께 쓰는 LLM 설정 및 0원 사전 점검 CLI (#260, #270).

KIC_APP_LLM=real  실제 LLM으로 분석·재조사
KIC_APP_LLM=mock  개발·테스트 전용: 샘플 회사와 Mock LLM을 켠다
비우면            분석을 새로 하지 않는다 (저장된 실제 분석의 승인·수정만)

점검 실행(LLM 호출 0회, 비밀값 출력 금지):
    uv run python app/llm_mode.py
    uv run python app/llm_mode.py --offline
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from kic_proxy_agent.llm import gemini
from kic_proxy_agent.llm.client import MockAgentLLMClient
from kic_proxy_agent.llm.runtime import read_llm_dotenv

APP_LLM_ENV = "KIC_APP_LLM"
RUNTIME_DIR_ENV = "KIC_RUNTIME_DIR"
REQUIRED_API_PACKAGES = ("anthropic", "openai", "httpx")
_RUNTIME = ROOT / "data" / "runtime"


class LLMUnavailable(RuntimeError):
    """분석에 쓸 실제 LLM이 준비되지 않았다."""


class NoLLM:
    """LLM 없이 승인만 할 때 그래프에 넣는다. 혹시 불리면 Mock 답을 지어내지 않고 멈춘다."""

    def _stop(self, *args, **kwargs):
        raise LLMUnavailable("실제 LLM이 연결되지 않아 분석할 수 없습니다.")

    plan_investigation = draft_votes = audit_draft = check_meeting_synthesis = _stop


def llm_mode() -> str:
    """ "real" / "mock" / "off"."""
    raw = (os.environ.get(APP_LLM_ENV) or "").strip().lower()
    return raw if raw in ("real", "mock") else "off"


def _api_requirements(backend: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """API 방식에 필요한 (키 변수, 패키지). Gemini는 httpx로 직접 불러 SDK가 필요 없다."""
    if backend == gemini.BACKEND_NAME:
        return (gemini.API_KEY_ENV_VAR,), ("httpx",)
    return ("ANTHROPIC_API_KEY", "OPENAI_API_KEY"), REQUIRED_API_PACKAGES


def _missing_api_packages(backend: str) -> list[str]:
    packages = _api_requirements(backend)[1]
    return [pkg for pkg in packages if importlib.util.find_spec(pkg) is None]


def _claude_cli_path() -> str | None:
    binary = (os.environ.get("CLAUDE_CLI_BIN") or "claude").strip() or "claude"
    return shutil.which(binary)


def make_llm():
    """(client, 이름). 실제 LLM은 키·구독·라이브러리가 없으면 켤 때 바로 막는다 (#270)."""
    mode = llm_mode()
    if mode == "mock":
        return MockAgentLLMClient(), "mock"
    if mode == "off":
        raise LLMUnavailable(f"{APP_LLM_ENV}=real을 설정해야 새로 분석할 수 있습니다.")
    from kic_proxy_agent.llm.claude_cli import BACKEND_NAME as CLI_BACKEND
    from kic_proxy_agent.llm.real_client import RealAgentLLMClient
    from kic_proxy_agent.llm.runtime import ModelRole

    client = RealAgentLLMClient()
    if client.backend == CLI_BACKEND:
        if not _claude_cli_path():
            raise LLMUnavailable(
                "LLM_BACKEND=claude_cli이지만 'claude' 실행 파일을 찾을 수 없습니다."
            )
    else:
        if missing := _missing_api_packages(client.backend):
            raise LLMUnavailable(f"실제 LLM 라이브러리가 설치되지 않았습니다: {', '.join(missing)}")
    if not all(client.has_live_backend(r) for r in ModelRole):
        raise LLMUnavailable("실제 LLM 키나 구독 설정(LLM_BACKEND)이 없습니다.")
    return client, "real"


def check_llm_readiness(*, online: bool = True) -> tuple[bool, list[str]]:
    """LLM 호출 없이 실제 분석 준비 상태를 점검한다. 비밀값은 절대 출력하지 않는다 (#270)."""
    dotenv_vals = read_llm_dotenv()

    def _has(key: str) -> bool:
        return bool((os.environ.get(key) or dotenv_vals.get(key) or "").strip())

    def _get(key: str) -> str:
        return (os.environ.get(key) or dotenv_vals.get(key) or "").strip()

    lines: list[str] = []
    ok = True

    mode = llm_mode()
    if mode == "real":
        lines.append(f"[OK] {APP_LLM_ENV}=real")
    else:
        ok = False
        lines.append(f"[MISSING] {APP_LLM_ENV}={mode} (실제 분석을 켜려면 real 필요)")

    backend = _get("LLM_BACKEND").lower() or "api"
    if backend == "claude_cli":
        lines.append("[OK] LLM_BACKEND=claude_cli (구독 방식)")
        cli = _claude_cli_path()
        if cli:
            lines.append(f"[OK] claude 실행 파일: {cli}")
        else:
            ok = False
            lines.append("[MISSING] claude 실행 파일을 PATH에서 찾을 수 없음")
    else:
        lines.append(f"[OK] LLM_BACKEND={backend} (API 방식)")
        keys, packages = _api_requirements(backend)
        for key in keys:
            if _has(key):
                lines.append(f"[OK] {key}: 설정됨")
            else:
                ok = False
                lines.append(f"[MISSING] {key}: 없음")
        for pkg in packages:
            if importlib.util.find_spec(pkg) is not None:
                lines.append(f"[OK] 패키지 {pkg}: 설치됨")
            else:
                ok = False
                lines.append(f"[MISSING] 패키지 {pkg}: 미설치")

    if online:
        if _has("SEC_USER_AGENT"):
            lines.append("[OK] SEC_USER_AGENT: 설정됨 (온라인 EDGAR 수집 가능)")
        else:
            ok = False
            lines.append("[MISSING] SEC_USER_AGENT: 없음 (온라인 EDGAR 수집 시 필요)")
    return ok, lines


def runtime_dir() -> Path:
    """결정·실행 기록 폴더. 따로 정하지 않으면 Mock으로 만든 기록(data/runtime)과 섞이지 않게 나눈다."""
    default = _RUNTIME if llm_mode() == "mock" else _RUNTIME / "app"
    return Path(os.environ.get(RUNTIME_DIR_ENV) or default)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="실제 LLM 분석 준비 상태 점검 (LLM 호출 0회)")
    parser.add_argument(
        "--offline",
        action="store_true",
        help="받아 둔 공시 캐시만 쓸 때 SEC_USER_AGENT 검사를 생략한다",
    )
    args = parser.parse_args(argv)
    ok, lines = check_llm_readiness(online=not args.offline)
    for line in lines:
        print(line)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
