"""화면 오류 문구를 한국어 안내로 바꾸는 함수 테스트 (#35)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

import errors
from errors import DB, QUOTA, TIMEOUT, friendly_error, friendly_stored
from llm_mode import LLMUnavailable

from kic_proxy_agent.ingest.edgar_client import EdgarError
from kic_proxy_agent.llm.gemini import GeminiError, GeminiQuotaError


@pytest.mark.parametrize(
    "exc",
    [GeminiQuotaError("Gemini 오류 429 RESOURCE_EXHAUSTED"), GeminiError("x", status_code=429)],
)
def test_quota(exc):
    assert friendly_error(exc) == QUOTA


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError(),
        httpx.ReadTimeout("slow"),
        subprocess.TimeoutExpired("claude", 10),
        GeminiError("Gemini 연결 실패: ReadTimeout (model=gemini-4-neon)", retryable=False),
    ],
)
def test_timeout(exc):
    assert friendly_error(exc) == TIMEOUT


def test_db_errors():
    psycopg = pytest.importorskip("psycopg")
    assert friendly_error(psycopg.OperationalError("server closed")) == DB
    assert friendly_error(psycopg.InterfaceError("connection closed")) == DB


def test_db_check_without_psycopg(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)  # import가 ImportError를 낸다
    assert friendly_error(RuntimeError("boom")) == "처리 중 오류가 났습니다 (RuntimeError)"


def test_korean_messages_kept():
    assert friendly_error(EdgarError("SEC 공시를 찾지 못했습니다")) == "SEC 공시를 찾지 못했습니다"
    msg = "실제 LLM이 연결되지 않아 분석할 수 없습니다."
    assert friendly_error(LLMUnavailable(msg)) == msg


def test_other_hides_details_but_logs(caplog):
    with caplog.at_level("WARNING", logger=errors.log.name):
        text = friendly_error(KeyError("secret-detail"))
    assert text == "처리 중 오류가 났습니다 (KeyError)"
    assert "secret-detail" not in text
    assert "secret-detail" in caplog.text


@pytest.mark.parametrize(
    ("stored", "expected"),
    [
        ("GeminiQuotaError: Gemini 오류 429 (model=x) RESOURCE_EXHAUSTED: quota", QUOTA),
        ("RuntimeError: Your credit balance is too low", QUOTA),
        ("GeminiError: Gemini 연결 실패: ReadTimeout (model=x)", TIMEOUT),
        ("OperationalError: consuming input failed: server closed the connection", DB),
        (None, ""),
        ("", ""),
        (
            "EdgarError: 0001234567-24-000429 공시 없음",
            "EdgarError: 0001234567-24-000429 공시 없음",
        ),
    ],
)
def test_stored(stored, expected):
    assert friendly_stored(stored) == expected


def test_stored_long_text_truncated():
    text = friendly_stored("ValueError: " + "가" * 500)
    assert len(text) == errors.MAX_STORED
    assert text.endswith("…")
