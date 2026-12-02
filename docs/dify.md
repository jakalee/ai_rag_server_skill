# Dify / 일반 REST 연동 가이드

Local RAG Hub 는 `/api/v1/search` 로 키워드/벡터/하이브리드 검색과 citation 을 제공한다. 외부 도구는 두 가지 방법으로 연결할 수 있다.

## 1. Dify "External Knowledge" 연동

Dify 의 External Knowledge API 형식(`POST {endpoint}/retrieval`)과 호환되는 어댑터를 `/api/v1/dify/retrieval` 에 둔다.

1. API 키 발급: `python -m local_rag_hub gen-key --scope read --name dify`  (읽기 범위면 충분하다. 값은 한 번만 출력된다.)
2. Dify > Knowledge > External Knowledge API 추가
   - API Endpoint: `http://<서버 주소>:8792/api/v1/dify`  (Dify 가 끝에 `/retrieval` 을 붙여 호출한다)
   - API Key: 위에서 만든 읽기 키 (`Authorization: Bearer ...` 로 전달된다)
3. External Knowledge 연결 시 `Knowledge ID` 에 **Collection 이름**(예: `default`)을 넣는다. 비우거나 `*` 이면 모든 Collection.
4. 요청/응답 예

```
POST /api/v1/dify/retrieval
{"knowledge_id": "default", "query": "권선계수", "retrieval_setting": {"top_k": 3, "score_threshold": 0.3}}

{"records": [{"content": "...", "score": 1.0, "title": "motor.md",
              "metadata": {"path": "D:/docs/motor.md", "description": "official / verified", "source": "manuals",
                           "verification_status": "verified", "trust_level": "official", "content_hash": "..."}}]}
```

- `score` 는 이번 결과 안에서 1등을 1.0 으로 정규화한 상대 점수다(Dify 의 score_threshold 와 비교하려면 이 점을 감안한다).
- 이 어댑터는 문서화된 형식에 맞춰 구현했으며 **자동 테스트로는 요청/응답 형식만 검증했고 실제 Dify 인스턴스와는 연결해 보지 않았다.**
- 서버가 Dify 와 다른 컴퓨터에 있으면 비-loopback 바인딩이 필요하다. 그 경우 admin 키를 먼저 만들고(`init`), 방화벽에서 필요한 상대에게만 포트를 열고,
  가능하면 HTTPS 리버스 프록시 뒤에 둔다. 서버 자체는 TLS 를 종료하지 않는다.

## 2. 일반 REST 연동

```
curl -s -H "Authorization: Bearer %LRH_API_KEY%" "http://127.0.0.1:8792/api/v1/search?q=winding&mode=hybrid&top_k=5"
```

- 응답의 `results[].citation` 에 출처(제목, 원본 위치, 섹션, 수집/수정 시각, 해시, 신뢰 수준, 검증 상태)가 들어 있다.
- 파이썬 예: `skills/local-rag-hub/scripts/lrh_client.py search "질문"` (표준 라이브러리만 사용).
- OpenAPI 명세: `GET /api/v1/openapi.json` (읽기 키 필요).

## 출처 검증과 사실 확인

`verification_status: verified` 는 "원본 위치/접근성/메타데이터/해시 검사 통과"를 뜻할 뿐, 내용이 사실임을 보증하지 않는다.
RAG 답변을 만들 때는 citation 을 함께 보여 주고 사용자가 원문을 확인할 수 있게 한다.
