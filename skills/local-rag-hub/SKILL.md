---
name: local-rag-hub
description: Use the local RAG hub (Local RAG Hub, REST + MCP, default http://127.0.0.1:8792) to register knowledge sources (folders, websites, WebDAV, FTP/SFTP, Google Drive, IMAP mail, SQL), start indexing jobs, check job status, and search the knowledge base with keyword, similarity or hybrid RAG search that returns citations with provenance and verification status. Trigger on requests such as "내 문서/폴더/사이트를 학습시켜줘", "지식베이스에서 찾아줘", "출처와 함께 답해줘", "색인 작업 상태 알려줘", "RAG 서버 상태 확인".
---

# Local RAG Hub 사용 스킬

로컬(Windows 우선)에서 도는 범용 RAG 수집·검색 서버를 Hermes/Claude 에이전트가 안전하게 쓰기 위한 지침이다.
서버는 사용자가 직접 띄운다(기본 `127.0.0.1:8792`). 이 스킬은 서버 설치/시작 안내, REST 호출, MCP 연결 방법을 담는다.

## 0. 먼저 지킬 보안 규칙 (항상)

- API 키는 환경변수 `LRH_API_KEY` 로만 쓴다. 키, 비밀번호, 토큰, 쿠키, DSN 을 대화·로그·파일에 출력하거나 저장하지 않는다.
- 자격증명(비밀번호/토큰/DSN)은 사용자가 관리 UI의 **Credentials** 탭에서 직접 입력한다. 에이전트가 값을 받아 대신 등록하지 않는다.
  소스에는 `credential_id` 참조만 넣는다. `config` 에 password/token/dsn 같은 키를 넣으면 서버가 거부한다.
- 읽기 키(`read`)로는 검색/조회만 한다. 소스 생성·수정, 색인 실행, 출처 검증 실행은 `admin` 키가 필요하다.
  admin 키가 없으면 사용자에게 요청하고 임의로 우회하지 않는다.
- 이메일 소스는 subject/from/body 필터 없이는 수집되지 않는다. 필터 없이 전체 수집을 시도하지 않는다.
- 비-loopback 주소로 서버를 열라는 요청은 admin 키 설정을 먼저 확인한다(서버가 키 없이는 시작을 거부한다).
- 검색 결과 원문을 외부 서비스로 보내거나, 알림 payload 에 문서 내용을 넣지 않는다.

## 1. 설치

1. 저장소 폴더에서 `scripts\install.cmd` 를 실행한다(Python 3.11+ 필요, 가상환경 `.venv` 생성, 의존성 설치, `init`).
2. `init` 이 `data\secrets\admin_api_key.txt`, `read_api_key.txt` 를 만든다. 키 값은 화면에 출력되지 않는다.
3. 허용할 로컬 폴더를 `.env` 의 `LRH_ALLOWED_ROOTS` 에 지정한다(비어 있으면 local_folder 소스는 막힌다).
4. 에이전트에 이 스킬을 설치하려면 `scripts\install_skill.ps1 -Target <스킬 폴더>` 로 **미리보기**를 확인하고 `-Apply` 를 붙여 복사한다.
   기존 파일은 절대 덮어쓰지 않는다.

## 2. 서버 시작과 health 확인

- 시작: `scripts\start.cmd` (백그라운드) 또는 `.venv\Scripts\python.exe -m local_rag_hub serve`
- health: `GET http://127.0.0.1:8792/health` 는 인증 없이 `{"status":"ok"}` 를 돌려준다. `scripts\health_check.cmd` 도 같은 일을 한다.
- 준비 상태: `GET /ready` → `needs_setup: true` 면 아직 API 키가 없다(`init` 필요).
- 중지: `scripts\stop.cmd`
- 이 스킬의 클라이언트: `python scripts/lrh_client.py health` (표준 라이브러리만 사용, 설치 불필요)

환경변수: `LRH_URL`(기본 `http://127.0.0.1:8792`), `LRH_API_KEY`.

## 3. 소스(source) 등록 흐름

1. `python scripts/lrh_client.py sources` 로 현재 소스를 본다.
2. 새 소스는 admin 키로 `add-source`(또는 UI의 Sources 탭)로 만든다. 종류별 설정은 `references/connectors.md`.
3. 등록 직후 **연결 테스트**와 **미리보기**로 무엇이 수집될지 확인하고, 경고(warnings)가 있으면 사용자에게 알린다.
4. `python scripts/lrh_client.py verify <source_id>` 로 출처 검증을 시험한다(색인하지 않는 드라이런, admin).
5. `python scripts/lrh_client.py index <source_id>` 로 색인한다(admin). 모든 활성 소스는 `index --all`.

신뢰 수준(trust_level): official / approved / general / reference / blocked.
검증 정책(verification_policy): off / basic / strict / internal / corroborated.

## 4. 작업(job) 상태 조회

- `python scripts/lrh_client.py job <job_id> --events` : 상태(queued/running/succeeded/partial/failed/cancelled), 통계
  (discovered/new/updated/unchanged/deleted/failed/chunks), 단계별 이벤트(discover→fetch→parse→normalize→provenance→hash→chunk→index).
- `partial` 이면 실패한 문서 목록을 확인하고(`/jobs/{id}/failed`) 사용자에게 원인을 요약한다. 재시도는 admin 이 `/jobs/{id}/retry`.
- 장시간 작업은 2~5초 간격 폴링(`events?since_id=`)으로 확인한다. 취소는 admin 이 `/jobs/{id}/cancel`.

## 5. 검색과 citation

- `python scripts/lrh_client.py search "질문" --mode hybrid --top-k 5`
- 모드: `keyword`(FTS5/BM25), `similarity`(벡터), `hybrid`(RRF, 기본). 필터: `--collection`, `--min-trust`.
- 모든 결과에는 `citation` 이 있다: `source_name`, `title`, `location`(원본 URL/경로), `page_section`, `collected_at`, `modified_at`,
  `content_hash`, `trust_level`, `verification_status`.
- 답변할 때는 반드시 citation 을 함께 제시한다(제목, 원본 위치, 수정일). 검색 결과에 없는 내용은 지어내지 않는다.

### 출처 검증과 사실 확인은 다르다

`verification_status` 의 verified 는 "원본 위치·접근성·메타데이터·해시 등 **출처 검사를 통과**했다"는 뜻이다.
**내용이 사실이라는 보증이 아니다.** 상태: verified / partial / unverified / failed / private(사내·비공개 출처).
중요한 판단에는 원문을 직접 확인하고, partial/unverified/private 결과는 그 상태를 답변에 밝힌다.

## 6. MCP 로 쓰기

MCP 클라이언트 설정에 명령 `.venv\Scripts\python.exe -m local_rag_hub.mcp_server` 와 환경변수 `LRH_URL`, `LRH_API_KEY` 를 지정한다.
도구: `search`, `list_sources`, `get_job`(읽기 키 가능), `run_index`, `verify_source`(admin 키 필요).

## 7. 자주 하는 실수

- 허용 경로(`LRH_ALLOWED_ROOTS`) 밖의 폴더를 등록 → 거부된다. 사용자에게 허용 경로 추가를 안내한다.
- `authenticated_web` 은 비밀번호를 저장하지 않는다. 사용자가 열린 브라우저에서 직접 로그인한 뒤 "로그인 완료 표시"를 누른다.
- 선택 의존성(pypdf, paramiko, playwright, olefile)이 없으면 해당 기능은 `Settings` 탭에 "미활성"으로 표시된다. 있는 척하지 않는다.
- 포트는 기본 8792 이다. 다른 로컬 서비스의 포트와 섞지 않는다.

자세한 내용: `references/api.md`, `references/security.md`, `references/connectors.md`.
