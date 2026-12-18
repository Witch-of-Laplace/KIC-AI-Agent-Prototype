"""SEC EDGAR HTTP 클라이언트 (Block 1 · 이슈 #5).

SEC Fair Access 규칙을 코드로 지킨다:
- 모든 요청에 "이름 이메일" 형식의 User-Agent (환경 변수 SEC_USER_AGENT)
- 초당 10회 이하 (요청 간 최소 간격)
- 같은 URL은 디스크 캐시에서 읽어 재요청하지 않음
- 429·5xx는 최대 3회 재시도 (지수 백오프)

네트워크 호출은 `transport`로 주입할 수 있어, 테스트는 실제 SEC에 접속하지 않는다.
"""

from __future__ import annotations

import hashlib
import http.client
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[3] / "data" / "cache" / "edgar"
MAX_REQUESTS_PER_SECOND = 10
ALLOWED_HOSTS = ("https://www.sec.gov/", "https://data.sec.gov/", "https://efts.sec.gov/")
_UA_PATTERN = re.compile(r"^\S.*\s+[^@\s]+@[^@\s]+\.[^@\s]+$")
RETRY_STATUSES = {429, 500, 502, 503, 504}


class EdgarError(RuntimeError):
    """EDGAR 요청 실패."""


class CacheIntegrityError(EdgarError):
    """캐시 원문이 저장할 때 남긴 sha256 지문과 다르다 (잘림·디스크 오류·수정)."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


Transport = Callable[[str, dict[str, str]], HttpResponse]


def validate_user_agent(user_agent: str | None) -> str:
    """SEC가 요구하는 "이름 이메일" 형식인지 확인한다. 예시 값(example.com)은 거부."""
    if not user_agent or not _UA_PATTERN.match(user_agent.strip()):
        raise EdgarError(
            'SEC_USER_AGENT가 없거나 형식이 틀렸습니다. 예: SEC_USER_AGENT="Dokseo Team you@school.ac.kr"'
        )
    if "example.com" in user_agent:
        raise EdgarError(
            "환경 변수 또는 Streamlit Secrets의 SEC_USER_AGENT에 실제 연락 가능한 이메일을 넣어 주세요"
        )
    return user_agent.strip()


def urllib_transport(url: str, headers: dict[str, str]) -> HttpResponse:
    """표준 라이브러리 기반 기본 전송 (추가 의존성 없음)."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return HttpResponse(status=resp.status, body=resp.read())
    except urllib.error.HTTPError as e:
        return HttpResponse(status=e.code, body=e.read() or b"")


class RateLimiter:
    """요청 간 최소 간격을 보장해 초당 요청 수를 제한한다."""

    def __init__(
        self,
        max_per_second: int = MAX_REQUESTS_PER_SECOND,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # 경계에서 10회를 넘지 않도록 약간 여유를 둔다
        self.min_interval = 1.0 / max_per_second * 1.1
        self._clock = clock
        self._sleep = sleep
        self._last: float | None = None
        self._lock = threading.Lock()  # 여러 스레드가 함께 써도 초당 한도를 지킨다

    def wait(self) -> None:
        with self._lock:
            now = self._clock()
            if self._last is not None:
                gap = now - self._last
                if gap < self.min_interval:
                    self._sleep(self.min_interval - gap)
                    now = self._clock()
            self._last = now


class EdgarClient:
    """캐시·속도 제한·재시도를 갖춘 EDGAR GET 클라이언트."""

    def __init__(
        self,
        user_agent: str | None = None,
        cache_dir: Path | None = None,
        transport: Transport = urllib_transport,
        rate_limiter: RateLimiter | None = None,
        sleep: Callable[[float], None] = time.sleep,
        max_retries: int = 3,
    ) -> None:
        self.user_agent = validate_user_agent(user_agent or os.environ.get("SEC_USER_AGENT"))
        self.cache_dir = cache_dir or DEFAULT_CACHE_DIR
        self.transport = transport
        self.rate_limiter = rate_limiter or RateLimiter()
        self._sleep = sleep
        self.max_retries = max_retries
        self.network_calls = 0  # 테스트·로그용: 실제 네트워크 요청 횟수
        self.integrity_refetches = 0  # 캐시 지문 불일치로 다시 받은 횟수

    def cache_path(self, url: str) -> Path:
        return cache_path_for(self.cache_dir, url)

    def get(self, url: str, *, use_cache: bool = True) -> bytes:
        """URL 원문 바이트를 반환한다. 캐시에 있으면 네트워크를 쓰지 않는다."""
        if not url.startswith(ALLOWED_HOSTS):
            raise EdgarError(f"sec.gov 외 주소는 요청하지 않습니다: {url}")
        if use_cache:
            try:
                cached = read_cache_verified(self.cache_dir, url)
            except CacheIntegrityError:
                cached = None  # 지문이 다르면 다시 받아 덮어쓴다 (온라인)
                self.integrity_refetches += 1
            if cached is not None:
                return cached

        headers = {"User-Agent": self.user_agent, "Accept-Encoding": "identity"}
        last_status: int | str = 0
        for attempt in range(self.max_retries + 1):
            self.rate_limiter.wait()
            self.network_calls += 1
            try:
                resp = self.transport(url, headers)
            # 연결 실패·타임아웃(URLError 포함)·응답 중간 끊김(IncompleteRead)
            except (OSError, http.client.HTTPException) as e:
                last_status = f"network error: {e}"
                if attempt == self.max_retries:
                    break
                self._sleep(2**attempt)
                continue
            last_status = resp.status
            if resp.status == 200:
                if use_cache and not getattr(self.transport, "records_cache", False):
                    write_cache_entry(self.cache_dir, url, resp.body)
                return resp.body
            if resp.status not in RETRY_STATUSES or attempt == self.max_retries:
                break
            self._sleep(2**attempt)
        raise EdgarError(f"EDGAR 요청 실패 (HTTP {last_status}): {url}")


def _write_atomic(path: Path, body: bytes) -> None:
    # 임시 파일 이름을 쓰기마다 다르게: 여러 스레드·프로세스가 같은 키를 동시에 써도 서로의 tmp를 옮기지 않는다
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(body)
        tmp.replace(path)
    except OSError as e:
        tmp.unlink(missing_ok=True)
        raise EdgarError(f"캐시 저장 실패 ({path}): {e}") from e


def _write_if_absent(path: Path, body: bytes) -> None:
    """없을 때만 만든다 (예전 캐시 지문 채우기). 다른 쓰기가 먼저 남긴 지문을 덮지 않고, 실패해도 넘어간다."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except OSError:  # 이미 있음 · 읽기 전용 폴더
        return
    with os.fdopen(fd, "wb") as f:
        f.write(body)


def cache_path_for(cache_dir: Path, url: str) -> Path:
    key = hashlib.sha256(url.encode()).hexdigest()
    return cache_dir / key[:2] / key


def digest_path_for(cache_dir: Path, url: str) -> Path:
    """캐시 원문의 sha256 지문 파일. 캐시 폴더 옆 `<이름>-sha256/`에 둔다 (캐시 폴더를 훑는 스크립트와 섞이지 않게)."""
    key = hashlib.sha256(url.encode()).hexdigest()
    return cache_dir.with_name(f"{cache_dir.name}-sha256") / key[:2] / f"{key}.sha256"


def write_cache_entry(cache_dir: Path, url: str, body: bytes) -> None:
    """원문과 그 sha256 지문을 함께 저장한다."""
    _write_atomic(cache_path_for(cache_dir, url), body)
    _write_atomic(digest_path_for(cache_dir, url), sha256_hex(body).encode())


def read_cache_verified(cache_dir: Path, url: str) -> bytes | None:
    """캐시 원문을 읽고 지문과 대조한다. 없으면 None, 다르면 CacheIntegrityError.

    지문이 없는 예전 캐시는 처음 읽을 때 지문을 남겨, 그 뒤의 변경부터 잡는다.
    """
    path = cache_path_for(cache_dir, url)
    digest = digest_path_for(cache_dir, url)
    for attempt in range(2):  # 다른 쓰기가 원문과 지문 사이에 끼었을 수 있어 한 번 더 읽고 판단
        if not path.exists():
            return None
        body = path.read_bytes()
        actual = sha256_hex(body)
        if not digest.exists():
            _write_if_absent(digest, actual.encode())
            return body
        expected = digest.read_text(encoding="utf-8").strip()
        if expected == actual:
            return body
        if attempt == 0:
            time.sleep(0.05)
    raise CacheIntegrityError(
        f"캐시 원문 지문 불일치 (저장 {expected[:12]}… ≠ 지금 {actual[:12]}…): {url}"
    )


# 오프라인 재생은 요청을 보내지 않으므로 SEC_USER_AGENT 없이도 클라이언트를 만들 수 있게 한다
OFFLINE_USER_AGENT = "KIC Offline Replay offline@cache.invalid"


def cache_only_transport(cache_dir: Path) -> Transport:
    """캐시에 있는 응답만 돌려주는 전송 (--offline). 없으면 네트워크 대신 EdgarError."""

    def transport(url: str, headers: dict[str, str]) -> HttpResponse:
        body = read_cache_verified(cache_dir, url)  # 지문이 다르면 CacheIntegrityError로 멈춘다
        if body is None:
            raise EdgarError(f"오프라인 모드: 캐시에 없는 주소입니다 (먼저 온라인 실행): {url}")
        return HttpResponse(200, body)

    return transport


def recording_transport(cache_dir: Path, inner: Transport = urllib_transport) -> Transport:
    """200 응답을 모두 캐시에 남기는 전송. 캐시하지 않는 submissions도 오프라인 재생용으로 남는다."""

    def transport(url: str, headers: dict[str, str]) -> HttpResponse:
        resp = inner(url, headers)
        if resp.status == 200:
            write_cache_entry(cache_dir, url, resp.body)
        return resp

    transport.records_cache = True  # type: ignore[attr-defined]  EdgarClient.get이 같은 응답을 다시 쓰지 않게
    return transport


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
