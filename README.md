# cost-analysis-ontology

Google Cloud 청구 비용을 온톨로지(BigQuery 표·그래프 + Knowledge Catalog)로 정리하고, ADK 에이전트가 **검증된 쿼리 결과만 근거로** 답하게 하는 저장소.

- LLM은 SQL·GQL을 쓰지 않고 계산하지 않는다. 숫자는 BigQuery Conversational Analytics 데이터 에이전트의 검증된 쿼리에서만 나온다.
- 답의 근거 줄(검증된 쿼리·파라미터)은 코드가 붙이고, 결과 행에 없는 숫자가 있으면 답을 결과 표로 바꾼다.
- 고객 데이터·키·`.env`는 커밋하지 않는다. 문서의 프로젝트 ID는 `<PROJECT_ID>`로 쓴다.

| 폴더 | 내용 |
|---|---|
| `ontology/` | BQ 스키마·그래프(`bq/`), 용어집 SSOT(`kc/`), 데이터 에이전트 검증된 쿼리(`data_agent/`), 월 적재 스크립트. 사용법: [ontology/README.md](ontology/README.md) |
| `agent/cost_ontology_agent/` | ADK 에이전트(오케스트레이터 + 하위 4). 관리형 Dataplex MCP + `DataAgentToolset`만 사용. Agent Engine에 소스 기반 배포 |
| `eval/` | 골든셋 회귀 평가 `run_eval.py --config L5`(골든·결과는 BQ에만), 문항 템플릿 `cq.jsonl` |

## 브랜치·PR 흐름

```
개인 브랜치(dong, 팀원 각자) ──PR──▶ development ──PR(최종, development 검증 후)──▶ main
```

- `main`·`development`는 직접 push 금지(브랜치 보호, PR만). force push 금지.
- 작업은 개인 브랜치에서: `git switch -c <이름> origin/development` → 커밋 → `git push -u origin <이름>` → `development`로 PR.
- PR 전에 `git fetch; git rebase origin/development`로 최신화한다.
- `development → main` PR은 development에서 평가(`eval/run_eval.py --config L5`)와 배포 확인이 끝난 뒤에만 연다.
