"""DATABASE_URL 없이도 앱을 다시 켜면 이어서 승인하게 하는 파일 체크포인터 (#181)."""

from __future__ import annotations

import enum
import inspect
import os
import pickle
import threading
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel

from kic_proxy_agent import schemas


def checkpoint_serde() -> JsonPlusSerializer:
    """체크포인트 역직렬화 허용 목록: LangGraph 기본 안전 타입 + `schemas`의 모델·Enum.

    등록하지 않으면 LangGraph가 경고하고 다음 버전부터 차단한다 (재시작 후 이어서 승인이 깨진다).
    목록 밖 타입은 막는다 (체크포인트 파일·DB를 누가 바꿔도 임의 클래스를 만들지 않게).
    """
    allowed = [
        (schemas.__name__, name)
        for name, obj in vars(schemas).items()
        if inspect.isclass(obj)
        and obj.__module__ == schemas.__name__
        and issubclass(obj, BaseModel | enum.Enum)
    ]
    return JsonPlusSerializer(allowed_msgpack_modules=allowed)


class FileCheckpointSaver(InMemorySaver):
    """DATABASE_URL이 없을 때 쓰는 체크포인터: 쓸 때마다 파일 하나에 통째로 저장한다.

    값은 LangGraph serde가 이미 직렬화한 바이트라 pickle로 묶기만 한다. 이 앱이 쓴 로컬 파일만
    읽는다 (외부에서 받은 파일을 넣지 않는다). 시연 규모(주총 수십 건)를 위한 것이고, 운영은 Postgres.
    """

    def __init__(self, path: Path) -> None:
        super().__init__(serde=checkpoint_serde())
        self.path = Path(path)
        # st.cache_resource로 여러 세션이 세이버 하나를 같이 쓴다: 바꾸기·저장·읽기를 한 잠금으로
        self._lock = threading.RLock()
        if self.path.exists():
            with self.path.open("rb") as f:
                storage, writes, blobs = pickle.load(f)
            for tid, by_ns in storage.items():
                for ns, ckpts in by_ns.items():
                    self.storage[tid][ns].update(ckpts)
            self.writes.update(writes)
            self.blobs.update(blobs)

    def _flush(self) -> None:
        storage = {
            tid: {ns: dict(c) for ns, c in by_ns.items()} for tid, by_ns in self.storage.items()
        }
        writes = {k: dict(v) for k, v in self.writes.items()}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        with tmp.open("wb") as f:
            pickle.dump((storage, writes, dict(self.blobs)), f)
        os.replace(tmp, self.path)

    def put(self, config, checkpoint, metadata, new_versions):
        with self._lock:
            out = super().put(config, checkpoint, metadata, new_versions)
            self._flush()
            return out

    def put_writes(self, config, writes, task_id, task_path=""):
        with self._lock:
            super().put_writes(config, writes, task_id, task_path)
            self._flush()

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            super().delete_thread(thread_id)
            self._flush()

    def get_tuple(self, config):
        with self._lock:
            return super().get_tuple(config)

    def list(self, config, **kwargs):
        with self._lock:
            items = [*super().list(config, **kwargs)]
        yield from items
