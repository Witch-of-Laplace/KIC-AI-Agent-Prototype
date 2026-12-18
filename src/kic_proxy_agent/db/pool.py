"""Postgres 연결 풀 (#34). Neon이 쉬다 깨거나 SSL 연결이 끊겨도 다음 호출에서 새 연결을 받는다.

연결 하나를 프로세스 내내 붙잡지 않고, 쓸 때마다 풀에서 빌린다. 빌려 줄 때 `check`로 살아 있는지
확인하고 죽은 연결은 버린다. psycopg_pool은 `.[db]` extra라 함수 안에서 import한다.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

POOL_MIN_SIZE = 0  # 쉬는 동안 연결을 들고 있지 않는다 (Neon 자동 일시 중지와 맞춤)
POOL_MAX_SIZE = 5
POOL_MAX_IDLE = 60.0  # 초: 오래 쉰 연결은 닫는다
POOL_TIMEOUT = 20.0  # 초: 연결을 이 시간 안에 못 받으면 PoolTimeout(OperationalError)
CONNECT_TIMEOUT = 10  # 초: 연결 하나 맺는 시간 상한


def make_pool(dsn: str, *, configure: Callable[[Any], None] | None = None, **conn_kwargs: Any):
    """autocommit 연결 풀을 연다. 기본은 prepared statement를 쓰지 않는다(pooler에서도 안전).

    `conn_kwargs`는 연결 인자를 덮어쓴다 (체크포인터: row_factory·prepare_threshold).
    """
    from psycopg_pool import ConnectionPool

    kwargs = {
        "autocommit": True,
        "prepare_threshold": None,
        "connect_timeout": CONNECT_TIMEOUT,
        **conn_kwargs,
    }
    return ConnectionPool(
        dsn,
        min_size=POOL_MIN_SIZE,
        max_size=POOL_MAX_SIZE,
        max_idle=POOL_MAX_IDLE,
        timeout=POOL_TIMEOUT,
        check=ConnectionPool.check_connection,
        configure=configure,
        kwargs=kwargs,
        open=True,
    )
