"""승인 대기 알림 (#190): 설정이 있을 때만, 실행 기록 값으로만 알린다."""

from __future__ import annotations

import json

import pytest

from kic_proxy_agent.db.runs import RunRecord
from kic_proxy_agent.engine import notify


def _rec(t1: int, *, name: str = "TEST CORP") -> RunRecord:
    return RunRecord(
        thread_id="t",
        meeting_ref="TES",
        run_seq=1,
        company_name=name,
        ticker="TES",
        meeting_date="2026-05-01",
        agenda_total=5,
        tier_counts={"1": t1, "3": 5 - t1},
    )


def test_no_settings_no_notifiers() -> None:
    assert notify.notifiers_from_env({}) == []


def test_webhook_must_be_https() -> None:
    with pytest.raises(ValueError):
        notify.notifiers_from_env({"KIC_NOTIFY_WEBHOOK": "http://x"})


def test_both_channels_from_env() -> None:
    ns = notify.notifiers_from_env(
        {
            "KIC_NOTIFY_WEBHOOK": "https://hooks.example/x",
            "KIC_NOTIFY_EMAIL_TO": "a@b",
            "KIC_SMTP_HOST": "smtp.example",
        }
    )
    assert [type(n).__name__ for n in ns] == ["WebhookNotifier", "EmailNotifier"]


def test_digest_uses_run_values_only() -> None:
    subject, body = notify.queue_digest([_rec(2), _rec(0, name="OTHER")], failed=1)
    assert subject == "[KIC 의결권] 새 주총 2곳 승인 대기 (Tier 1 2건)"
    assert "TEST CORP (TES) · 주총 2026-05-01: 안건 5건, Tier 1 2건" in body
    assert "분석 실패 1건" in body and "투표는 제출되지 않았습니다" in body
    assert notify.queue_digest([], failed=0) is None


def test_webhook_posts_text_and_reports_failure(monkeypatch) -> None:
    sent = {}

    class _Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout):
        sent["url"], sent["body"] = req.full_url, json.loads(req.data)
        return _Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    n = notify.WebhookNotifier("https://hooks.example/x")
    assert notify.notify_all([n], "제목", "본문") == []
    assert sent["body"] == {"text": "제목\n본문"}

    def boom(req, timeout):
        raise OSError("down")

    monkeypatch.setattr(notify.urllib.request, "urlopen", boom)
    assert notify.notify_all([n], "제목", "본문") == ["웹훅 실패: OSError: down"]
