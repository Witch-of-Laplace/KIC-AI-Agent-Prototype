# KIC 의결권 검토 앱 운영 이미지 (#189). 투표 제출 기능은 없다 — 파일만 만든다.
# 빌드: docker compose build   실행: docker compose up   (docs/demo_runbook.md '운영 실행')
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
WORKDIR /app

# 코드가 저장소 구조(config/, data/samples/)를 기준으로 경로를 잡으므로 editable 설치로 /app에 둔다
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv pip install --system --no-cache -e ".[ui,db,sec,llm]"

COPY app ./app
# 화면 색·글꼴. 로그인 비밀값(secrets.toml)은 이미지에 넣지 않고 실행할 때 연결한다
COPY .streamlit/config.toml ./.streamlit/config.toml
COPY config ./config
COPY data/samples ./data/samples
COPY data/demo_cache ./data/demo_cache
COPY data/translations ./data/translations

# 실제 LLM(KIC_APP_LLM=real)의 응답 캐시는 /app/data/cache/llm에 쓴다: 비루트 사용자가 쓸 수 있게
RUN useradd --create-home --uid 10001 kic && mkdir -p /data/runtime /data/edgar /app/data/cache \
    && chown -R kic /data /app/data/cache
USER kic

ENV KIC_RUNTIME_DIR=/data/runtime \
    KIC_EDGAR_CACHE_DIR=/data/edgar \
    KIC_FILINGS_DIR=/data/runtime/kic \
    PYTHONUNBUFFERED=1
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8501/_stcore/health', timeout=4)"
CMD ["streamlit", "run", "app/streamlit_app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true"]
