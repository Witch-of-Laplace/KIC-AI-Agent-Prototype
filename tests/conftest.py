"""공용 fixture: 앱 화면 테스트가 실제 data/runtime에 실행 기록·체크포인트를 남기지 않게 한다 (#181)."""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _isolated_runtime_dir(tmp_path_factory, monkeypatch):
    monkeypatch.setenv("KIC_RUNTIME_DIR", str(tmp_path_factory.mktemp("runtime")))
    monkeypatch.setenv("KIC_APP_LLM", "mock")  # 개발 모드: 샘플 회사·Mock LLM (#260)
    st = sys.modules.get("streamlit")
    if st is not None:  # 앞 테스트가 만든 공유 저장소(st.cache_resource)를 버린다
        st.cache_resource.clear()
    yield
