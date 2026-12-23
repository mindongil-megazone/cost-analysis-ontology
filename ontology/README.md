# 비용 온톨로지 (재구축, D27)

에이전트는 SQL·GQL을 쓰지 않는다. 숫자는 **데이터 에이전트(BigQuery Conversational Analytics)의 검증된 쿼리(SQL·GQL)**로만 계산하고, 용어·데이터 위치·승인된 쿼리는 KC에서 찾는다.

```
(Alias)-[ALIAS_OF]->(Customer)-[OWNS]->(Project)-[INCURRED {invoice_month, usage, cost}]->(Sku)-[BELONGS_TO]->(Service)
```

그래프 `cost_ontology.cost_graph`(BigQuery Graph)의 노드·엣지는 `daily_cost` 위의 뷰라서 적재하면 바로 반영된다. 그래프·노드·엣지·뷰는 KC가 자동 수집한다(엔트리 타입 `bigquery-graph`·`bigquery-graph-node`·`bigquery-graph-edge`).

## 파일

| 파일 | 형식 | 하는 일 |
|---|---|---|
| `bq/tables.sql` | SQL | 데이터셋 `cost_ontology_raw`(원천)·`cost_ontology`(에이전트용), 원천 표 `billing_cost`, 뷰 `daily_cost`, 별칭 표 `customer_alias`, 뷰 `customer_name`. 표·열 설명은 KC가 자동 수집 |
| `bq/stage_schema.json` | JSON | 청구 CSV 11열 스키마(적재용 임시 표) |
| `bq/graph.sql` | SQL | 그래프 노드·엣지 뷰 `g_*` + `CREATE OR REPLACE PROPERTY GRAPH cost_ontology.cost_graph`. 적재 때마다 자동 실행 |
| `bq/load_billing.sql` | SQL | 임시 표 → `billing_cost`. 같은 고객·청구월은 지우고 다시 넣음 |
| `load_billing.ps1` | PowerShell (bq CLI 3줄) | CSV 1개 적재 → `billing_cost` 교체 → `graph.sql` 재실행 |
| `kc/glossary.json` | JSON | **용어집 SSOT**: KC 용어집 `cost-ontology`(분류 4·용어 16·동의어·열 연결). 데이터 에이전트 용어도 여기서 읽음 |
| `kc/sync_glossary.py` | Python (gcloud + REST) | `glossary.json` → KC 용어집·분류·용어 upsert + 용어↔BQ 열 `definition` 링크(gcloud에 링크 명령이 없어 REST). JSON에서 지운 항목은 KC에서 자동 삭제 안 함 |
| `data_agent/cost_agent.json` | JSON | 데이터 에이전트 정의: 지시문, **검증된 쿼리 29개**(파라미터 SQL 26 + 그래프 GQL 3) |
| `data_agent/apply.py` | Python (REST 1회) | `cost_agent.json` + `kc/glossary.json`(용어)을 GCP에 생성/갱신. gcloud·Terraform에 데이터 에이전트 명령이 없어서 남긴 사설 코드 |
| `data_agent/sync_kc.py` | Python (REST) | 검증된 쿼리 → KC 엔트리 그룹 `cost-ontology-queries`(엔트리 타입·aspect `verified-query`: 질문·언어·쿼리·파라미터·출처). 에이전트가 KC 자연어 검색으로 승인된 계산을 찾게 함 |
| `data_agent/ask.py` | Python | 자연어 질문 → 근거 종류(matched/generated/none)·파라미터·응답 시간 확인 |

## 1. 처음 만들 때 / 구조를 바꿀 때

```powershell
$env:PYTHONUTF8='1'   # 없으면 bq가 표준 입력을 cp949로 읽어 SQL의 한글이 깨진다
cmd /c "bq --project_id=<PROJECT_ID> --location=asia-northeast3 query --use_legacy_sql=false < ontology\bq\tables.sql"
cmd /c "bq --project_id=<PROJECT_ID> --location=asia-northeast3 query --use_legacy_sql=false < ontology\bq\graph.sql"
```

## 2. 월 청구 CSV 적재 (재실행 안전)

```powershell
.\ontology\load_billing.ps1 -Csv "<CSV 경로>" -Customer "<고객 키>" -Project <PROJECT_ID>
```

고객 별칭 추가(한글 이름 등):

```powershell
bq --location=asia-northeast3 query --use_legacy_sql=false "INSERT cost_ontology.customer_alias VALUES ('<별칭>', '<고객 키>')"
```

## 3. 데이터 에이전트 반영·확인

```powershell
.\.venv\Scripts\python ontology\kc\sync_glossary.py --project <PROJECT_ID>
.\.venv\Scripts\python ontology\data_agent\apply.py --project <PROJECT_ID>
.\.venv\Scripts\python ontology\data_agent\sync_kc.py --project <PROJECT_ID>
.\.venv\Scripts\python ontology\data_agent\ask.py --project <PROJECT_ID> "<고객> 11월 서비스별 비용 top 10"
```

- 새 계산이 필요하면 `cost_agent.json`의 `exampleQueries`에 질문 예시와 파라미터 SQL을 추가 → PR 검토 → `apply.py` + `sync_kc.py`. 그래프 경로 질문(어느 프로젝트·SKU에서 나왔나)은 `GRAPH ... MATCH` 형식으로 쓴다.
- 검증된 쿼리 밖 질문에는 "검증된 계산 없음"으로 답한다(지시문 2번).
- 용어를 바꾸면 `kc/glossary.json`만 고치고 `sync_glossary.py` + `apply.py`.
- KC 자연어 검색은 기본이 조직 전체라 다른 프로젝트 용어집도 나온다. 에이전트·MCP `search_entries`는 반드시 `scopeType=PROJECT`, `scopeId=<PROJECT_ID>`로 호출한다(ADK 에이전트는 `before_tool_callback`으로 강제).

## 4. 에이전트 (교체 가능 계층: `agent/cost_ontology_agent/agent.py`)

ADK + gemini-3.8-flash(global). 오케스트레이터가 질문 유형에 맞는 하위 에이전트 하나로 넘긴다: `cost_search`(비용 검색), `customer_strategy`(고객 맞춤 전략), `architecture_analysis`(GCP 아키텍처 분석), `finops_governance`(FinOps·보안 거버넌스). 하위 에이전트는 공식 도구 2가지만 쓴다.

| 도구 | 출처 | 용도 |
|---|---|---|
| `search_entries`·`lookup_entry` | 관리형 Dataplex MCP(`https://dataplex.googleapis.com/mcp`, 읽기 전용만) | 검증된 쿼리 엔트리·용어·OKF 업무 규칙 찾기, OKF 본문·기준값 읽기 |
| `ask_data_agent` | ADK `DataAgentToolset`(Conversational Analytics) | 검증된 쿼리 실행 → 결과 행 |

사설 코드는 콜백 3개와 청구월 조회 1개다.
- `pin_scope`(도구 호출 전): KC 검색 범위를 이 프로젝트로, 데이터 에이전트를 `DATA_AGENT_ID`(기본 `cost-ontology`)로 고정한다. 본문 읽기(`lookup_entry`)는 엔트리 그룹 `cost-ontology-okf`만 허용한다.
- `rows_only`(도구 호출 후): KC 결과는 이름·설명만 남기고 데모 엔트리 그룹(`account-brief-*`)은 뺀다. 데이터 에이전트 결과는 `{status, verified_query, params, headers, rows}`만 남긴다. 검증된 쿼리가 매칭되지 않으면 `NO_VERIFIED_QUERY`이고, client 모드에서 "(내부용)" 쿼리면 `NOT_ALLOWED`. OK 결과는 이번 질문의 근거로 모아 둔다. OKF 본문 조회는 본문·기준값만 남기고, client 모드에서는 `internal_only`가 False인 문서만, 그중 번호 목록(판정 조건·섹션 순서)의 항목과 거기에 나온 기준값만 준다(번호 목록이 없으면 `NO_CONTENT`). client의 KC 검색 결과에서는 "(내부용)" 엔트리와 OKF 문서의 설명을 뺀다.
- `cite`(모델 응답 후): 최종 답에 근거 줄(검증된 쿼리·파라미터)을 코드가 붙인다. 답의 숫자(1000 이상·소수·만/억 단위)가 결과 행·검증 쿼리 문장·읽은 OKF 문서(같은 값과 ×100 %만)에 없으면 답 전체를 결과 표로 바꾼다. 근거가 없으면 "검증된 계산 없음". client 모드에서는 내부 항목(점수·가설·미팅 질문 등)을 언급한 문장을 답에서 뺀다.
- `months`: 적재된 청구월 목록(고객 이름 없음)을 BQ에서 10분 캐시로 읽어 프롬프트에 넣는다("지난달"·"최신" 해석용).

```powershell
cd agent; $env:GOOGLE_CLOUD_PROJECT='<PROJECT_ID>'
..\.venv\Scripts\python -m cost_ontology_agent.agent      # 콜백 자체 검사(demo ok)
adk web                                                    # 로컬 대화 시험
cd ..; $env:BQ_PROJECT='<PROJECT_ID>'; .\.venv\Scripts\python eval\run_eval.py --config L5 # 골든셋 회귀 평가(골든·결과는 BQ account_brief_eval)
.\.venv\Scripts\python eval\run_eval.py --selftest          # 숫자 추출·근거율 계산 자체 검사
```

배포는 소스 기반(`adk deploy agent_engine`)으로 한다. 피클 방식은 실행 환경 자격 증명이 함께 저장된다.
- 근거율(②)은 답의 숫자가 도구 결과 행·질문·지시문에 주입한 청구월 목록에 있는 비율이다.
- `agent/cost_ontology_agent/.env`(커밋 안 함): `ONTOLOGY_PROJECT`, `GOOGLE_CLOUD_LOCATION=asia-northeast3`, `GOOGLE_CLOUD_SERVICE_ACCOUNT`, `GOOGLE_GENAI_USE_VERTEXAI=1`, `AGENT_MODEL`, `MODEL_LOCATION=global`
- 실행 서비스 계정 권한: `dataplex.catalogViewer`, `mcp.toolUser`, `geminidataanalytics.dataAgentUser`, `bigquery.jobUser`(프로젝트), `cost_ontology`·`cost_ontology_raw` 데이터셋 READER
- 최초 생성: `cd agent; adk deploy agent_engine --project <PROJECT_ID> --region asia-northeast3 --display_name cost-ontology-agent cost_ontology_agent`
- 갱신(같은 엔진): 위 명령에 `--agent_engine_id <ENGINE_ID>` 추가
