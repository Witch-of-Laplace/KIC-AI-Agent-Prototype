# 데모 런북 (#34): 녹화·실시간 1건·배포·장애 대응

화면은 2026-12-16에 개편했다(#206·#260, 좌측 메뉴 4개: **처리할 주총 · 결정 이력 · 선례 · 감사 로그**). 아래 2절 캡처 이미지는 12-02 구버전 화면이라 배치가 다르므로 최종 녹화 직전에 새 화면으로 다시 찍는다.

| 실행 방법 | 보이는 것 | 용도 |
|---|---|---|
| `streamlit run app/streamlit_app.py` (기본) | 실제 LLM 결과만: `data/demo_cache/*.json.gz` **9곳**(`AMZN·LLY·MRVL·MU·NVDA·ORCL·PANW·TSLA·WFC`, `#259·#271`). 열면 LLM 호출 없이 바로 승인·수정할 수 있고 새 분석 버튼은 안내 문구와 함께 잠긴 채 보인다(로컬 기본값. 공개 배포판은 Gemini로 실제 분석을 켜 두었다, 4절) | 배포·시연 |
| `KIC_APP_LLM=real` | 위 + 새 주총 분석·다시 조사. **새 공시 가져오기**를 누르면 KIC 보유 종목의 새 위임장을 찾아 바로 분석한다 (실제 LLM 호출, 사전 점검 `python app/llm_mode.py`) | 운영 |
| `KIC_APP_LLM=mock` | 가상 A사·B사 + Mock LLM (LLM·SEC·DB 없이 돈다). 실제 결과는 섞지 않는다 | 개발·테스트, 녹화 시나리오 1~5 |

화면 순서: **처리할 주총** → 회사 줄 클릭 → 안건 번호순 4단 카드(한국어 초록·핵심 판단·근거 원문) 확인 후 사유를 쓰고 저장 → 모두 저장하면 결재 요약·투표 지시 CSV·N-PX XML 초안 → **결정 이력**에서 끝난 안건을 눌러 수정(앞 결정은 해시 체인 **감사 로그**에 보존).

## 1. 준비 (녹화 PC)

```bash
uv pip install -e ".[ui]"
rm -rf data/runtime/memory          # 선례·교훈 메모리 초기화 (A사 → B사 흐름을 처음부터)
KIC_APP_LLM=mock uv run streamlit run app/streamlit_app.py
```

- 기록 폴더: Mock은 `data/runtime/`, 그 밖은 `data/runtime/app/`(서로 섞이지 않는다). `KIC_RUNTIME_DIR`로 바꿀 수 있다.
- Mock의 선례·교훈은 `data/runtime/memory/`에 쌓인다. 같은 A사를 두 번 돌리면 첫 실행의 교훈이 반영돼 화면이 달라지므로(예: Synthesis 경고가 사라짐) 녹화 직전마다 지운다.
- 브라우저 창은 1440×900 이상으로 둔다.

## 2. 녹화 시나리오 1~5 (기획서 p.8, `scripts/run_demo.py`와 같은 흐름)

| # | 클릭 순서 | 말할 포인트 | 예상 화면 |
|---|---|---|---|
| 1 | 사이드바 'A사 (AlphaTech Corp)' → **주총 분석 시작** | 사전 Tier(Block 5)로 Tier 1 → 2 → 3 순서로 정렬. Planner 가설·탐색 예산이 안건마다 다르고 Tier 3(외부감사인)은 탐색을 생략한다 | ![A사 검토](demo/01_acorp_review.png) |
| 2 | Tier 1 안건 2(Say-on-Pay)를 펼쳐 핵심 판단과 근거 원문을 본다 | Auditor가 근거 부족(각주 누락)을 잡아 Block 6·7을 다시 돌렸고, 각주 FN-COMP-4(일회성 보상)를 찾아 판정을 '찬성+관여'로 고쳤다. 원문 위치 링크와 쪽수를 사람이 직접 확인한다 | 같은 화면 왼쪽 열 |
| 3 | 상단 노란 상자 **[Block 11 Synthesis SYN-COMP-CHAIR-02]** | 보수안의 관여 플래그와 보수위원장 선임 안건을 같이 본다(주총 단위 모순 점검 → Block 9 재검증) | 같은 화면 상단 |
| 4 | 안건 2의 '이 안건만 다시 조사'를 펼쳐 `작년 반대 사유가 해소되었는지 확인` 입력 → **해당 안건만 재조사** | 사람이 지시한 안건만 Block 6부터 다시 돈다. 다른 안건 카드는 그대로다 | 같은 목록, 안건 2만 바뀜 |
| 5a | 안건마다 '승인 사유'(5자 이상) 입력 → **이 안건 승인 저장**. Tier 2·3은 접힌 카드를 펼쳐서 같은 작업 | 사유 없이는 버튼이 잠긴다(사유 없는 선례 미확정). 저장한 안건은 `승인 저장됨(FOR)` 배지와 `승인 저장 n/4건`으로 보인다 | ![승인 배지](demo/02_acorp_saved_badge.png) |
| 5b | 4건 모두 저장 | Block 13 결재 요약(대행사 가상 권고 차이·원문 위치·N-PX 사후 비교)과 투표 지시 CSV. **CSV는 대행사 플랫폼 업로드용 파일일 뿐 투표를 제출하지 않는다** | ![결재 요약](demo/03_acorp_deliverable.png) |
| 5c | 사이드바 'B사 (BetaSemi Inc — 후속 기업)' → **주총 분석 시작** | A사에서 확정한 선례(PREC-2026-ACRP-…)를 B사 초안이 인용하고, 보수안 반대 ↔ 보수위원장 찬성 모순을 Synthesis가 잡는다 | ![B사](demo/04_bcorp_precedent.png) |

이어서 실기업 결과(`KIC_APP_LLM` 없이 다시 실행): **처리할 주총**에서 실제 LLM 결과 **9곳**(`AMZN·LLY·MRVL·MU·NVDA·ORCL·PANW·TSLA·WFC`) 중 1~2곳을 열어 안건 한국어 초록·4단 카드·결정 저장 후 **결정 이력**에서 수정하는 흐름을 시연한다.

Mock LLM으로 만든 나머지 실기업과 A·B사 결과는 배포에서 뺐고 테스트용으로 `tests/fixtures/demo_cache/`에만 있다.

## 3. 실시간 1건

실제 LLM을 부르므로 먼저 팀과 상의한다. `KIC_APP_LLM=real`로 켜고 목록 오른쪽 위 **새 주총 분석**에 티커를 넣는다. EDGAR 캐시가 없으면 '받아 둔 공시만 사용'을 끄고 연락처가 든 `SEC_USER_AGENT`를 넣는다.

## 4. 배포 (Streamlit Community Cloud)

**배포 주소**: https://kic-ai-agent-voting-prototype.streamlit.app/ (2026-12-17 배포, `main` 기준. 로그인 없이 9곳 목록과 안건 열기 확인)

2026-12-18부터 배포판은 Secrets에 `KIC_APP_LLM=real`, `LLM_BACKEND=gemini`, `GEMINI_API_KEY`, `SEC_USER_AGENT`를 넣어 실제 분석을 한다(OpenAI 결제가 안 돼 Gemini로 세 역할을 모두 돌린다, 4-3절 'Gemini로 켜기'). 같은 날 VISA(V)·MICRON 실시간 분석이 끝까지 돌았다.

- 12시간 동안 접속이 없으면 잠든다. 심사 전에 한 번 열어 깨워 둔다
- 관리(로그·Reboot·Settings): share.streamlit.io에서 workspace를 `witch-of-laplace`로 바꾼다. 저장소 쓰기 권한이 있는 두 사람 모두 가능하고, 새 배포는 저장소 주인만 한다
- 저장소 이름·소유자를 바꾸면 앱 관리 권한이 끊기므로 바꾸지 않는다
- `main`에 머지하면 몇 분 안에 다시 배포되지만, `src/` 코드는 앱이 켜질 때 읽은 것을 계속 쓴다. `src/`가 바뀐 배포 뒤에는 **Reboot**을 한 번 한다(안 하면 `unexpected keyword argument` 같은 오류가 난다)
- 실제 분석을 켜려면 Secrets에 `KIC_APP_LLM`·키·`SEC_USER_AGENT`를 넣는다(4-3절). API 경로(`api`)를 쓸 때는 Anthropic·OpenAI 모두 구독과 별개로 **API 크레딧을 미리 충전**해야 한다(없으면 `credit balance is too low` 400 오류). 지금 배포판은 Gemini를 쓴다

저장소만으로 돈다: `app/requirements.txt`(검증한 버전 고정)와 커밋된 실제 LLM 결과 `data/demo_cache/`를 쓴다.
저장된 결과만 보여 줄 때는 환경 변수가 필요 없다. 실제 분석에는 Secrets의 LLM 변수가, 기록을 재시작 뒤에도 남기려면 `DATABASE_URL`이 필요하다. `KIC_DEMO_CACHE_DIR`(기본 `data/cache/demo/`)에 실제 LLM 결과가 더 있으면 함께 보인다.

사람이 할 일 (계정·권한이 필요해 에이전트가 못 함):
- [x] 이 PR 머지 후 `main` 기준으로 배포
- [x] share.streamlit.io에 GitHub로 로그인하고 `Witch-of-Laplace` 조직 저장소 접근을 허용한다 (조직 소유자 승인이 필요할 수 있음)
- [x] Create app → 저장소 `Witch-of-Laplace/KIC-AI-Agent-Prototype`, 브랜치 `main`, Main file `app/streamlit_app.py`, Advanced settings에서 Python 3.12
- [x] Secrets는 로그인을 쓰지 않을 때 비워 둔다. `DATABASE_URL`에는 Neon Postgres 주소를 넣는다(2026-12-18~). LLM 변수는 실제 분석을 켤 때만 넣는다(지금 배포판: Gemini, 4절). 선택적 OIDC 로그인을 켤 때만 아래 4-2절의 `[auth]` 블록을 넣는다(`redirect_uri`는 `https://<앱 주소>/oauth2callback`)
- [x] 배포 후 확인: 9곳 목록과 안건 열기(12-17), V·MU 실시간 분석(12-18)
- [x] 앱 공개 범위(공개 또는 심사위원 초대)를 정하고 URL을 #34 코멘트에 남긴다

배포본 주의: 모든 방문자가 같은 저장소(Neon Postgres)를 같이 쓴다. 실행 기록·체크포인트·결정·선례·감사 로그는 재시작 뒤에도 남는다. 새 공시 대기열 파일(runtime 폴더)은 재시작하면 지워지므로 '새 공시 가져오기'로 다시 만든다. 녹화는 로컬에서 한다.

번들에 회사 추가·갱신 (실제 LLM 호출이 생기므로 먼저 상의하고 한 곳씩):

```bash
uv run python scripts/run_real_15.py --llm real --tickers NVDA --demo-cache data/cache/demo_build
uv run python app/demo_cache.py --bundle-from data/cache/demo_build  # data/demo_cache/*.json.gz (같은 입력이면 같은 바이트)
```

Mock LLM 결과를 넣어도 화면은 `source`를 보고 걸러내고, 테스트(`test_demo_cache.py`)가 실패한다.

## 4-1. 운영 실행 (Docker, #189)

시연판(Streamlit Cloud)은 위 4절처럼 Neon Postgres(`DATABASE_URL`)에 기록을 남긴다. 실제 시즌에 담당자 여러 명이 같이 쓰는 운영판은 Docker로 앱과 Postgres(pgvector)를 함께 띄운다.

1. `.env`(커밋 금지)에 아래 변수를 넣는다. 값은 팀 비밀 보관처에서 받는다.

| 변수 | 필수 | 뜻 |
|---|---|---|
| `POSTGRES_PASSWORD` | 예 | DB 비밀번호. 앱의 `DATABASE_URL`에 그대로 들어가므로 `@ : / # % ?` 없이 만든다 (예: `openssl rand -hex 24`) |
| `POSTGRES_USER`, `POSTGRES_DB` | 아니오 | 기본 `kic` |
| `KIC_REVIEWERS` | 권장 | 승인 담당자 목록, 쉼표 구분 (#183). 역할은 `이름:approver`(승인자)·`author`(작성자)·`viewer`(열람자), 없으면 승인자 (#190) |
| `KIC_DUAL_APPROVAL` | 운영 권장 | `1`이면 Tier 1 안건은 작성자와 다른 승인자가 2차 승인해야 선례로 확정 (#190) |
| `KIC_NOTIFY_WEBHOOK` / `KIC_NOTIFY_EMAIL_TO`·`KIC_SMTP_*` | 선택 | 대기열 분석 뒤 승인 대기 알림(https 웹훅·메일) (#190) |
| `SEC_USER_AGENT` | 온라인 수집 시 | SEC가 요구하는 "이름 연락처" 문자열. '캐시만 사용'이면 없어도 된다 |
| `KIC_APP_LLM` | 새 분석을 할 때 | `real`이면 실제 LLM으로 분석한다(LLM 키 변수도 필요). 비우면 저장된 결과의 승인·수정만 되고 대기열 워커는 실패로 끝난다. `mock`은 개발용 |

2. 실행 (Docker Compose 2.24 이상): `docker compose up --build -d` → http://localhost:8501
3. 상태 확인: `docker compose ps`에서 `app`이 `healthy`(Streamlit `/_stcore/health`), `db`가 `healthy`
4. 저장 위치: 선례·교훈·감사 로그·실행 기록·체크포인트는 Postgres 볼륨 `pgdata`, EDGAR 캐시는 볼륨 `edgar`. 앱을 다시 띄워도 목록·이어서 승인이 그대로 남는다
   - **처음 배포하기 전에**: 전에 Mock으로 돌려 본 볼륨이 있으면 Mock 선례·교훈이 실제 분석에 섞인다. 백업한 뒤 새 볼륨으로 시작한다(`COMPOSE_PROJECT_NAME=kic-prod`처럼 이름을 바꾸면 기존 볼륨을 지우지 않아도 된다). `KIC_APP_LLM=mock`은 운영 DB에 연결하지 않는다
5. 백업: `docker compose exec -T db pg_dump -U "${POSTGRES_USER:-kic}" "${POSTGRES_DB:-kic}" > backup_$(date +%F).sql`
6. 종료: `docker compose down` (볼륨은 남는다. `-v`를 붙이면 DB까지 지워지므로 쓰지 않는다)

새 주총 공시 자동 수집 (#186): 13F 최신 분기 보유 회사마다 SEC 공시 목록을 조회해 새 DEF 14A를 대기열(`proxy_queue.json`, runtime 폴더)에 넣는다. 이미 넣은 접수번호는 건너뛴다. 13F 캐시가 먼저 있어야 한다(`ingest kic`).

```bash
# 처음 한 번 + 분기마다 (13F 공시 뒤): KIC 13F·N-PX를 받아 CUSIP→CIK 연결 (볼륨 /data/runtime/kic에 남는다)
docker compose exec -T app python -m kic_proxy_agent.ingest kic
# 하루 한 번 (예: 매일 07:00, 서버 crontab). 보유·투표 980여 곳을 차례로 조회해 몇 분 걸린다 (SEC 초당 10건 제한)
0 7 * * * cd /srv/kic && docker compose exec -T app python -m kic_proxy_agent.ingest queue --since "$(date -d '-60 days' +\%F)"
# 수집 + 분석까지 자동으로 (KIC_APP_LLM=real과 LLM 키 필요, 비용이 든다). 위 수집 명령 대신 이것 하나만 건다.
# 새 공시를 찾고 바로 실제 LLM으로 분석해 '처리할 주총'에 올린다. 하루 최대 5건, 남은 건은 다음 날
0 7 * * * cd /srv/kic && docker compose exec -T app python app/queue_worker.py --scan --since "$(date -d '-60 days' +\%F)" --limit 5
# 로컬 시험: 비중 상위 20곳만
SEC_USER_AGENT="이름 이메일" uv run python -m kic_proxy_agent.ingest queue --since 2026-01-01 --top 20
```

## 4-2. 선택적 OIDC 로그인 설정 (#267)

로그인은 선택 기능이다(기본 꺼짐). 심사위원 등 계정이 없는 방문자도 로그인 없이 모든 기능을 쓸 수 있고, 로그인하면 그 계정이 승인 담당자로 기록된다. `KIC_REQUIRE_LOGIN=1`을 켜면 로그인한 사람만 결정을 저장할 수 있다(열람은 계속 공개).

1. **Google Cloud Console OAuth 클라이언트 생성**: 웹 애플리케이션용 OAuth 2.0 클라이언트를 만들고 승인된 리디렉션 URI에 로컬 `http://localhost:8501/oauth2callback`, 배포 `https://<앱 주소>/oauth2callback`을 등록한다.
2. **로컬 비밀값 파일 (`.streamlit/secrets.toml`, 커밋 금지)**:

```toml
[auth]
redirect_uri = "http://localhost:8501/oauth2callback"
cookie_secret = "길고-무작위인-문자열"
client_id = "구글에서-받은-값"
client_secret = "구글에서-받은-값"
server_metadata_url = "https://accounts.google.com/.well-known/openid-configuration"
```

3. **Streamlit Community Cloud**: 앱 Settings → Secrets에 같은 `[auth]` 블록을 넣되 `redirect_uri`만 배포 주소(`https://<앱 주소>/oauth2callback`)로 바꾼다.
4. **Docker 운영 실행**: `Authlib`은 이미지에 이미 설치되어 있고, `.streamlit/secrets.toml`은 보안상 이미지에 포함하지 않는다(`.dockerignore`). 실행 시 호스트 파일을 읽기 전용 볼륨으로 마운트한다:
   ```yaml
   # docker-compose.override.yml (커밋 금지)
   services:
     app:
       volumes:
         - ./.streamlit/secrets.toml:/app/.streamlit/secrets.toml:ro
   ```
5. **역할 매칭 주의**: `KIC_REVIEWERS`와 로그인을 함께 쓸 때는 표시 이름이 아니라 **확인된 이메일**로 목록을 적는다(예: `kim@example.com:approver`). 목록에 없는 로그인 계정은 열람자(`viewer`)가 된다. `secrets.toml` 문법이 깨지면 안전하게 승인이 잠긴다.

## 4-3. 배포 직전 실제 LLM 켜기·끄기·비용 주의 (#270)

로컬 기본값은 `KIC_APP_LLM`을 비워 두어 LLM 호출을 막는다(저장된 실제 분석 승인·수정만 가능). 공개 배포판은 아래 'Gemini로 켜기' 방식으로 켜 두었다. 실시간 분석이 필요할 때만 아래 순서로 켠다.

1. **사전 점검 (LLM 호출 0회)**:
   ```bash
   uv run python app/llm_mode.py            # 온라인 EDGAR 수집 포함 점검
   uv run python app/llm_mode.py --offline  # 캐시만 쓸 때
   ```
   `KIC_APP_LLM`, 방식(`api`·`claude_cli`·`gemini`), 키 유무(값은 출력 금지), `anthropic`·`openai`·`httpx` 설치(또는 `claude` 실행 파일), `SEC_USER_AGENT`를 확인하고 빠진 항목이 있으면 종료 코드 `1`로 끝난다.
2. **켜는 순서**:
   - Anthropic·OpenAI 콘솔에서 **월/일 API 사용 한도(spending limit)**를 먼저 건다.
   - 시험은 `KIC_AUTO_ANALYZE_LIMIT=1`로 시작한다. **새 공시 가져오기**의 하루 한도이며 기본은 5건이다. 대기열 버튼과 워커가 오늘 분석한 건도 함께 센다. 워커는 이 값을 정했을 때만 `--limit`과 함께 지킨다. 대기열 버튼과 티커 직접 분석은 하루 실제 AI 분석 전체 한도(`KIC_MANUAL_ANALYZE_LIMIT`, 기본 5건)를 지킨다. 실행 기록(DB)으로 세므로 재시작해도 줄지 않는다.
   - 대기열은 `KIC_ANALYZE_WORKERS`건씩(기본 3) 동시에 분석한다. API 사용량 한도에 걸리면 1로 낮춘다.
   - 공개 배포판은 로그인 없이 열려 있어 누구나 새 분석을 누를 수 있다. 비용은 하루 자동 분석 한도(`KIC_AUTO_ANALYZE_LIMIT`, 배포판은 1건)로 막고, Google 결제 예산 알림을 요청해 두었다(#292). 티커 직접 분석·대기열 버튼은 하루 전체 한도(`KIC_MANUAL_ANALYZE_LIMIT`, 기본 5건)로 막는다. 더 막아야 하면 **로그인 필수(`KIC_REQUIRE_LOGIN=1`)**로 바꾼다.
   - `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `SEC_USER_AGENT`(온라인 수집 시), `KIC_APP_LLM=real`을 설정한다. 기본 모델은 Claude `claude-sonnet-5-5`, GPT `gpt-4o`, mini `gpt-4o-mini`이며 `KIC_CLAUDE_MODEL`·`KIC_GPT_MODEL`·`KIC_MINI_MODEL`로 바꿀 수 있다.
   - 팀과 상의한 뒤 회사 **한 곳씩** 시험한다.
3. **끄는 법**: `KIC_APP_LLM`을 비우거나 삭제하고 앱을 재시작하면 즉시 저장된 결과 열람·승인 전용으로 돌아간다(비용 0원). API 키도 함께 제거해 두면 더 안전하다.

### Gemini로 켜기 (코드 기본은 꺼짐, 공개 배포판이 쓰는 방식)

Anthropic·OpenAI 키 대신 Gemini 키 하나로 세 역할을 모두 돌린다. 위 켜는 순서에서 키 부분만 아래로 바꾼다.

1. 사람이 [Google AI Studio](https://aistudio.google.com/apikey)에서 키를 만들고 **결제를 연결**한 뒤 [월 지출 한도](https://aistudio.google.com/spend)를 건다(집계가 10분쯤 늦어 조금 넘을 수 있다). 기본 초안·감사 모델은 무료 등급에서 쓸 수 없다.
2. 환경 변수(배포는 Secrets)에 `KIC_APP_LLM=real`, `LLM_BACKEND=gemini`, `GEMINI_API_KEY`를 넣는다. 키는 저장소·채팅·화면에 남기지 않는다.
3. `uv run python app/llm_mode.py`로 점검한다(LLM 호출 0회. 환경 변수만 보므로 `.env`에만 적은 값은 없는 것으로 나온다. 키가 맞는지는 모른다). 끌 때는 `LLM_BACKEND`와 `GEMINI_API_KEY`를 지운다.

| 역할 | 기본 모델 | 100만 토큰 단가(입력/출력) | 바꾸는 변수 |
|---|---|---|---|
| 계획·초안·종합 | `gemini-4-neon` | $3.00 / $15.00 | `KIC_CLAUDE_MODEL` |
| 감사 | `gemini-4-carbon` | $4.00 / $20.00 | `KIC_GPT_MODEL` |
| 추출 | `gemini-3.5-flash-lite` | $0.30 / $2.50 | `KIC_MINI_MODEL` |

2026-12-17에 [단가](https://aistudio.google.com/docs/pricing)와 [종료 일정](https://aistudio.google.com/docs/deprecations)을 확인했다(셋 다 종료일 공지 없음). 출력 단가에는 생각 토큰이 들어간다. 변수에 `gemini-`로 시작하지 않는 값이 있으면 무시하고 기본 모델을 쓴다.

- **교차 검토가 약해진다**: 초안과 감사가 모델은 달라도 같은 회사라 같은 실수를 함께 놓칠 수 있다.
- **실험은 섞지 않는다**: 106곳 본실험은 처음부터 끝까지 한 백엔드로만 돌린다. 섞으면 결과 차이가 모델 때문인지 알 수 없다.
- **무료 등급은 쓰지 않는다**: [약관](https://aistudio.google.com/docs/terms)(2026-03-23 시행)에 따르면 무료 등급의 입력과 답은 Google 제품 개선에 쓰이고 사람이 읽을 수도 있다. 민감·기밀 정보는 넣지 말라고 한다. 유료 등급은 제품 개선에 쓰지 않지만 남용 감시용으로 일정 기간 기록한다.

## 5. 장애 대응

| 증상 | 조치 |
|---|---|
| 새 분석이 실패함 | 목록 아래 '분석 실패'의 사유를 본다. 저장된 결과의 승인·수정은 LLM 없이 된다 |
| 목록이 비어 있음 | 모두 처리했으면 결정 이력에 있다. 아니면 `data/demo_cache/`에 파일이 있는지 확인한다 |
| `저장된 분석을 열지 못했습니다` | 파일이 현재 스키마와 다르다. 4절 '번들에 회사 추가·갱신'으로 다시 만든다 |
| 배포 URL 장애 | 로컬 `streamlit run`으로 보여 준다 |

## 6. 녹화 (사람)

- [x] 시연 영상 각본과 가편집본(3분 27초, 실제 결과와 자동 분석 장면 포함)을 만들었다. 영상 파일은 저장소에 올리지 않는다
- [ ] 최종본을 유튜브에 올리고 링크를 README 3장 '발표' 줄과 #34에 남긴다
