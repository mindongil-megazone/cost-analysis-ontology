# 비용 온톨로지 (재구축, D27)

에이전트는 SQL을 쓰지 않는다. 숫자는 **데이터 에이전트(BigQuery Conversational Analytics)의 검증된 쿼리**로만 계산하고, 용어·데이터 위치는 KC에서 찾는다.

## 파일

| 파일 | 형식 | 하는 일 |
|---|---|---|
| `bq/tables.sql` | SQL | 데이터셋 `cost_ontology_raw`(원천)·`cost_ontology`(에이전트용), 원천 표 `billing_cost`, 뷰 `daily_cost`, 별칭 표 `customer_alias`, 뷰 `customer_name`. 표·열 설명은 KC가 자동 수집 |
| `bq/stage_schema.json` | JSON | 청구 CSV 11열 스키마(적재용 임시 표) |
| `bq/load_billing.sql` | SQL | 임시 표 → `billing_cost`. 같은 고객·청구월은 지우고 다시 넣음 |
| `load_billing.ps1` | PowerShell (bq CLI 2줄) | CSV 1개 적재 |
| `data_agent/cost_agent.json` | JSON | 데이터 에이전트 정의: 지시문, 용어, **검증된 쿼리 8개**(파라미터 SQL) |
| `data_agent/apply.py` | Python (REST 1회) | `cost_agent.json`을 GCP에 생성/갱신. gcloud·Terraform에 데이터 에이전트 명령이 없어서 남긴 사설 코드 |
| `data_agent/ask.py` | Python | 자연어 질문 → 근거 종류(matched/generated/none)·파라미터·응답 시간 확인 |

## 1. 처음 만들 때 / 구조를 바꿀 때

```powershell
cmd /c "bq --project_id=<PROJECT_ID> --location=asia-northeast3 query --use_legacy_sql=false < ontology\bq\tables.sql"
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
.\.venv\Scripts\python ontology\data_agent\apply.py --project <PROJECT_ID>
.\.venv\Scripts\python ontology\data_agent\ask.py --project <PROJECT_ID> "<고객> 11월 서비스별 비용 top 10"
```

- 새 계산이 필요하면 `cost_agent.json`의 `exampleQueries`에 질문 예시와 파라미터 SQL을 추가 → PR 검토 → `apply.py`.
- 검증된 쿼리 밖 질문에는 "검증된 계산 없음"으로 답한다(지시문 2번).
