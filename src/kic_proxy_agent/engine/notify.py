"""승인 대기 알림 (#190): 대기열 분석이 끝나면 담당자에게 메신저 웹훅·메일로 알린다.

알림은 '작업함에 무엇이 올라왔는지'만 전한다. 투표·승인은 하지 않는다.
보내는 곳은 환경 변수로만 정한다 (값이 없으면 알림 없음):

- `KIC_NOTIFY_WEBHOOK`: `{"text": ...}` JSON을 받는 https 웹훅 (Slack·Teams·사내 메신저)
- `KIC_NOTIFY_EMAIL_TO` + `KIC_SMTP_HOST` (선택 `KIC_SMTP_PORT`=587, `KIC_SMTP_USER`,
  `KIC_SMTP_PASSWORD`, `KIC_NOTIFY_EMAIL_FROM`): STARTTLS 메일

알림이 실패해도 분석 결과는 이미 저장됐으므로 예외를 올리지 않고 실패 사유만 돌려준다.
"""

from __future__ import annotations

import http.client
import json
import os
import smtplib
import urllib.error
import urllib.request
from collections.abc import Iterable, Mapping
from email.message import EmailMessage
from typing import Protocol

from kic_proxy_agent.db.runs import RunRecord


class Notifier(Protocol):
    def send(self, subject: str, body: str) -> str | None:
        """보내고 실패 사유(성공이면 None)를 돌려준다."""
        ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 따라가지 않는다: https로 검사한 주소가 http로 바뀌지 않게."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class WebhookNotifier:
    def __init__(self, url: str, *, timeout: float = 10.0) -> None:
        if not url.startswith("https://"):
            raise ValueError("알림 웹훅은 https 주소만 받습니다")
        self.url, self.timeout = url, timeout

    def send(self, subject: str, body: str) -> str | None:
        data = json.dumps({"text": f"{subject}\n{body}"}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        # 실패 사유에 예외 문구는 넣지 않는다: 웹훅 주소(토큰 경로)가 섞여 찍힐 수 있다
        try:
            with _OPENER.open(req, timeout=self.timeout) as resp:
                return None if 200 <= resp.status < 300 else f"웹훅 응답 {resp.status}"
        except urllib.error.HTTPError as exc:  # 3xx(리다이렉트 거부)·4xx·5xx
            return f"웹훅 응답 {exc.code}"
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return f"웹훅 실패: {type(exc).__name__}"


class EmailNotifier:
    def __init__(self, env: Mapping[str, str]) -> None:
        self.to = [a.strip() for a in env["KIC_NOTIFY_EMAIL_TO"].split(",") if a.strip()]
        self.host = env["KIC_SMTP_HOST"]
        self.port = int(env.get("KIC_SMTP_PORT") or 587)
        self.user = env.get("KIC_SMTP_USER") or None
        self.password = env.get("KIC_SMTP_PASSWORD") or None
        self.sender = env.get("KIC_NOTIFY_EMAIL_FROM") or self.user or "kic-proxy-agent@localhost"

    def send(self, subject: str, body: str) -> str | None:
        try:
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = subject, self.sender, ", ".join(self.to)
            msg.set_content(body)
            with smtplib.SMTP(self.host, self.port, timeout=10) as smtp:
                smtp.starttls()
                if self.user and self.password:
                    smtp.login(self.user, self.password)
                smtp.send_message(msg)
        except (
            OSError,
            smtplib.SMTPException,
            ValueError,
        ) as exc:  # ValueError: 헤더 CR/LF·비ASCII 로그인
            return f"메일 실패: {type(exc).__name__}: {exc}"
        return None


def notifiers_from_env(
    env: Mapping[str, str] | None = None, errors: list[str] | None = None
) -> list[Notifier]:
    """설정된 알림 채널. 잘못된 설정(http 웹훅, 숫자 아닌 포트)은 건너뛰고 사유를 errors에 남긴다."""
    env = os.environ if env is None else env
    out: list[Notifier] = []
    if url := (env.get("KIC_NOTIFY_WEBHOOK") or "").strip():
        try:
            out.append(WebhookNotifier(url))
        except ValueError as exc:
            if errors is not None:
                errors.append(f"웹훅 설정 오류: {exc}")
    if (env.get("KIC_NOTIFY_EMAIL_TO") or "").strip() and (env.get("KIC_SMTP_HOST") or "").strip():
        try:
            out.append(EmailNotifier(env))
        except ValueError:
            if errors is not None:
                errors.append("메일 설정 오류: KIC_SMTP_PORT는 숫자여야 합니다")
    return out


def queue_digest(records: Iterable[RunRecord], failed: int = 0) -> tuple[str, str] | None:
    """대기열 분석 결과 요약 (제목, 본문). 알릴 것이 없으면 None. 값은 실행 기록에서만 쓴다."""
    lines, tier1 = [], 0
    for r in records:
        t1 = r.tier_counts.get("1", 0)
        tier1 += t1
        name = r.company_name or r.meeting_ref
        ticker = f" ({r.ticker})" if r.ticker else ""
        date = f" · 주총 {r.meeting_date}" if r.meeting_date else ""
        lines.append(f"- {name}{ticker}{date}: 안건 {r.agenda_total}건, Tier 1 {t1}건 · 승인 대기")
    if not lines and not failed:
        return None
    subject = f"[KIC 의결권] 새 주총 {len(lines)}곳 승인 대기" + (
        f" (Tier 1 {tier1}건)" if tier1 else ""
    )
    body = "\n".join(lines) + (
        f"\n- 분석 실패 {failed}건: 미열람 주총 목록에서 사유 확인" if failed else ""
    )
    return subject, body + "\n\n미열람 주총 목록에서 검토·승인하세요. 투표는 제출되지 않았습니다."


def notify_all(notifiers: Iterable[Notifier], subject: str, body: str) -> list[str]:
    """모든 알림 채널로 보내고 실패 사유 목록을 돌려준다."""
    return [err for n in notifiers if (err := n.send(subject, body))]
