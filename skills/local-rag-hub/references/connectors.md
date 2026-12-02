# 커넥터별 소스 설정

공통 필드: `name`, `type`, `enabled`, `collection`, `endpoint`, `credential_id`, `include[]`, `exclude[]`, `file_types[]`,
`schedule{kind,expr}`, `provenance{trust_level, verification_policy, publisher, allowed_publishers[], exclude_failed, deletion_policy}`, `config{}`.
`config` 에는 비밀값 키(password, token, api_key, dsn, cookie, authorization ...)를 넣을 수 없다.

## local_folder
`endpoint` = 폴더 경로(Windows/UNC/SMB, 서버를 실행한 Windows 계정의 권한으로 읽음). 서버 설정 `LRH_ALLOWED_ROOTS` 안에서만 동작하고,
`..` 경로와 허용 경로를 벗어나는 심볼릭 링크는 거부/건너뛴다. `config.max_file_size`(바이트).

## public_web
`endpoint` = 시작 URL 또는 sitemap.xml. `config`: `sitemap`(bool), `same_domain`(기본 true), `max_depth`(2), `max_pages`(50),
`rate_limit_per_sec`(1.0), `robots_policy`(`respect`|`ignore`), `verify_tls`(true), `allow_private_hosts`(false: 사설망/loopback 차단).

## authenticated_web
`endpoint` = 로그인 후 시작 URL, `config.login_url`. Playwright 영구 프로필을 쓰며 **사용자가 브라우저에서 직접 로그인**한다.
순서: `POST /sources/{id}/login/start` → 사용자가 로그인 → `POST /sources/{id}/login/complete`. 비밀번호는 저장하지 않는다.
Playwright 미설치 시 501 과 함께 필요한 패키지를 알려 준다.

## webdav
`endpoint` = https WebDAV 주소. 자격증명: `{"username","password"}` JSON 또는 토큰. TLS 검증이 기본.

## ftp (SFTP / FTPS / FTP)
`endpoint` = `sftp://host/path`, `ftps://host/path`, `ftp://host/path`. SFTP 는 `config.host_key_fingerprint`(SHA256:...) 또는
`config.known_hosts_path` 가 필요하고 paramiko 선택 의존성이 필요하다. 평문 FTP 는 경고가 표시되며 자격증명과 함께 쓰려면 `allow_plain_ftp:true`.

## google_drive
`config.folder_id` 또는 `config.query`. 자격증명에 OAuth 토큰 JSON(`access_token`, 선택적으로 `refresh_token`, `client_id`, `client_secret`).
자격증명이 없으면 연결 테스트는 `not_configured` 로 답하며 UI 설정/검증은 정상 동작한다.

## email (IMAP)
`endpoint` = IMAP 호스트. 자격증명 `{"username","password"}`. **필터 필수**: `config.filters.subject|from|body`(키워드 목록).
선택: `folder`, `since`/`before`(YYYY-MM-DD), `attachment_types`(예: ["pdf","docx"]; 실행 파일 형식은 항상 차단), `max_messages`.
메일은 읽기 전용(readonly)으로 열린다.

## sql
자격증명에 DSN(`sqlite:///C:/path/db.sqlite3`, PostgreSQL/ODBC 는 psycopg/pyodbc 선택 의존성). `config.query`(단일 SELECT) 또는 `config.table`,
`id_column`, `text_columns[]`, `title_column`, `modified_column`, `max_rows`. INSERT/UPDATE/DELETE/DDL/PRAGMA/다중 문장은 거부된다.
