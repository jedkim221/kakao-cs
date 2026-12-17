# 카카오톡 CS 챗봇 시스템

## 개요

쇼핑몰 고객 응대 자동화를 위한 카카오톡 CS 챗봇.
로컬 LLM(Ollama)과 벡터 DB(ChromaDB)를 활용한 RAG 기반 시스템.

- 처리 문의 유형: 주문 상태 조회, 상품 문의, 정책/FAQ 안내
- 환경: Mac M5 32GB, 로컬 실행

---

## 전체 아키텍처

```
카카오톡 사용자
      ↓ 메시지
카카오 i 오픈빌더
      ↓ webhook (HTTP POST)
FastAPI 서버 (로컬 or 내부망)
      ↓
LangChain ReAct Agent (user_key별 1개, LRU 캐시)
   ├─ RAG Tool → ChromaDB (상품 문의 / 정책 FAQ)
   ├─ DB Tool  → SQLite orders.db (주문 조회)
   └─ LLM      → Ollama (응답 생성)
```

**핵심 흐름:**
1. 사용자가 카카오톡 채널에 메시지 전송
2. 카카오 i 오픈빌더가 FastAPI webhook으로 전달
3. LangChain Agent가 의도 파악 후 적절한 Tool 선택
4. Ollama LLM이 검색 결과 기반으로 자연스러운 답변 생성
5. FastAPI가 카카오 오픈빌더 응답 포맷으로 반환

**LLM 모델:** `exaone3.5:7.8b` (한국어 특화, LG AI Research) — `app/agent.py`의 `LLM_MODEL`
**대안 모델:** `Qwen2.5 7B` (코드에서 `LLM_MODEL` 변경 시)

---

## 데이터 구성 및 RAG 파이프라인

### CS 데이터 구조

```
data/
├── faq/
│   ├── policy.md        # 환불/교환 정책, 운영시간 등
│   └── shipping.md      # 배송 안내, 지연 처리 등
└── products/
    └── {상품명}.md      # 상품별 사이즈, 소재, 재고 안내
```

### RAG 파이프라인

```
Markdown 문서
    ↓ 청크 분할 (RecursiveCharacterTextSplitter)
    ↓ 임베딩 생성 (nomic-embed-text via Ollama)
ChromaDB 저장
    ↓ 사용자 질문 → 임베딩 → 유사도 검색 (top-k 3)
LangChain에 컨텍스트로 전달
```

- **임베딩 모델:** `nomic-embed-text` (Ollama, 로컬 실행)
- **청크 크기:** 500자, 오버랩 50자 (`len` 기준, 토큰 아님)
- **구분자:** `\n\n`, `\n`, `Q:`, `A:` — FAQ의 Q&A 경계에서 우선 분리
- **저장 위치:** 프로젝트 루트의 `chroma_db/`, 컬렉션 `cs_knowledge`

---

## 주문 DB 연동 및 LangChain Agent

### 주문 DB 스키마

SQLite (`orders.db`, 프로젝트 루트). 정의는 `app/database.py`.

```
orders: id, user_key, product_name, status, tracking_number, created_at
```

샘플 데이터(`seed_sample_orders`): `ORD-001`, `ORD-002` (`kakao_user_1`), `ORD-003` (`kakao_user_2`)

### LangChain Tool 구성

```
Agent (ReAct 방식, create_react_agent)
├── search_faq        → ChromaDB RAG 검색
├── get_order_status  → 주문번호로 단건 조회 (본인 주문만)
├── get_my_orders     → 최근 주문 목록 조회 (최대 5건, 본인 주문만)
└── escalate          → 상담원 연결 안내 (예정, 미구현)
```

- `create_agent(user_key)`가 주문 Tool을 `user_key`로 감싼 클로저(`*_authed`)를 만들어, LLM이 다른 사용자의 주문을 조회할 수 없음
- LLM이 `order_id = "ORD-001"` 같은 형태로 넘겨도 `_extract_order_id`가 주문번호만 추출
- 대화 맥락 유지: `ConversationBufferWindowMemory` (최근 5턴)
- 상담원 연결(`escalate`)은 아직 없음. 지금은 Agent가 일반 답변으로 처리

---

## FastAPI 서버 및 카카오 오픈빌더 연동

### 프로젝트 구조

```
app/
├── main.py              # FastAPI 앱, /webhook · /health 엔드포인트
├── agent.py             # LangChain ReAct Agent 생성 (create_agent)
├── schemas.py           # 카카오 요청 Pydantic 모델
├── database.py          # SQLite 주문 DB (init/seed/조회)
├── ingest.py            # 문서 → ChromaDB 임베딩 스크립트
└── tools/
    ├── rag_tool.py      # search_faq
    └── order_tool.py    # get_order_status, get_my_orders
data/                    # FAQ, 상품 문서 (프로젝트 루트)
tests/                   # pytest (conftest.py가 orders.db 준비)
start.sh                 # Ollama 확인 → DB/벡터스토어 초기화 → uvicorn 실행
Dockerfile               # python:3.11-slim 기반 API 서버 이미지
.github/workflows/ci.yml # GitHub Actions: 테스트 + Docker 빌드 + 취약점·EOL 검사
scripts/eol_check.py     # EOL / 라이브러리 노후화 검사 (CI eol-check job)
```

### Webhook 엔드포인트

`app/main.py` (요약):

```python
_agent_cache: LRUCache = LRUCache(maxsize=500)  # user_key → AgentExecutor

@app.post("/webhook")
async def kakao_webhook(request: KakaoRequest, authorization: str = Header(default="")):
    kakao_secret = os.getenv("KAKAO_SECRET", "")
    if kakao_secret and authorization != kakao_secret:
        raise HTTPException(status_code=403, detail="Unauthorized")
    user_key = request.userRequest.user.id
    utterance = request.userRequest.utterance

    if user_key not in _agent_cache:
        _agent_cache[user_key] = create_agent(user_key=user_key)

    agent = _agent_cache[user_key]
    try:
        result = agent.invoke({"input": utterance})
        answer = result.get("output", "죄송합니다, 잠시 후 다시 시도해주세요.")
    except Exception:
        logger.exception("Agent failed for user %s", user_key)
        _agent_cache.pop(user_key, None)
        answer = "죄송합니다, 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해주세요."

    return {
        "version": "2.0",
        "template": {
            "outputs": [{"simpleText": {"text": answer}}]
        }
    }
```

- **인증:** 환경변수 `KAKAO_SECRET`이 있으면 `Authorization` 헤더 값이 정확히 같아야 함 (다르면 403). 없으면 인증 생략
- **세션:** 사용자별 Agent(대화 메모리 포함)를 메모리 LRU 캐시(500명)에 보관. 오류가 나면 해당 사용자 캐시 삭제
- **단일 워커 전용:** 캐시가 프로세스 메모리에 있으므로 멀티 워커에서는 외부 세션 저장소가 필요
- **헬스체크:** `GET /health` → `{"status": "ok"}`

### 배포 구성

- 개발: FastAPI 로컬 실행 + `ngrok`으로 외부 노출 → 오픈빌더 webhook 등록
- 프로덕션: 내부망 서버 or 클라우드로 이전

---

## 실행 방법

### 1. 요구 사항

- Python **3.11 권장** (`pyproject.toml`의 `requires-python`, CI·Docker도 3.11)
- [Ollama](https://ollama.com) (macOS 앱 기준: `start.sh`가 `/Applications/Ollama.app`에서 실행)

### 2. 가상환경 및 의존성

```bash
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Ollama 모델 pull

```bash
ollama pull exaone3.5:7.8b      # LLM
ollama pull nomic-embed-text    # 임베딩
```

### 4. 환경변수

```bash
cp .env.example .env
```

| 변수 | 설명 |
|---|---|
| `KAKAO_SECRET` | 설정하면 webhook의 `Authorization` 헤더를 이 값과 비교. 비우면 인증 안 함 |
| `DEBUG` | `1`/`true`면 Agent의 추론 과정(verbose) 출력 |

> 앱은 `.env`를 자동으로 읽지 않음. 실행 전에 셸에 불러오기: `set -a; source .env; set +a`

### 5. 주문 DB · chroma_db 생성

Ollama가 켜진 상태에서 프로젝트 루트에서 실행:

```bash
# 주문 DB (orders.db) + 샘플 주문
python -c "from app.database import init_db, seed_sample_orders; init_db(); seed_sample_orders()"

# data/*.md → chroma_db/ 임베딩
python -m app.ingest
```

- `python -m app.ingest`를 다시 실행하면 같은 문서가 컬렉션에 중복 추가됨. 문서를 고친 뒤 다시 만들려면 `rm -rf chroma_db` 후 실행
- `start.sh`도 두 작업을 하지만, `chroma_db/` 폴더가 없으면 오류로 멈춤. 처음에는 위 명령으로 만들어 두기

### 6. 서버 실행

```bash
./start.sh
```

`start.sh`가 하는 일:
1. `.venv` 활성화
2. Ollama(`localhost:11434`)가 꺼져 있으면 실행
3. `orders.db`가 없으면 생성 + 샘플 주문 넣기
4. `chroma_db/`가 비어 있으면 `data/`를 임베딩
5. `uvicorn app.main:app --host 0.0.0.0 --port 8000`

확인:

```bash
curl http://localhost:8000/health
curl -X POST http://localhost:8000/webhook \
  -H "Content-Type: application/json" \
  -H "Authorization: $KAKAO_SECRET" \
  -d '{"userRequest": {"user": {"id": "kakao_user_1"}, "utterance": "ORD-001 배송 어디쯤이에요?"}}'
```

### 7. 테스트

Ollama가 필요한 테스트 5개에는 `@pytest.mark.ollama`가 붙어 있음 (`test_agent.py` 4개 전체, `test_ingest.py::test_create_vectorstore_and_search`).

**로컬 전체** (Ollama 실행 중 + 5단계 완료 상태):

```bash
pytest
```

**CI용** (Ollama 없이):

```bash
pytest -m "not ollama"
```

주문 Tool 테스트(`test_tools.py`)는 실제 `orders.db`를 읽음. `orders.db`가 없으면 `tests/conftest.py`가 테스트 시작 전에 `init_db()` + `seed_sample_orders()`로 만들어 줌.

### 8. Docker

```bash
docker build -t kakao-cs .
docker run -p 8000:8000 --env-file .env kakao-cs
```

- 이미지에는 `.venv`, `chroma_db`, `*.db`, `.env`가 들어가지 않음 (`.dockerignore`)
- 따라서 컨테이너 안에는 `orders.db`·`chroma_db`가 없음. 주문 조회·FAQ 검색까지 쓰려면 볼륨으로 넣어야 함:
  `-v "$PWD/orders.db:/app/orders.db" -v "$PWD/chroma_db:/app/chroma_db"`
- Ollama는 컨테이너 밖에서 돌아가므로, Docker Desktop(macOS)에서는 `-e OLLAMA_HOST=http://host.docker.internal:11434` 지정

### 9. CI (GitHub Actions)

`.github/workflows/ci.yml` — `main` push와 모든 pull request에서 실행 (`ubuntu-latest`)

1. Python 3.11 설치 + pip 캐시
2. `pip install -r requirements.txt`
3. `pytest -m "not ollama"` (러너에 Ollama가 없으므로 `ollama` 마커 테스트 5개 제외)
4. 테스트 통과 시 `docker build`로 이미지 빌드 확인

별도 job `dependency-audit`이 `pip-audit`으로 `requirements.txt`의 취약점(SCA)을 검사함. **보고만 하는 단계**라 취약점이 있어도 CI는 실패하지 않음. 결과는 실행 화면의 Summary 표와 artifact `pip-audit-result`(JSON)에서 확인.

로컬 실행: `pip install pip-audit && pip-audit -r requirements.txt` (Python 3.11 환경 권장, 하위 의존성까지 설치해 보고 검사하므로 1~2분 걸림)

별도 job `eol-check`가 `scripts/eol_check.py`로 ① CI·Dockerfile의 Python 버전 지원 종료일(endoflife.date, 종료 시 경고 / 6개월 이내 주의)과 ② `requirements.txt` 라이브러리의 PyPI 최신 대비 메이저 버전 뒤처짐을 검사해 Summary 표로 보여줌. 역시 보고 전용이라 CI는 실패하지 않음.

로컬 실행: `python scripts/eol_check.py` (설치 필요 없음)

---

## 기술 스택 요약

| 컴포넌트 | 기술 |
|---|---|
| LLM | Ollama + EXAONE 3.5 7.8B (`exaone3.5:7.8b`) |
| 임베딩 | Ollama + nomic-embed-text |
| 벡터 DB | ChromaDB |
| 주문 DB | SQLite |
| RAG/Agent | LangChain |
| API 서버 | FastAPI |
| 카카오 연동 | 카카오 i 오픈빌더 |
| 개발 터널 | ngrok |
