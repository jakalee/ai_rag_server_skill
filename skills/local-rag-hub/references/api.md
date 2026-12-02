# REST API 요약 (`/api/v1`)

인증: `Authorization: Bearer <LRH_API_KEY>` 또는 `X-API-Key`. `/health`, `/ready` 만 인증이 필요 없다.
범위: `read`(조회/검색), `admin`(쓰기/실행/자격증명/키/로그). 인증 실패가 짧은 시간에 반복되면 429.

| 메서드 | 경로 | 범위 | 설명 |
|---|---|---|---|
| GET | /health, /ready | 없음 | 상태, 준비 여부(needs_setup) |
| GET | /whoami | read | 현재 키의 이름/범위 |
| GET | /status | read | 소스/문서/청크 수, 작업 통계, 디스크 여유, 최근 작업 |
| GET | /capabilities | read | 커넥터/파서/백엔드 사용 가능 여부와 필요한 선택 패키지 |
| GET | /settings | read | 서버 설정(비밀 없음) |
| GET/POST | /sources | read/admin | 목록/생성 |
| GET/PATCH/PUT/DELETE | /sources/{id} | read/admin | 조회/수정/삭제 |
| POST | /sources/{id}/test | admin | 연결 테스트 |
| POST | /sources/{id}/preview | admin | 수집 대상 미리보기 `{"limit":20}` |
| POST | /sources/{id}/verify | admin | 출처 검증 드라이런(색인하지 않음) `{"limit":5}` |
| POST | /sources/{id}/index | admin | 색인 작업 시작(202) |
| GET/POST | /sources/{id}/login-status, /login/start, /login/complete | read/admin | authenticated_web 로그인 흐름 |
| POST | /index | admin | `{"source_id": null}` = 모든 활성 소스 |
| GET | /jobs, /jobs/{id} | read | 목록(`status`, `source_id`), 상세 |
| GET | /jobs/{id}/events?since_id=&level=&stage= | read | 단계별 이벤트(폴링) |
| GET | /jobs/{id}/failed | read | 실패한 문서 |
| POST | /jobs/{id}/cancel, /retry | admin | 취소 / 실패 문서 재시도 |
| GET/POST | /search | read | `q`, `mode`, `top_k`, `collection`, `source_id`, `min_trust`, `verification`, `exclude_failed` |
| GET/POST | /collections, DELETE /collections/{name} | read/admin | |
| GET/POST/PATCH/DELETE | /schedules | read/admin | cron 5필드 또는 interval(30m, 6h, 1d) |
| GET/POST/PATCH/DELETE | /channels, POST /channels/{id}/test | read/admin | 알림 채널, 테스트(`dry_run`) |
| GET/POST/PUT/DELETE | /credentials | admin | 쓰기 전용: 값은 다시 읽을 수 없다 |
| GET/POST/DELETE | /keys | admin | API 키 발급은 한 번만 값을 보여준다 |
| GET | /logs, /logs/export?fmt=json\|txt | admin | 마스킹된 로그 |
| POST | /dify/retrieval | read | Dify External Knowledge 호환 어댑터 |

## 검색 예

```
GET /api/v1/search?q=권선계수&mode=hybrid&top_k=5
{
  "query": "...", "mode": "hybrid", "count": 1,
  "results": [{
    "chunk_id": 12, "score": 0.0327, "scores": {"rrf": 0.0327, "keyword_rank": 1, "similarity_rank": 2, "similarity": 0.41},
    "text": "...",
    "citation": {"source_id": "src_...", "source_name": "manuals", "title": "...", "location": "D:/docs/a.md",
                 "page_section": "Intro", "collected_at": 1790000000.0, "modified_at": 1789000000.0,
                 "content_hash": "sha256...", "trust_level": "approved", "verification_status": "verified"}
  }]
}
```

오류 형식: `{"error": "..."}`. 422 검증 실패, 404 없음, 409 사용 중인 자격증명, 501 선택 의존성 미설치(`requires` 포함), 502 커넥터 오류.
