# 데모 런북 (#34): 녹화·실시간 1건·배포·장애 대응

화면 캡처는 2026-12-02에 `main`(#140 머지 후) 코드로 로컬 Streamlit을 띄워 헤드리스 Chrome으로 찍었다.
자동 검증(AppTest): 캐시 17개(실기업 15 + Mock A·B) 모두 렌더 예외 0이고 승인·재조사 버튼이 잠긴다. Mock A·B 실행 모드는 전 안건 승인 후 결재 요약까지 확인했다.

| 모드 | 필요한 것 | 용도 |
|---|---|---|
| 실행 (Mock 그래프) | 없음 (LLM·SEC·DB 없이 돈다) | 녹화 시나리오 1~5 |
| 데모 캐시 (읽기 전용) | `data/demo_cache/*.json.gz`(커밋됨) | 실기업 15곳 결과 시연, 장애 시 대체 |

## 1. 준비 (녹화 PC)

```bash
uv pip install -e ".[ui]"
rm -rf data/runtime/memory          # 선례·교훈 메모리 초기화 (A사 → B사 흐름을 처음부터)
uv run streamlit run app/streamlit_app.py
```

- 실행 모드의 선례·교훈은 `data/runtime/memory/`에 쌓인다. 같은 A사를 두 번 돌리면 첫 실행의 교훈이 반영돼 화면이 달라지므로(예: Synthesis 경고가 사라짐) 녹화 직전마다 지운다.
- 브라우저 창은 1440×900 이상으로 둔다. 사이드바 '실행 모드'는 기본이 '실행 (Mock 그래프)'이다.

## 2. 녹화 시나리오 1~5 (기획서 p.8, `scripts/run_demo.py`와 같은 흐름)

| # | 클릭 순서 | 말할 포인트 | 예상 화면 |
|---|---|---|---|
| 1 | 사이드바 'A사 (AlphaTech Corp)' → **주총 분석 시작** | 사전 Tier(Block 5)로 Tier 1 → 2 → 3 순서로 정렬. Planner 가설·탐색 예산이 안건마다 다르고 Tier 3(외부감사인)은 탐색을 생략한다 | ![A사 검토](demo/01_acorp_review.png) |
| 2 | Tier 1 안건 2(Say-on-Pay) 펼친 상태로 'Planner 가설' 줄의 **재탐색 1회**와 요약 | Auditor가 근거 부족(각주 누락)을 잡아 Block 6·7을 다시 돌렸고, 각주 FN-COMP-4(일회성 보상)를 찾아 판정을 '찬성+관여'로 고쳤다. 원문 위치 링크와 쪽수를 사람이 직접 확인한다 | 같은 화면 왼쪽 열 |
| 3 | 상단 노란 상자 **[Block 11 Synthesis SYN-COMP-CHAIR-02]** | 보수안의 관여 플래그와 보수위원장 선임 안건을 같이 본다(주총 단위 모순 점검 → Block 9 재검증) | 같은 화면 상단 |
| 4 | 안건 2 오른쪽 '추가 조사 지시'에 `작년 반대 사유가 해소되었는지 확인` 입력 → **해당 안건만 재조사** | 사람이 지시한 안건만 Block 6부터 다시 돈다. 다른 안건 카드는 그대로다 | 같은 목록, 안건 2만 바뀜 |
| 5a | 안건마다 '승인 사유'(5자 이상) 입력 → **이 안건 승인 저장**. Tier 2·3은 접힌 카드를 펼쳐서 같은 작업 | 사유 없이는 버튼이 잠긴다(사유 없는 선례 미확정). 저장한 안건은 `승인 저장됨(FOR)` 배지와 `승인 저장 n/4건`으로 보인다 | ![승인 배지](demo/02_acorp_saved_badge.png) |
| 5b | 4건 모두 저장 | Block 13 결재 요약(대행사 가상 권고 차이·원문 위치·N-PX 사후 비교)과 투표 지시 CSV. **CSV는 대행사 플랫폼 업로드용 파일일 뿐 투표를 제출하지 않는다** | ![결재 요약](demo/03_acorp_deliverable.png) |
| 5c | 사이드바 'B사 (BetaSemi Inc — 후속 기업)' → **주총 분석 시작** | A사에서 확정한 선례(PREC-2026-ACRP-…)를 B사 초안이 인용하고, 보수안 반대 ↔ 보수위원장 찬성 모순을 Synthesis가 잡는다 | ![B사](demo/04_bcorp_precedent.png) |

이어서 실기업 결과(캐시 모드):

| 클릭 | 말할 포인트 | 화면 |
|---|---|---|
| 사이드바 '데모 캐시' → `real_TSLA` | SCT에서 CEO Total을 못 읽고 XBRL과 대조가 안 돼 품질 게이트가 실패했고, 보수 안건이 무조건 Tier 1·판단 보류로 올라갔다. 숫자를 지어내지 않고 사람에게 넘긴다 | ![TSLA](demo/05_cache_tsla.png) |
| `real_LLY` | 2026-03-31 DFAN14A 1건이 있어 위임장 경쟁 규칙(L1-CONTEST-01)으로 전 안건 Tier 1. **실제 경쟁인지(반대 캠페인 등)는 원문을 확인하라고 말한다** | 10건 모두 Tier 1 |
| `real_MSFT` | 이상 신호가 없으면 이사·보수 안건은 Tier 3, 주주제안 6건은 Tier 2 카드(30초 검토) | Tier 1 없음 |

말할 때 주의:
- `real_AMZN`·`real_MRVL`·`real_MU`는 **실제 LLM 결과**(2026-12-16 실행, 화면 안내 줄에는 UTC라 2026-12-15로 보인다)이고 나머지 실기업 12곳은 Mock LLM 결과(2026-12-02)다. 화면 위 안내 줄의 `real-offline-real-llm`·`real-offline-mock-llm`로 구분한다. 두 묶음의 Tier·찬반을 섞어 성능처럼 말하지 않는다.
- 나머지 12곳 캐시의 요약·논거 문장은 **Mock LLM 템플릿**이라 "+0.0% 급증" 같은 어색한 문장이 있다. Tier·인용 ID·원문 위치 중심으로 설명한다.
- 위 12곳의 13F 비중은 `미확인(13F 보유 행 미연결 — 0bps로 계산)`으로 나온다. 표본 CSV에는 비중이 있지만 그래프 입력(13F 행)을 연결하지 않아 유형×보유 비중 상향은 이 캐시에서 돌지 않았다.

## 3. 실시간 1건 시연 (오프라인 캐시 경로 우선)

EDGAR 캐시(`data/cache/edgar/`, `data/cache/batch/`)가 있는 PC에서만 된다(둘 다 gitignore). 네트워크·LLM 키가 필요 없고 1~2초 걸린다.

```bash
head -1 data/targets/pilot_15_2026.csv > outputs/one.csv
grep ',AAPL,' data/targets/pilot_15_2026.csv >> outputs/one.csv
SEC_USER_AGENT="KIC Prototype offline@kic-proto.invalid" PYTHONIOENCODING=utf-8 \
  uv run python scripts/run_real_15.py --targets outputs/one.csv \
  --out-dir outputs/live1 --demo-cache outputs/live1/demo
KIC_DEMO_CACHE_DIR=outputs/live1/demo uv run streamlit run app/streamlit_app.py   # 방금 결과를 캐시 모드로
```

예상 출력: `| AAPL | Y | T1×2 T2×1 T3×9 | pass |`, `outputs/live1/`에 결재 요약 MD·투표 지시 CSV.
온라인 수집(`scripts/run_real_meeting.py --ticker AAPL`)은 SEC 접속과 연락처가 든 `SEC_USER_AGENT`가 필요해 사람이 직접 돌린다.

## 4. 배포 (Streamlit Community Cloud)

저장소만으로 돈다: `app/requirements.txt`(검증한 버전 고정)와 커밋된 캐시 번들 `data/demo_cache/`(17개, 2.4MB)를 쓴다.
`KIC_DEMO_CACHE_DIR`가 없고 `data/cache/demo/`가 비어 있으면 화면이 번들을 읽으므로 환경 변수를 설정하지 않아도 된다.

사람이 할 일 (계정·권한이 필요해 에이전트가 못 함):
- [ ] 이 PR 머지 후 `main` 기준으로 배포
- [ ] share.streamlit.io에 GitHub로 로그인하고 `Witch-of-Laplace` 조직 저장소 접근을 허용한다 (조직 소유자 승인이 필요할 수 있음)
- [ ] Create app → 저장소 `Witch-of-Laplace/KIC-AI-Agent-Prototype`, 브랜치 `main`, Main file `app/streamlit_app.py`, Advanced settings에서 Python 3.12
- [ ] Secrets는 비워 둔다. `DATABASE_URL`·API 키를 넣으면 Postgres·실 LLM 경로를 타므로 넣지 않는다
- [ ] 배포 후 확인: 캐시 모드에 17개가 보이고 `real_TSLA`가 열린다 / 실행 모드에서 A사 '주총 분석 시작'이 된다
- [ ] 앱 공개 범위(공개 또는 심사위원 초대)를 정하고 URL을 #34 코멘트에 남긴다

배포본 주의: 실행 모드 메모리(`data/runtime/memory/`)는 앱 프로세스 하나를 모든 방문자가 같이 쓰고 재시작하면 지워진다. 녹화는 로컬에서 한다.

캐시 번들 갱신 (스키마·추출이 바뀐 뒤). 첫 줄은 Mock LLM이라 그대로 묶으면 실제 LLM 결과 3곳(AMZN·MRVL·MU)도 Mock으로 덮어쓴다. 그래서 3곳을 지우고 묶는다. 화면이 먼저 읽는 `data/cache/demo/` 대신 `data/cache/demo_build/`에서 만든다:

```bash
SEC_USER_AGENT="KIC Prototype offline@kic-proto.invalid" uv run python scripts/run_real_15.py --demo-cache data/cache/demo_build
uv run python app/demo_cache.py --out-dir data/cache/demo_build acorp bcorp  # Mock A·B 샘플
rm -f data/cache/demo_build/real_{AMZN,MRVL,MU}.json  # 실제 LLM 결과 3곳은 번들에 있는 것을 유지
uv run python app/demo_cache.py --bundle-from data/cache/demo_build  # data/demo_cache/*.json.gz 갱신 (gzip mtime=0, 같은 입력이면 같은 바이트)
```

스키마가 바뀌어 남겨 둔 3곳을 화면이 읽지 못하면 `--llm real --tickers <티커>`로 한 곳씩 다시 만든다(실제 LLM 호출이 생기므로 먼저 상의한다).

## 4-1. 운영 실행 (Docker, #189)

시연판(Streamlit Cloud)은 위 4절 그대로 DB 없이 돈다. 실제 시즌에 담당자 여러 명이 같이 쓰는 운영판은 Docker로 앱과 Postgres(pgvector)를 함께 띄운다.

1. `.env`(커밋 금지)에 아래 변수를 넣는다. 값은 팀 비밀 보관처에서 받는다.

| 변수 | 필수 | 뜻 |
|---|---|---|
| `POSTGRES_PASSWORD` | 예 | DB 비밀번호. 앱의 `DATABASE_URL`에 그대로 들어가므로 `@ : / # % ?` 없이 만든다 (예: `openssl rand -hex 24`) |
| `POSTGRES_USER`, `POSTGRES_DB` | 아니오 | 기본 `kic` |
| `KIC_REVIEWERS` | 권장 | 승인 담당자 목록, 쉼표 구분 (#183). 역할은 `이름:approver`(승인자)·`author`(작성자)·`viewer`(열람자), 없으면 승인자 (#190) |
| `KIC_DUAL_APPROVAL` | 운영 권장 | `1`이면 Tier 1 안건은 작성자와 다른 승인자가 2차 승인해야 선례로 확정 (#190) |
| `KIC_NOTIFY_WEBHOOK` / `KIC_NOTIFY_EMAIL_TO`·`KIC_SMTP_*` | 선택 | 대기열 분석 뒤 승인 대기 알림(https 웹훅·메일) (#190) |
| `SEC_USER_AGENT` | 온라인 수집 시 | SEC가 요구하는 "이름 연락처" 문자열. '캐시만 사용'이면 없어도 된다 |
| `KIC_APP_LLM` | 아니오 | 기본 `mock`(토큰 0). `real`이면 실제 LLM을 쓰고 LLM 키 변수도 넣어야 한다 |

2. 실행 (Docker Compose 2.24 이상): `docker compose up --build -d` → http://localhost:8501
3. 상태 확인: `docker compose ps`에서 `app`이 `healthy`(Streamlit `/_stcore/health`), `db`가 `healthy`
4. 저장 위치: 선례·교훈·감사 로그·실행 기록·체크포인트는 Postgres 볼륨 `pgdata`, EDGAR 캐시는 볼륨 `edgar`. 앱을 다시 띄워도 작업함·이어서 승인이 그대로 남는다
5. 백업: `docker compose exec -T db pg_dump -U "${POSTGRES_USER:-kic}" "${POSTGRES_DB:-kic}" > backup_$(date +%F).sql`
6. 종료: `docker compose down` (볼륨은 남는다. `-v`를 붙이면 DB까지 지워지므로 쓰지 않는다)

새 주총 공시 자동 수집 (#186): 13F 최신 분기 보유 회사마다 SEC 공시 목록을 조회해 새 DEF 14A를 대기열(`proxy_queue.json`, runtime 폴더)에 넣는다. 이미 넣은 접수번호는 건너뛴다. 13F 캐시가 먼저 있어야 한다(`ingest kic`).

```bash
# 처음 한 번 + 분기마다 (13F 공시 뒤): KIC 13F·N-PX를 받아 CUSIP→CIK 연결 (볼륨 /data/runtime/kic에 남는다)
docker compose exec -T app python -m kic_proxy_agent.ingest kic
# 하루 한 번 (예: 매일 07:00, 서버 crontab). 보유 640여 곳 조회에 1~2분 (SEC 초당 10건 제한)
0 7 * * * cd /srv/kic && docker compose exec -T app python -m kic_proxy_agent.ingest queue --since "$(date -d '-60 days' +\%F)"
# 로컬 시험: 비중 상위 20곳만
SEC_USER_AGENT="이름 이메일" uv run python -m kic_proxy_agent.ingest queue --since 2026-01-01 --top 20
```

로그인(OIDC)을 켜려면 `.streamlit/secrets.toml`에 `[auth]`를 넣고 이미지에 Authlib을 추가한다 (#183, 기본은 꺼짐).

## 5. 장애 시 캐시 모드 전환

| 증상 | 조치 |
|---|---|
| 실행 모드에서 예외·멈춤 | 사이드바 '데모 캐시 (읽기 전용·LLM 없음)' → `acorp`·`bcorp`(Mock 결과)·`real_*`로 같은 카드를 보여 준다. 승인 버튼은 잠겨 있다고 말한다 |
| 캐시 목록이 비어 있음 | `KIC_DEMO_CACHE_DIR`가 빈 폴더를 가리키는지 확인한다. 지우면 `data/cache/demo/` → `data/demo_cache/` 순으로 찾는다. 사이드바 '읽는 폴더'로 확인 |
| `캐시를 읽지 못했습니다` | 캐시가 현재 스키마와 다르다. 위 '캐시 번들 갱신'으로 다시 만든다 |
| 배포 URL 장애 | 로컬 `streamlit run`으로 녹화본을 재생하거나 이 문서의 캡처를 쓴다 |

## 6. 녹화 (사람)

- [ ] 1절 준비 후 2절 순서로 5~7분 녹화 (Win+G 또는 OBS, 1440×900 이상)
- [ ] 마지막에 캐시 모드 TSLA·LLY 30초
- [ ] 결재 요약 MD·CSV 다운로드 파일을 함께 보관하고, 영상·파일 위치를 #34에 남긴다
