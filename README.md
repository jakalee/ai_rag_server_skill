# Local RAG Hub

Windows 로컬 우선의 **범용 RAG 수집·관리 서버**입니다. 폴더, 웹사이트, WebDAV, FTP/SFTP, Google Drive, 메일(IMAP), SQL 을 읽어
색인하고, 키워드 / 벡터 / 하이브리드 검색과 **출처(citation)** 를 REST, MCP, 관리 웹 UI 로 제공합니다. 한국어 UI, UTF-8 기본,
기본 주소는 `http://127.0.0.1:8792` 입니다(loopback 전용).

> 이 프로젝트는 Claude Code 의 도움을 받아 작성되었습니다(AI 코딩 어시스턴트). 자동 테스트와 `artifacts/` 의 검증 기록으로 확인했지만,
> 독립적인 외부 보안 감사는 받지 않았습니다. 운영 전에 `artifacts/security_review.md` 의 한계를 읽어 주세요.

## 5분 설치

필요한 것: Windows 10/11, Python 3.11 이상. (관리자 권한 불필요, 전역 설정 변경 없음)

```bat
scripts\install.cmd            :: .venv 생성, 의존성 설치, .env 생성, 데이터 폴더/DB/API 키 파일 생성
scripts\start.cmd              :: 백그라운드 시작
scripts\health_check.cmd       :: 상태 확인
```

로컬 폴더는 설치 단계에서 미리 지정할 필요가 없습니다. 로그인 후 **자료 연결 → + 새 자료 연결 → 윈도우 탐색기에서 폴더 선택**을 누르면 선택 경로와 읽기 허용 목록이 함께 저장됩니다.
자세한 항목 설명은 [한국어 사용자 매뉴얼](docs/USER_GUIDE.ko.md)과 관리 화면의 **도움말 / 매뉴얼** 메뉴를 참고하세요.

브라우저에서 `http://127.0.0.1:8792/admin`을 엽니다. 관리자 계정이 아직 없을 때의 최초 로그인은 다음과 같습니다.

```text
아이디: admin
비밀번호: admin
```

최초 로그인은 실제 로컬 PC(loopback)에서만 허용되며, 즉시 12자 이상의 새 비밀번호를 설정해야 합니다. 변경이 끝나기 전에는 관리 화면과 API에 접근할 수 없고, 기본 비밀번호는 DB에 저장되지 않으며 변경 직후 영구 비활성화됩니다.
중지는 `scripts\stop.cmd`, 자동 시작은 `scripts\register_task.ps1` 이 작업 스케줄러 XML만 만들어 줍니다(`-Register`를 줄 때만 등록).

선택 기능(큰 패키지)은 필요할 때만 설치합니다: `scripts\install.ps1 -WithOptional` 또는 `.venv\Scripts\pip install pypdf`.
설치하지 않은 기능은 **Settings 탭에 "미활성 + 필요한 패키지"로 정확히 표시**되고, 있는 척하지 않습니다.

직접 실행하려면: `python -m local_rag_hub init` → `python -m local_rag_hub serve` (`--check` 로 설정만 검증).

## 관리 UI

`/ui/` 의 어두운 반응형 콘솔. 탭: **대시보드**, **Sources**(생성/수정/연결 테스트/미리보기/출처 검증/지금 색인), **Collections**,
**Jobs**(단계별 이벤트와 로그 폴링, 필터, 취소, 실패 문서 재시도), **Search Lab**(keyword/similarity/hybrid, citation, 신뢰·검증 필터),
**Schedules**(cron 또는 interval), **Notifications**(Webhook/Email/Telegram, dry-run 테스트), **Credentials**(쓰기 전용),
**Settings**(설정, 기능 사용 가능 여부, API 키, 로그 내보내기), **도움말 / 매뉴얼**(입력항목, 신뢰 수준, 엄격 모드, 게시자, 삭제 정책 설명).

UI 는 빌드 단계가 없는 정적 HTML/CSS/JS 이고, 비신뢰 내용은 `textContent` 로만 삽입하며, CSP 로 인라인 스크립트/스타일과 외부 리소스를 막습니다.
API 키는 브라우저 탭 세션(sessionStorage)에만 두고, 비밀 입력란은 저장 후 비우며 값을 다시 보여주지 않습니다.

## 동작 방식

`discover → fetch → parse → normalize → provenance → hash/dedupe → chunk → index`.
SQLite 에 메타데이터와 작업 상태를 두고, 내용 해시로 증분 처리(신규/수정/변경 없음/삭제)를 합니다. 모든 청크에 `source_id`, 원본 위치, 제목,
페이지/섹션, 수집·수정 시각, 내용 해시, 신뢰 수준, 검증 상태를 저장하고, 검색 결과에는 항상 citation 이 붙습니다.

- 검색: `keyword`(FTS5 trigram + BM25, 한국어 2글자 단어는 LIKE 보조), `similarity`(벡터), `hybrid`(RRF, 기본값).
- 임베딩: 모델 다운로드가 필요 없는 결정적 해시 임베딩(기본). `sentence-transformers` 는 선택 백엔드. 벡터 저장은 SQLite(기본) 또는 Chroma(선택).
- 파일 형식: txt, md, html, json, csv, xml, docx, pptx, xlsx, hwpx 는 표준 라이브러리로 처리. pdf 는 `pypdf`, hwp 는 `olefile` 이 있을 때만(실험적).
- 삭제 정책: 기본은 원본에서 사라진 문서를 색인에서 제거하되, 탐색 결과가 0건이면 보호를 위해 삭제하지 않습니다. `keep` 으로 보존도 가능합니다.

## 커넥터

공통 계약: `test_connection`, `preview`, `iter_documents`. 비밀값은 `config` 에 넣을 수 없고 `credential_id` 참조만 허용됩니다.

| 종류 | 설명 | 핵심 설정 / 주의 |
|---|---|---|
| `local_folder` | Windows/UNC/SMB 폴더(서버를 실행한 Windows 계정 권한) | 관리 화면의 Windows 탐색기에서 선택하면 경로와 읽기 허용 목록을 함께 저장. `..` 경로와 밖으로 나가는 링크 차단, include/exclude, 크기 제한 |
| `public_web` | URL/sitemap 수집 | same-domain, 깊이/페이지 제한, 속도 제한, robots 정책(`respect`/`ignore`), 사설망 주소(SSRF) 차단, TLS 검증 기본 |
| `authenticated_web` | Playwright 영구 프로필 | 비밀번호를 저장하지 않음. 사용자가 열린 브라우저에서 직접 로그인 → "로그인 완료 표시". Playwright 미설치 시 capability 상태로 표시 |
| `webdav` | PROPFIND 목록/읽기 | TLS 검증 기본(`verify_tls:false` 는 `allow_insecure_tls` 필요), Basic/Bearer 자격증명 |
| `ftp` | SFTP / FTPS / FTP | 평문 FTP 는 경고, 자격증명과 함께 쓰려면 `allow_plain_ftp`. SFTP 는 paramiko 와 호스트 키 지문/known_hosts 필수 |
| `google_drive` | Drive API v3 어댑터 | 자격증명에 OAuth 토큰 JSON(토큰 갱신 지원). 자격증명이 없어도 설정/검증 UI는 정상이고 `not_configured` 로 답함 |
| `email` | IMAP(읽기 전용) | subject/from/body 필터 필수(없으면 수집 차단), 날짜 범위, 첨부 형식 제한, 실행 파일 형식 항상 차단 |
| `sql` | 읽기 전용 SELECT 또는 table/view | DSN 은 CredentialStore 에만 저장, 파괴적 쿼리/다중 문장 거부, SQLite 는 읽기 전용으로 열림(PostgreSQL/ODBC 는 선택 드라이버) |

## 출처 검증 (사실 확인이 아닙니다)

신뢰 수준: `official / approved / general / reference / blocked`. 검증 정책: `off / basic / strict / internal / corroborated`.
상태: `verified / partial / unverified / failed / private`. strict 정책에서 검증 실패 문서를 제외하도록 설정할 수 있습니다.

**출처 검증**은 원본 위치(URL/경로), 게시자·작성자, 날짜, 내용 해시, HTTP 접근성, TLS, 복제본 여부 같은 **출처 정보**를 점검합니다.
**내용의 절대적 사실 확인이 아닙니다.** verified 문서도 틀리거나 오래되었을 수 있으니, 중요한 판단은 citation 의 원문 위치에서 직접 확인하세요.
(`private` 는 사내/비공개 출처라 공개적으로 검증할 수 없다는 뜻입니다.)

## 작업, 스케줄, 로그

작업 상태 `queued / running / succeeded / partial / failed / cancelled`, 단계별 이벤트와 통계(discovered/new/updated/unchanged/deleted/failed/chunks),
폴링 로그 API(`events?since_id=`), 취소 플래그, 실패 문서 재시도. 같은 소스의 작업은 동시에 실행되지 않습니다.
스케줄은 cron 5필드 또는 interval(최소 1분, 예 `30m`)이며 결정적 `tick` 으로 구동됩니다(APScheduler 불필요).
로그는 비밀값이 마스킹되어 저장되고, 보존일/최대 행/최대 크기 정책과 JSON/TXT 내보내기를 제공합니다.

## 알림

Webhook(JSON, HTTPS 권장, Bearer/사용자 헤더/HMAC 서명), Email(SMTP), Telegram(Bot API, 일반 텍스트로만 전송). 트리거:
succeeded / partial / failed / auth_expired / disk_low / source_changed / verification_failed / recovered.
같은 오류는 쿨다운 동안 묶이고(묶인 건수 `grouped_count` 전달), 복구되면 복구 알림을 보내며, 시간당 한도와 지수 백오프 재시도가 있습니다.
payload 에는 상태와 건수만 들어가며 비밀값, 문서 원문, 메일 내용은 포함되지 않습니다. 테스트는 UI/API 의 dry-run 으로 실제 전송 없이 확인할 수 있습니다.

## 보안

- 기본 바인딩은 loopback. 비-loopback 은 admin API 키가 없으면 **시작을 거부**합니다. Host 헤더 검증(DNS rebinding 방지), 인증 실패 반복 시 429.
- API 키는 SHA-256 해시만 DB 에 저장하고 `read`/`admin` 범위를 구분합니다(`/health`, `/ready` 만 인증 없음).
- 자격증명은 Windows DPAPI(현재 사용자)로 암호화해 `data\credentials.dpapi.json` 에 보관하고 DB 에는 `credential_id` 만 둡니다. API/UI 는 값을 다시 돌려주지 않습니다(쓰기 전용).
- API 응답과 로그는 password/token/cookie/authorization/연결 문자열을 마스킹합니다.
- 보안 헤더(CSP, nosniff, frame deny, no-store), 정적 UI 의 `innerHTML` 미사용.
- `.env`, `data/`, `logs/`, `secrets/`, DB 는 `.gitignore` 로 제외됩니다. 한계와 점검 결과는 `artifacts/security_review.md`.

## 백업과 복원

백업: 서버를 중지(`scripts\stop.cmd`)한 뒤 `data\` 폴더 전체(`hub.sqlite3`, `chroma\`, `credentials.dpapi.json`, `profiles\`, `secrets\`)를 복사합니다.
`credentials.dpapi.json` 은 **같은 Windows 사용자 계정**에서만 복호화됩니다(다른 PC/계정으로 옮기면 자격증명을 다시 등록해야 합니다).
복원: 서버를 중지하고 `data\` 를 되돌린 뒤 `scripts\start.cmd`. 색인은 원본에서 다시 만들 수 있으므로 `hub.sqlite3` 를 잃어도 소스를 다시 등록하고 색인하면 복구됩니다.
`.env` 와 API 키 파일은 안전한 곳에 따로 보관하세요.

## Claude / Hermes / Dify 연동

- **Claude / Hermes 에이전트 스킬**: `skills/local-rag-hub/` (SKILL.md, references, scripts). 설치는 `scripts\install_skill.ps1 -Target <스킬 폴더>` 로
  미리보기 후 `-Apply`. 기존 파일은 덮어쓰지 않습니다.
- **MCP**: 명령 `.venv\Scripts\python.exe -m local_rag_hub.mcp_server`, 환경변수 `LRH_URL`, `LRH_API_KEY`. 도구 `search`, `list_sources`, `get_job`(읽기 키),
  `run_index`, `verify_source`(admin 키 필요). `mcp` 선택 패키지가 필요합니다.
- **Dify / 일반 REST**: `docs/dify.md` (`/api/v1/dify/retrieval` 어댑터와 `curl` 예). 어댑터는 문서화된 형식으로 구현했고 실제 Dify 와는 연결해 보지 않았습니다.
- REST 명세: `GET /api/v1/openapi.json` (읽기 키 필요), 요약은 `skills/local-rag-hub/references/api.md`.

## 개발과 테스트

```bat
.venv\Scripts\python.exe -m pytest        :: 전체 테스트
.venv\Scripts\python.exe tools\tdd.py red <slice> <pytest 인자>   :: TDD 증거 기록 (artifacts\tdd_red.txt / tdd_green.txt)
```

구조: `src/local_rag_hub`(서버), `ui`(정적 UI), `skills`, `scripts`, `tests`, `artifacts`(검증 기록).
검증 결과 요약은 `artifacts/test_summary.txt`, `artifacts/verification.json`.

## 라이선스

자체 코드는 MIT(`LICENSE`). 의존성과 상표 안내는 `THIRD_PARTY_NOTICES.md`. 예제 설정과 테스트 데이터는 일반적인 가상 값만 사용합니다.
