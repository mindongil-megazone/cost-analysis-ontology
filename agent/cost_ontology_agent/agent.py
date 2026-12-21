"""비용 온톨로지 에이전트 (ADK): 오케스트레이터 + 유형별 하위 에이전트 4개.

목적: 자연어 질문을 유형별 하위 에이전트로 보내고, 하위 에이전트는 공식 도구 2가지만 쓴다.
  - KC(관리형 Dataplex MCP, 읽기 전용): search_entries·lookup_context·lookup_entry_links·get_glossary
    → 검증된 쿼리 엔트리, 표·그래프 엔트리, 용어집을 자연어로 찾는다. 검색 범위는 이 프로젝트로 고정.
  - 데이터 에이전트(ADK DataAgentToolset.ask_data_agent): 검증된 SQL·GQL만 실행 → 결과 행.
에이전트는 SQL·GQL을 쓰지 않고, 숫자를 직접 계산하지 않는다(근거 = 결과 행 + 매칭된 검증 쿼리, D28).
입력: 사용자 질문(세션 state["mode"] = "client" | "internal"). 출력: 결과 표 + 근거.
환경변수: GOOGLE_CLOUD_PROJECT(필수), DATA_AGENT_ID(기본 cost-ontology), AGENT_MODEL(기본 gemini-3.8-flash),
          MODEL_LOCATION(기본 global), THINKING_LEVEL(기본 LOW), DEFAULT_MODE(기본 internal)
로컬 실행: agent/ 폴더에서 `adk web`, 회귀 평가는 eval/run_eval.py --config L5
"""
from __future__ import annotations

import json
import os
import time

import google.auth
import google.auth.transport.requests
from google.adk.agents import Agent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import Gemini
from google.adk.planners import BuiltInPlanner
from google.genai import types
from google.adk.tools.data_agent import DataAgentToolset
from google.adk.tools.data_agent.credentials import DataAgentCredentialsConfig
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
DATA_AGENT = f"projects/{PROJECT}/locations/global/dataAgents/{os.environ.get('DATA_AGENT_ID', 'cost-ontology')}"
DEFAULT_MODE = os.environ.get("DEFAULT_MODE", "internal")
LLM = Gemini(model=os.environ.get("AGENT_MODEL", "gemini-3.8-flash"),
             client_kwargs={"vertexai": True, "location": os.environ.get("MODEL_LOCATION", "global")})
# 오케스트레이션만 하므로 깊은 추론 불필요 → 응답 속도 우선(THINKING_LEVEL=MINIMAL|LOW|MEDIUM|HIGH)
PLANNER = BuiltInPlanner(thinking_config=types.ThinkingConfig(thinking_level=os.environ.get("THINKING_LEVEL", "LOW")))
KC_MCP = "https://dataplex.googleapis.com/mcp"
KC_TOOLS = ["search_entries", "lookup_context", "lookup_entry_links", "get_glossary"]

# ponytail: 실행 환경의 ADC(로컬=gcloud 사용자, Agent Engine=서비스 계정). 배포는 소스 기반(adk deploy)으로 해서 자격 증명이 피클에 들어가지 않게 한다.
_cred, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])


def _kc_headers(_ctx: ReadonlyContext) -> dict[str, str]:
    if not _cred.valid:
        _cred.refresh(google.auth.transport.requests.Request())
    return {"Authorization": f"Bearer {_cred.token}", "x-goog-user-project": PROJECT}


def mode_of(ctx) -> str:
    try:
        m = ctx.state.get("mode")
    except Exception:
        m = None
    return "client" if (m or DEFAULT_MODE) == "client" else "internal"


def pin_scope(tool, args, tool_context):
    """도구 인자 고정: KC는 이 프로젝트 안에서만 찾고, 데이터 에이전트는 cost-ontology만 부른다."""
    if tool.name in KC_TOOLS:
        args["projectId"] = PROJECT
    if tool.name == "search_entries":
        args.update(scopeType="PROJECT", scopeId=PROJECT)
        args.setdefault("pageSize", 8)
    if tool.name == "ask_data_agent":
        args["data_agent_name"] = DATA_AGENT
    return None


def rows_only(tool, args, tool_context, tool_response):
    """데이터 에이전트 응답에서 근거(매칭된 검증 쿼리·파라미터·결과 행)만 남긴다. 답 문장·생성 SQL은 버린다.
    KC 검색 결과는 이름·표시 이름·설명만 남긴다(응답 크기·토큰 절감)."""
    if not isinstance(tool_response, dict):
        return None
    if tool.name == "search_entries":
        return kc_brief(tool_response)
    if tool.name == "ask_data_agent":
        return evidence(tool_response, mode_of(tool_context))
    return None


DEMO_GROUPS = "/entryGroups/account-brief"   # ponytail: 데모 엔트리 그룹(고객 브리핑 본문 포함) 제외, 데모 정리 후 삭제


def kc_brief(resp: dict) -> dict | None:
    try:
        res = json.loads(resp["content"][0]["text"]).get("results", [])
    except Exception:
        return None   # 형식이 다르면 원본 그대로
    out = []
    for x in res:
        e = x.get("dataplexEntry", {})
        if DEMO_GROUPS in e.get("name", ""):
            continue
        s = e.get("entrySource", {})
        out.append({"entry": e.get("name", "").split("/locations/")[-1], "type": e.get("entryType", "").rsplit("/", 1)[-1],
                    "name": s.get("displayName", ""), "description": s.get("description", "")[:300]})
    return {"results": out}


def evidence(resp: dict, mode: str) -> dict:
    if resp.get("status") != "SUCCESS":
        return {"status": "ERROR", "detail": str(resp.get("error_details", ""))[:300]}
    matched, generated, data = None, False, None
    for m in resp.get("response", []):
        if not isinstance(m, dict):
            continue
        d = m.get("data") if isinstance(m.get("data"), dict) else {}
        if "matchedQuery" in d:
            mq = d["matchedQuery"]
            matched = {"verified_query": mq.get("exampleQuery", {}).get("naturalLanguageQuestion", ""),
                       "params": {p.get("name"): p.get("value") for p in mq.get("queryParameterValues", [])}}
        if "generatedSql" in d:
            generated = True
        if isinstance(m.get("Data Retrieved"), dict):
            data = m["Data Retrieved"]
    if not matched or data is None:
        return {"status": "NO_VERIFIED_QUERY", "note": "검증된 계산 없음" + (" (생성 SQL 거부)" if generated else "")}
    if mode == "client" and "내부용" in matched["verified_query"]:
        return {"status": "NOT_ALLOWED", "note": "고객용 모드에서는 고객 간 비교를 제공하지 않음"}
    return {"status": "OK", **matched, "headers": data.get("headers"), "rows": data.get("rows"), "summary": data.get("summary")}


def tools():
    return [
        McpToolset(connection_params=StreamableHTTPConnectionParams(url=KC_MCP, timeout=60),
                   tool_filter=KC_TOOLS, header_provider=_kc_headers),
        DataAgentToolset(tool_filter=["ask_data_agent"],
                         credentials_config=DataAgentCredentialsConfig(credentials=_cred)),
    ]


RULES = """규칙 (반드시 지킴)
1. 숫자는 ask_data_agent 결과의 rows에서만 가져온다. 합계·차이·비율·반올림·단위 변환 등 직접 계산을 하지 않는다. 필요한 값이 rows에 없으면 '검증된 계산 없음'이라고 답한다.
2. SQL·GQL을 쓰지 않는다. 계산이 필요하면 먼저 search_entries를 한 번(질문 핵심어 그대로) 불러 KC에서 검증된 쿼리 엔트리(type verified-query)와 용어집 용어를 찾는다.
   - 데이터 에이전트 이름은 자동으로 고정되니 찾지 않는다(ask_data_agent의 data_agent_name은 "cost-ontology"로 둔다). lookup_context·get_glossary는 표·열·용어의 뜻을 묻는 질문에만 쓴다.
   - 용어집 용어(예: GCE→Compute Engine, 청구월·사용일 기준)로 질문의 말을 데이터 값으로 바꾼다.
   - 맞는 검증된 쿼리 엔트리의 질문 문장에 고객·청구월(YYYY-MM)·서비스 등을 채워 ask_data_agent의 query로 보낸다. 고객 이름은 사용자가 쓴 그대로(별칭 가능) 넣는다.
   - status가 NO_VERIFIED_QUERY면 질문을 다른 엔트리 문장으로 한 번만 바꿔 다시 묻고, 그래도 없으면 '검증된 계산 없음'.
3. 청구월이 불확실하면('지난달', '최신', 연도 없는 N월) 먼저 '등록된 고객과 청구월 목록을 보여 줘'를 물어 실제 있는 청구월을 확인한다. 없는 월은 지어내지 말고 있는 최신 청구월을 안내한다.
4. 데이터에 없는 것(리전·라벨·크레딧 종류·통화·결제 계정·AWS 등 다른 클라우드·미래 예측)은 '데이터에 없음'이라고 답한다.
5. 답 형식(한국어, 간결한 마크다운):
   - 결과 행을 표로 그대로(최대 10행). 금액은 rows 값 그대로, 통화 단위·'약' 같은 어림 표현을 붙이지 않는다.
   - 마지막 줄: `근거: 검증된 쿼리 "<verified_query>" · 파라미터 <params> · 데이터 cost_ontology(청구월 기준)`
   - 해석·권고는 rows에 있는 숫자만 인용하고, 일반 Google Cloud 지식에 근거한 권고는 '일반 권고'라고 표시한다.
6. '조회해 보겠습니다'로 끝내지 말고 필요한 도구를 모두 부른 뒤 답을 완성한다."""

CLIENT = """
[고객용 모드] 고객에게 그대로 전달되는 답이다. 다른 고객사 이름, 내부 점수·가설·미팅 질문·영업 전략, 'Hyperbilling' 같은 내부 시스템 이름을 쓰지 않는다. 정중한 존댓말로 쓴다."""


def instruction_for(role: str):
    def _ins(ctx: ReadonlyContext) -> str:
        today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 9 * 3600))
        return (f"너는 Google Cloud 청구 비용 온톨로지의 '{role}' 담당 에이전트다. 오늘은 {today}(KST). "
                "데이터는 매달 수동 적재되어 청구월이 오늘보다 1~2달 늦다.\n\n"
                + ROLES[role] + "\n\n" + RULES + (CLIENT if mode_of(ctx) == "client" else ""))
    return _ins


ROLES = {
    "비용 검색": "고객의 월 총비용·전월 대비 증감, 서비스·프로젝트·SKU별 비용과 순위, 일별 추이·최대 비용일, 신규·급증 항목, 크레딧(음수 비용)을 검증된 쿼리로 조회해 답한다.",
    "고객 맞춤 전략": "고객의 비용 구조(서비스 비중 상위, 전월 대비 증가·신규·급증)를 검증된 쿼리로 먼저 조회하고, 그 숫자를 근거로 고객에게 맞는 Google Cloud 활용·지원 방향을 제안한다. 제안마다 '무엇을 / 왜(rows의 근거 숫자) / 어떤 제품으로' 순서로 짧게 쓴다.",
    "GCP 아키텍처 분석": "그래프 검증된 쿼리(고객 → 프로젝트 → SKU → 서비스 경로)와 프로젝트별·SKU별 쿼리로 고객이 어떤 프로젝트에서 어떤 서비스·SKU를 쓰는지 파악하고, 비용 관점에서 아키텍처 구성을 설명한다. SKU 이름에서 읽을 수 있는 사실(예: GPU, 스토리지 종류)만 말한다.",
    "FinOps·보안 거버넌스": "VM 약정(CUD) 비중, 크레딧·조정(음수 비용), 급증·신규 항목, 최대 비용일을 검증된 쿼리로 조회해 비용 이상 징후와 FinOps·거버넌스(약정·예산 알림·라벨링·권한 관리 등) 권고를 준다. 데이터에 없는 보안 설정은 추정하지 않는다.",
}
NAMES = {"비용 검색": "cost_search", "고객 맞춤 전략": "customer_strategy",
         "GCP 아키텍처 분석": "architecture_analysis", "FinOps·보안 거버넌스": "finops_governance"}

sub_agents = [Agent(name=NAMES[r], model=LLM, description=f"{r}: {ROLES[r][:80]}", instruction=instruction_for(r),
                    tools=tools(), before_tool_callback=pin_scope, after_tool_callback=rows_only, planner=PLANNER)
              for r in ROLES]

root_agent = Agent(
    name="cost_ontology_orchestrator",
    model=LLM,
    description="Google Cloud 청구 비용 온톨로지 오케스트레이터",
    instruction=("너는 오케스트레이터다. 직접 답하거나 계산하지 말고, 질문 유형에 맞는 하위 에이전트 하나로 넘긴다.\n"
                 "- cost_search: 금액·증감·순위·추이·신규·급증·크레딧 등 비용 조회\n"
                 "- customer_strategy: 고객 맞춤 제안·전략·지원 방향\n"
                 "- architecture_analysis: 어떤 프로젝트·서비스·SKU로 구성됐는지, 비용 경로·근거 경로\n"
                 "- finops_governance: 약정(CUD)·크레딧·이상 징후·FinOps·보안 거버넌스 권고\n"
                 "용어 정의만 묻는 질문은 cost_search로 넘긴다. 유형이 애매하면 cost_search."),
    sub_agents=sub_agents,
    planner=PLANNER,
)


def demo():
    r = {"status": "SUCCESS", "response": [
        {"data": {"matchedQuery": {"exampleQuery": {"naturalLanguageQuestion": "q (내부용)"},
                                   "queryParameterValues": [{"name": "month", "value": "2026-11"}]}}},
        {"Data Retrieved": {"headers": ["a"], "rows": [[1]], "summary": "s"}},
        {"text": {"parts": ["약 1원"], "textType": "FINAL_RESPONSE"}}]}
    e = evidence(r, "internal")
    assert e["status"] == "OK" and e["rows"] == [[1]] and e["params"] == {"month": "2026-11"} and "약" not in str(e), e
    assert evidence(r, "client")["status"] == "NOT_ALLOWED"
    assert evidence({"status": "SUCCESS", "response": [{"data": {"generatedSql": "x"}}]}, "internal")["status"] == "NO_VERIFIED_QUERY"
    a = {}
    pin_scope(type("T", (), {"name": "search_entries"}), a, None)
    assert a["scopeType"] == "PROJECT" and a["scopeId"] == PROJECT == a["projectId"]
    kc = {"content": [{"type": "text", "text": json.dumps({"results": [
        {"dataplexEntry": {"name": "projects/1/locations/x/entryGroups/cost-ontology-queries/entries/vq-1",
                           "entryType": "projects/1/locations/x/entryTypes/verified-query",
                           "entrySource": {"displayName": "q", "description": "d"}}},
        {"dataplexEntry": {"name": "projects/1/locations/x/entryGroups/account-brief-docs/entries/b"}}]})}]}
    assert kc_brief(kc) == {"results": [{"entry": "x/entryGroups/cost-ontology-queries/entries/vq-1",
                                         "type": "verified-query", "name": "q", "description": "d"}]}, kc_brief(kc)
    print("demo ok")


if __name__ == "__main__":
    demo()
