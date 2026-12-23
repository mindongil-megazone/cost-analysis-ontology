"""비용 온톨로지 에이전트 (ADK): 오케스트레이터 + 유형별 하위 에이전트 4개.

목적: 자연어 질문을 유형별 하위 에이전트로 보내고, 하위 에이전트는 공식 도구 2가지만 쓴다.
  - KC(관리형 Dataplex MCP, 읽기 전용): search_entries·lookup_entry
    → 검증된 쿼리 엔트리, 표·그래프 엔트리, 용어집, OKF 업무 규칙·문서를 자연어로 찾는다. 검색 범위는 이 프로젝트로 고정.
      본문 읽기(lookup_entry)는 OKF 엔트리 그룹만, client 모드에서는 internal_only 문서를 코드가 막는다.
  - 데이터 에이전트(ADK DataAgentToolset.ask_data_agent): 검증된 SQL·GQL만 실행 → 결과 행.
에이전트는 SQL·GQL을 쓰지 않고, 숫자를 직접 계산하지 않는다(근거 = 결과 행 + 매칭된 검증 쿼리, D28).
코드 안전장치(cite): 근거 줄은 코드가 붙이고, 답에 결과 행·읽은 OKF 문서에 없는 숫자가 있으면 답을 결과 표로 바꾼다(D32).
입력: 사용자 질문(세션 state["mode"] = "client" | "internal"). 출력: 결과 표 + 근거.
환경변수: ONTOLOGY_PROJECT 또는 GOOGLE_CLOUD_PROJECT(필수), DATA_AGENT_ID(기본 cost-ontology), AGENT_MODEL(기본 gemini-3.8-flash),
          MODEL_LOCATION(기본 global), THINKING_LEVEL(하위, 기본 LOW), ROUTER_THINKING_LEVEL(오케스트레이터, 기본 LOW),
          DEFAULT_MODE(기본 internal)
로컬 실행: agent/ 폴더에서 `adk web`, 회귀 평가는 eval/run_eval.py --config L5
"""
from __future__ import annotations

import json
import os
import re
import time

import google.auth
import google.auth.transport.requests
from google.adk.agents import Agent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import Gemini, LlmResponse
from google.adk.planners import BuiltInPlanner
from google.genai import types
from google.adk.tools.data_agent import DataAgentToolset
from google.adk.tools.data_agent.credentials import DataAgentCredentialsConfig
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_toolset import McpToolset

# Agent Engine 런타임은 GOOGLE_CLOUD_PROJECT를 덮어쓸 수 있어 온톨로지 프로젝트는 ONTOLOGY_PROJECT로 따로 받는다(.env)
PROJECT = os.environ.get("ONTOLOGY_PROJECT") or os.environ.get("GOOGLE_CLOUD_PROJECT", "")
DATA_AGENT = f"projects/{PROJECT}/locations/global/dataAgents/{os.environ.get('DATA_AGENT_ID', 'cost-ontology')}"
DEFAULT_MODE = os.environ.get("DEFAULT_MODE", "internal")
LLM = Gemini(model=os.environ.get("AGENT_MODEL", "gemini-3.8-flash"),
             client_kwargs={"vertexai": True, "location": os.environ.get("MODEL_LOCATION", "global")})
# 오케스트레이션만 하므로 깊은 추론 불필요 → 응답 속도 우선(THINKING_LEVEL=MINIMAL|LOW|MEDIUM|HIGH)
PLANNER = BuiltInPlanner(thinking_config=types.ThinkingConfig(thinking_level=os.environ.get("THINKING_LEVEL", "LOW")))
# 오케스트레이터는 하위 에이전트 하나를 고르기만 함 → 최소 추론(3.8-flash는 MINIMAL 미지원, LOW가 최저)
ROUTER = BuiltInPlanner(thinking_config=types.ThinkingConfig(thinking_level=os.environ.get("ROUTER_THINKING_LEVEL", "LOW")))
KC_MCP = "https://dataplex.googleapis.com/mcp"
# 도구 선언이 프롬프트 토큰 대부분 → 꼭 필요한 2개만(lookup_context는 사용자 정의 aspect(OKF 본문·settings)를 안 줘서 lookup_entry를 쓴다)
KC_TOOLS = ["search_entries", "lookup_entry"]
OKF_GROUP = "/entryGroups/cost-ontology-okf/entries/"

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
    """도구 인자 고정: KC는 이 프로젝트 안에서만 찾고 본문은 OKF 엔트리만 읽는다. 데이터 에이전트는 DATA_AGENT만 부른다."""
    if tool.name in KC_TOOLS:
        args["projectId"] = PROJECT
    if tool.name == "search_entries":
        args.update(scopeType="PROJECT", scopeId=PROJECT)
        args.setdefault("pageSize", 8)
    if tool.name == "lookup_entry":   # kc_brief가 준 짧은 이름(<위치>/entryGroups/...)도 받아 이 프로젝트의 전체 이름으로 만든다
        entry = str(args.get("entry", "")).split("/locations/")[-1]
        if not re.fullmatch(r"[a-z0-9-]+" + re.escape(OKF_GROUP) + r"[A-Za-z0-9_-]+", entry):
            return {"status": "NOT_ALLOWED", "note": "본문은 search_entries가 준 OKF 엔트리(type okf-doc)만 읽을 수 있음"}
        args.clear()
        args.update(projectId=PROJECT, location=entry.split("/")[0], view="FULL", entry=f"projects/{PROJECT}/locations/{entry}")
    if tool.name == "ask_data_agent":
        args["data_agent_name"] = DATA_AGENT
    return None


def rows_only(tool, args, tool_context, tool_response):
    """데이터 에이전트 응답에서 근거(매칭된 검증 쿼리·파라미터·결과 행)만 남긴다. 답 문장·생성 SQL은 버린다.
    OK 근거는 이번 질문(invocation)의 state에 모아 cite()가 숫자 검사·근거 줄에 쓴다.
    KC 검색 결과는 이름·표시 이름·설명만, OKF 본문 조회는 본문·기준값만 남긴다(응답 크기·토큰 절감).
    읽은 OKF 문서는 숫자 대조·근거 줄에만 쓰고 계산 근거(결과 표)로는 쓰지 않는다."""
    if tool.name == "lookup_entry":   # 형식이 예상과 달라도 원본을 넘기지 않는다
        d = kc_doc(tool_response, mode_of(tool_context))
        if d["status"] == "OK":
            tool_context.state[DOC] = {"inv": tool_context.invocation_id, "items": _evs(tool_context, DOC) + [d]}
        return d
    if not isinstance(tool_response, dict):
        return None
    if tool.name == "search_entries":
        return kc_brief(tool_response, mode_of(tool_context))
    if tool.name == "ask_data_agent":
        e = evidence(tool_response, mode_of(tool_context))
        months = loaded()[0]
        if e["status"] == "OK" and not_loaded(e["params"], months):
            return {"status": "NO_DATA", "params": e["params"],
                    "note": f"조회된 월이 적재된 청구월({months})에 없어 결과를 버림. 질문의 월이 목록에 있으면 그 월(YYYY-MM)을 문장에 넣어 한 번만 다시 묻고, 없으면 '데이터 없음'으로 답한다."}
        if e["status"] == "OK":
            tool_context.state[EV] = {"inv": tool_context.invocation_id, "items": _evs(tool_context) + [e]}
        return e
    return None


EV, DOC = "temp:evidence", "temp:okf_docs"


def _evs(ctx, key: str = EV) -> list[dict]:
    st = ctx.state.get(key) or {}
    return st.get("items", []) if st.get("inv") == ctx.invocation_id else []


def cite(callback_context, llm_response):
    """최종 답(도구 호출 없는 텍스트)에 근거 줄을 코드로 붙이고, 결과 행·읽은 OKF 문서에 없는 숫자가 있으면 답을 결과 표로 바꾼다."""
    c, client = llm_response.content, mode_of(callback_context) == "client"
    if llm_response.partial or not c or not c.parts:
        return None
    if any(p.function_call for p in c.parts):   # 도구 호출에 딸린 중간 문장은 검사 전이라 고객에게 보내지 않는다
        return llm_response.model_copy(update={"content": types.Content(role="model", parts=[
            p for p in c.parts if not p.text])}) if client else None
    text = "".join(p.text for p in c.parts if p.text and not p.thought)
    if not text:
        return None
    return llm_response.model_copy(update={"content": types.Content(role="model", parts=[
        types.Part(text=guard(text, _evs(callback_context), _evs(callback_context, DOC), client))])})


_NUM = re.compile(r"-?\d[\d,]*(?:\.\d+)?\s*(만|억)?")
_DATE = re.compile(r"\d{4}-\d{2}(?:-\d{2})?")
_UNIT = {"만": 1e4, "억": 1e8}


def _nums(s: str, every: bool = False) -> list[float]:
    """숫자 추출(날짜 제외, '120만'·'3억'은 곱해서). every=False면 검사 대상만: 1000 이상(연도 1900~2100 제외) 또는 소수."""
    out = []
    for m in _NUM.finditer(_DATE.sub(" ", s)):
        t = m[0].rstrip("만억 ").replace(",", "")
        try:
            v = float(t) * _UNIT.get(m[1], 1)
        except ValueError:
            continue
        if every or m[1] or "." in t or (abs(v) >= 1000 and not (1900 <= v <= 2100 and t.isdigit())):
            out.append(v)
    return out


def unverified(text: str, evs: list[dict], docs: list[dict] = ()) -> list[float]:
    """답의 숫자 중 결과 행·검증 쿼리 문장·읽은 OKF 문서에 없는 것.
    허용: 결과 값 그대로 또는 표시 자릿수로 반올림(같은 값), 1000 이상 값의 정수 자름, 비율×100(%).
    OKF 문서의 숫자(기준값)는 같은 값과 비율×100만 허용한다(반올림·자름 없음 → 계산 값이 우연히 맞는 폭을 넓히지 않음)."""
    rule = _nums(" ".join(f"{d['settings']} {d['body']}" for d in docs))
    src = _nums(json.dumps(evs, ensure_ascii=False), every=True)
    def ok(v):
        return any(abs(v - s) < 1e-6 or round(s, 2) == v or round(s, 1) == v or (abs(s) >= 1000 and abs(v - s) < 1)
                   or round(s * 100, 2) == v or round(s * 100, 1) == v for s in src) \
            or any(abs(v - s) < 1e-9 or abs(v - s * 100) < 1e-9 for s in rule)
    return [v for v in _nums(text) if not ok(v)]


def table(e: dict) -> str:
    h = e.get("headers") or (list(e["rows"][0]) if e.get("rows") and isinstance(e["rows"][0], dict) else [])
    rows = [[r.get(k) for k in h] if isinstance(r, dict) else r for r in (e.get("rows") or [])[:10]]
    return "\n".join(["| " + " | ".join(map(str, h)) + " |", "|" + "---|" * len(h)]
                     + ["| " + " | ".join(map(str, r)) + " |" for r in rows])


def citation(e: dict) -> str:
    p = ", ".join(f"{k}={v}" for k, v in (e.get("params") or {}).items())
    return f'근거: 검증된 쿼리(예시 문장) "{e["verified_query"]}" · 실제 파라미터 {p or "없음"} · 데이터 cost_ontology(청구월 기준)'


def doc_citation(d: dict) -> str:
    return f'근거: OKF 문서 "{d["title"]}" ({d["okf_id"]} v{d["version"]})'


# \b는 한글 조사("score를") 앞에서 안 걸려 영문자·_만 경계로 본다
# 고객에게 보이면 안 되는 것(AGENTS.md client 규칙: 점수·미팅 질문·가설·Hyperbilling)과 그런 것이 있다는 언급. 문서·KC 설명·최종 답에 같이 쓴다
_INTERNAL = re.compile(r"(?:[과와]\s*)?(?:사업\s*)?(?:방향\s*)?(?:Hyperbilling|하이퍼빌링|가설|점수|(?<![A-Za-z_])score(?![A-Za-z_])|미팅\s*(?:확인\s*)?질문"
                       r"|내부용|내부\s*(?:지표|정보|자료))\s*", re.I)


def scrub(text: str) -> str:
    """내부 항목을 언급한 문장(표·목록은 줄)을 통째로 뺀다."""
    out = []
    for line in text.splitlines():
        kept = " ".join(x for x in re.split(r"(?<=[다요]\.)\s+", line) if not _INTERNAL.search(x))
        if kept.strip() or not line.strip():
            out.append(kept)
    return "\n".join(out)


def guard(text: str, evs: list[dict], docs: list[dict] = (), client: bool = False) -> str:
    text = "\n".join(l for l in text.splitlines() if not l.lstrip("*- ").startswith("근거:")).rstrip()
    if unverified(text, evs, docs):
        text = ("결과 행에 없는 숫자가 답에 있어 검증된 결과 표만 보여 드립니다.\n\n" + "\n\n".join(table(e) for e in evs)
                if evs else "검증된 계산 없음: 확인된 결과 행이 없어 숫자로 답할 수 없습니다.")
    if client:
        text = scrub(text).strip() or "제공하지 않는 정보입니다."
    cites = list(dict.fromkeys([citation(e) for e in evs] + [doc_citation(d) for d in docs]))
    return text + ("\n\n" + "\n".join(cites) if cites else "")


DEMO_GROUPS = "/entryGroups/account-brief"   # ponytail: 데모 엔트리 그룹(고객 브리핑 본문 포함) 제외, 데모 정리 후 삭제


def kc_brief(resp: dict, mode: str) -> dict:
    """search_entries 응답 → 이름·설명만. client 모드는 내부용 엔트리와 OKF 문서의 설명(본문 요약)을 빼고, 남는 설명에서도 내부 항목을 언급한 문장을 뺀다."""
    try:
        res = json.loads(resp["content"][0]["text"]).get("results", [])
    except Exception:
        return {"status": "ERROR", "note": "KC 검색 결과를 읽지 못함"}   # 원본에는 내부용 엔트리가 있을 수 있어 넘기지 않는다
    out = []
    for x in res:
        e = x.get("dataplexEntry", {})
        if DEMO_GROUPS in e.get("name", ""):
            continue
        s = e.get("entrySource", {})
        name, desc = s.get("displayName", ""), s.get("description", "")
        if mode == "client":
            if _INTERNAL.search(name) or "내부용" in desc:
                continue
            desc = "" if e.get("entryType", "").endswith("/okf-doc") else scrub(desc)   # OKF 내용은 lookup_entry(client_body)로만 준다
        out.append({"entry": e.get("name", "").split("/locations/")[-1], "type": e.get("entryType", "").rsplit("/", 1)[-1],
                    "name": name, "description": desc[:300]})
    return {"results": out}


_REF = re.compile(r"\s*\([^()]*(?:\.py|\.yaml|보고서 (?:PDF|XLSX))[^()]*\)")   # 본문의 원본 출처 표기(줄 번호·쪽) → 답·숫자 대조에 불필요


_STEP = re.compile(r"\s*\d+\.\s")


def client_body(body: str) -> str:
    """client에 넘길 OKF 본문. internal_only가 아닌 문서도 내부 보고서·구현 설명을 담고 있어 넘길 것만 고른다.
    번호 목록(판정 조건·섹션 순서)의 항목만, ' — ' 뒤의 구성 설명은 뺀다. 번호 목록이 없으면 빈 문자열(넘길 것으로 확인된 부분이 없음)."""
    return "\n".join(_INTERNAL.sub("", l.split(" — ")[0]) for l in body.splitlines() if _STEP.match(l))


def kc_doc(resp, mode: str) -> dict:
    """lookup_entry 응답 → OKF 본문·기준값. client 모드는 internal_only가 분명히 False인 문서만, client_body가 고른 부분과 거기에 나온 기준값만 준다."""
    try:
        aspects = json.loads(resp["content"][0]["text"])["entry"]["aspects"]
        d = next(v["data"] for k, v in aspects.items() if k.endswith(".okf-doc"))
        out = {"status": "OK", **{k: d[k] for k in ("okf_id", "title", "version", "settings")}, "body": _REF.sub("", d["body"])}
    except Exception:
        return {"status": "ERROR", "note": "OKF 본문을 읽지 못함"}
    if mode == "client" and d.get("internal_only") is not False:
        return {"status": "NOT_ALLOWED", "note": "제공하지 않는 문서"}
    if mode == "client":
        body = client_body(out["body"])
        if not body:   # 제목·기준값도 주지 않고, 읽은 문서로 기록하지 않아 근거 줄에도 안 나온다
            return {"status": "NO_CONTENT", "note": "제공할 본문 없음"}
        kept = {k: v for k, v in json.loads(d["settings"] or "{}").items() if k in body}
        out.update(body=body, settings=json.dumps(kept, ensure_ascii=False))
    return out


def evidence(resp: dict, mode: str) -> dict:
    INTERNAL_COLS = {"score", "priority", "hypothesis", "questions"}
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
        return {"status": "NOT_ALLOWED", "note": "제공하지 않는 결과. 질문 끝에 '(고객용)'을 붙여 한 번만 다시 묻는다."}   # 모델이 옮겨 적으므로 이유를 쓰지 않는다
    h, rows = data.get("headers") or [], data.get("rows") or []
    if mode == "client":   # 이중 방어: 내부 전용 열은 고객용 모드에서 지운다(행이 dict·list 둘 다 가능)
        keep = [i for i, c in enumerate(h) if c not in INTERNAL_COLS]
        h = [h[i] for i in keep]
        rows = [{k: v for k, v in r.items() if k not in INTERNAL_COLS} if isinstance(r, dict) else [r[i] for i in keep]
                for r in rows]
    return {"status": "OK", **matched, "headers": h, "rows": rows}


def tools():
    return [
        McpToolset(connection_params=StreamableHTTPConnectionParams(url=KC_MCP, timeout=60),
                   tool_filter=KC_TOOLS, header_provider=_kc_headers),
        DataAgentToolset(tool_filter=["ask_data_agent"],
                         credentials_config=DataAgentCredentialsConfig(credentials=_cred)),
    ]


RULES = """규칙 (반드시 지킴)
1. 숫자는 ask_data_agent 결과의 rows에서만 가져온다. 합계·차이·비율·반올림·단위 변환 등 직접 계산을 하지 않는다. 필요한 값이 rows에 없으면 '검증된 계산 없음'이라고 답한다. 규칙의 기준값만 예외로 lookup_entry로 읽은 OKF 문서의 settings 값을 그대로 쓴다.
2. SQL·GQL을 쓰지 않는다. 첫 턴에 두 도구를 **동시에(병렬로)** 부른다:
   - search_entries: 질문 핵심어 그대로 → KC의 검증된 쿼리 엔트리(type verified-query)·용어집 용어·OKF 업무 규칙과 문서(type okf-doc). 검색어는 자연어 낱말만 쓴다(type=·그룹 이름 같은 필터를 넣으면 못 찾는다). 한 질문에 세 번까지만 검색한다.
   - ask_data_agent: 사용자 질문에 고객·청구월(YYYY-MM)을 채운 문장. 고객·서비스 이름은 사용자가 쓴 그대로 두고(별칭 가능), 질문에 있는 조건(순위·우선순위·구분·기간·개수)을 빼거나 바꾸지 않는다. data_agent_name은 "cost-ontology"(자동 고정, 찾지 않는다).
   - status가 NO_VERIFIED_QUERY면 search_entries에서 찾은 검증된 쿼리 문장에 고객·청구월·서비스를 채우고 용어집의 정식 이름으로 바꿔 한 번만 다시 묻고, 그래도 없으면 '검증된 계산 없음'.
   - 검증된 쿼리에 필요한 값(서비스·프로젝트 등)이 질문에 이름이 아니라 조건으로만 있으면, 그 조건에 맞는 검증된 쿼리 결과로 값을 먼저 정한 뒤 다시 묻는다(추측하지 않는다).
   - 용어·표·열의 뜻이나 판정 규칙·기준·산식·제안의 근거를 묻는 질문은 search_entries로 찾고, OKF 엔트리(type okf-doc)가 있으면 lookup_entry로 본문을 읽어 답한다. 고객의 실제 값을 함께 묻지 않으면 ask_data_agent는 부르지 않는다.
   - 범위를 정하지 않은 넓은 분석·정리 요청은 7번 순서로 한다.
3. 적재된 청구월: {months}. 연도 없는 N월·'지난달'·'최신'은 이 목록으로 정한다. 목록에 없는 월은 지어내지 말고 '데이터 없음'과 최신 청구월을 안내한다. {customers}
4. 검증된 쿼리 결과에 없는 것은 추정하지 않고 '데이터에 없음'이라고 답한다. 데이터의 범위·한계는 KC의 OKF 분석 범위 문서를 찾아 확인한다.
5. 답 형식(한국어, 간결한 마크다운):
   - 결과 행을 표로 그대로(최대 10행). 열 이름은 용어집 용어를 써서 한글로 바꿔도 된다.
   - 금액은 rows 값 그대로 쓰되 천 단위 쉼표는 붙인다(예: 1234567.89 → 1,234,567.89). 반올림·단위 변환(만·억)·통화 단위·'약' 같은 어림 표현은 쓰지 않는다.
   - '근거:' 줄은 시스템이 자동으로 붙이니 쓰지 않는다. 결과 행·읽은 OKF 문서에 없는 숫자를 쓰면 시스템이 답 전체를 결과 표로 바꾼다.
   - 해석·권고는 rows에 있는 숫자만 인용하고, 일반 Google Cloud 지식에 근거한 권고는 '일반 권고'라고 표시한다.
   - rows에 없는 원인(사용량 증가·단가 변화·설정 변경 등)을 단정하지 않는다. 'SKU X의 비용 증가가 가장 컸다'처럼 rows가 보여 주는 사실만 쓴다.
6. '조회해 보겠습니다'로 끝내지 말고 필요한 도구를 모두 부른 뒤 답을 완성한다.
7. 넓은 분석·정리 요청(어떤 비용을 볼지 정하지 않은 질문):
   ① search_entries로 '보고서 양식'을 찾아 그 OKF 문서를 lookup_entry로 읽는다.
   ② 본문의 모든 섹션마다 필요한 내용을 ask_data_agent로 한 번에 병렬로 묻는다. 검색에 맞는 검증된 쿼리가 안 보여도 묻는다.
   ③ 답의 제목은 본문 섹션 제목 그대로, 같은 순서로, 전부 쓴다(표시 형식은 5번). '데이터에 없음'은 실제로 물어서 NO_VERIFIED_QUERY가 나온 내용에만 쓴다. 묻지 않은 섹션이 있으면 답하기 전에 먼저 묻는다."""

# 금지할 내부 항목의 이름을 여기 적으면 모델이 "~는 제공되지 않는다"고 옮겨 적는다 → 이름은 쓰지 않고 코드(scrub)가 막는다
CLIENT = """
[고객용 모드] 고객에게 그대로 전달되는 답이다. 정중한 존댓말로 쓰고, 다른 고객사 이름을 쓰지 않는다.
ask_data_agent가 NOT_ALLOWED를 주면 KC를 더 찾지 말고 같은 질문 끝에 '(고객용)'을 붙여 한 번만 다시 묻는다. 그 결과의 추천 순서는 그대로 답해도 된다.
도구가 준 내용으로만 답한다. 질문한 것을 도구가 주지 않으면 '제공하지 않는 정보'라고만 답하고, 이유나 비슷한 설명을 지어내지 않는다. 질문하지 않은 것이 빠졌다는 안내는 쓰지 않는다."""

_loaded = {"t": 0.0, "v": ("", 0, "")}


def loaded() -> tuple[str, int, str]:
    """적재 현황(청구월 목록, 고객 수, 고객이 1곳일 때 그 이름). 월·고객 확인용 데이터 에이전트 호출을 없애려고 프롬프트에 넣는다.
    고객 이름은 1곳뿐일 때만 쓴다(여러 곳이면 이름을 프롬프트에 넣지 않아 client 모드 노출 위험 없음)."""
    # ponytail: 10분 캐시·BQ 직접 조회 1건, 실패하면 빈 값(그때는 모델이 사용자에게 월·고객을 묻는다)
    if time.time() - _loaded["t"] > 600:
        try:
            from google.cloud import bigquery
            t = f"`{PROJECT}.cost_ontology.daily_cost`"
            sql = (f"SELECT (SELECT STRING_AGG(m, ', ' ORDER BY m) FROM (SELECT DISTINCT FORMAT_DATE('%Y-%m', invoice_month) m "
                   f"FROM {t})), COUNT(DISTINCT customer), MIN(customer) FROM {t}")
            r = next(iter(bigquery.Client(project=PROJECT, credentials=_cred, location="asia-northeast3").query(sql).result()))
            _loaded["v"] = (r[0] or "", r[1] or 0, r[2] if r[1] == 1 else "")
        except Exception:
            _loaded["v"] = ("", 0, "")
        _loaded["t"] = time.time()
    return _loaded["v"]


def not_loaded(params: dict, months: str) -> bool:
    """데이터 에이전트가 실제로 쓴 월이 적재된 청구월과 하나도 겹치지 않는가. 비용이 없는 달에도 행을 주는 쿼리(항상 나오는 제안)가 있어 0건만으로는 못 거른다."""
    # ponytail: 전체 고객의 청구월 기준, 고객별로 다른 적재 월까지는 가리지 않는다
    lo = params.get("month") or params.get("month_from")
    hi = params.get("month") or params.get("month_to") or lo
    return bool(lo and months) and not any(lo <= m <= hi for m in months.split(", "))


def customer_rule(n: int, name: str) -> str:
    if n == 1:
        return (f"적재된 고객은 1곳({name})뿐이다. 질문에 고객이 없으면 되묻지 말고 이 고객으로 조회하고, "
                f"답 첫 줄에 '고객: {name} 기준'이라고 밝힌다.")
    return "질문에 고객이 없으면 고객 이름을 묻는다(고객 이름을 예로 들지 않는다)."


def instruction_for(role: str):
    def _ins(ctx: ReadonlyContext) -> str:
        today = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 9 * 3600))
        ms, n, name = loaded()
        return (f"너는 Google Cloud 청구 비용 온톨로지의 '{role}' 담당 에이전트다. 오늘은 {today}(KST). "
                "데이터는 매달 수동 적재되어 청구월이 오늘보다 1~2달 늦다.\n\n"
                + (scrub(ROLES[role]) if mode_of(ctx) == "client" else ROLES[role]) + "\n\n"
                + RULES.replace("{months}", ms or "확인 불가(사용자에게 청구월을 묻는다)").replace("{customers}", customer_rule(n, name))
                + (CLIENT if mode_of(ctx) == "client" else ""))
    return _ins


ROLES = {
    "비용 검색": "고객의 월 총비용·전월 대비 증감, 서비스·프로젝트·SKU별 비용과 순위, 일별 추이·최대 비용일, 신규·급증 항목, 크레딧(음수 비용)을 검증된 쿼리로 조회해 답한다.",
    "고객 맞춤 전략": "지원 제안을 계산하는 검증된 쿼리를 먼저 조회하고, 필요하면 활성 기술 신호·서비스별 증감 쿼리를 더 본다. 제안을 새로 지어내지 말고 rows의 제안만 rec_rank 순서로 쓴다. 제안마다 '무엇을(title) / 왜(근거 신호·related_cost) / 어떻게(support) / 어떤 제품으로(techs)' 순서로 짧게 쓴다. 제안이 나온 이유나 기준을 물으면 rows의 근거와 함께 KC에서 그 제안·판정 규칙의 OKF 엔트리를 찾아 본문을 읽고 답한다. 우선순위·점수·가설·미팅 질문은 내부용 쿼리에만 있다.",
    "GCP 아키텍처 분석": "그래프 검증된 쿼리(고객 → 프로젝트 → SKU → 서비스 경로)와 프로젝트별·SKU별 쿼리로 고객이 어떤 프로젝트에서 어떤 서비스·SKU를 쓰는지 파악하고, 비용 관점에서 아키텍처 구성을 설명한다. SKU 이름에서 읽을 수 있는 사실(예: GPU, 스토리지 종류)만 말한다.",
    "FinOps·보안 거버넌스": "VM 약정(CUD) 비중, 크레딧·조정(음수 비용), 급증·신규 항목, 최대 비용일을 검증된 쿼리로 조회해 비용 이상 징후와 FinOps·거버넌스(약정·예산 알림·라벨링·권한 관리 등) 권고를 준다. 데이터에 없는 보안 설정은 추정하지 않는다.",
}
NAMES = {"비용 검색": "cost_search", "고객 맞춤 전략": "customer_strategy",
         "GCP 아키텍처 분석": "architecture_analysis", "FinOps·보안 거버넌스": "finops_governance"}

sub_agents = [Agent(name=NAMES[r], model=LLM, description=f"{r}: {ROLES[r][:80]}", instruction=instruction_for(r),
                    tools=tools(), before_tool_callback=pin_scope, after_tool_callback=rows_only,
                    after_model_callback=cite, planner=PLANNER)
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
                 "용어 정의·판정 기준만 묻는 질문은 cost_search로 넘긴다(제안의 기준·이유는 customer_strategy). 유형이 애매하면 cost_search."),
    sub_agents=sub_agents,
    after_model_callback=cite,   # 넘기지 않고 직접 답해도 같은 검사를 거친다
    planner=ROUTER,
)


def demo():
    r = {"status": "SUCCESS", "response": [
        {"data": {"matchedQuery": {"exampleQuery": {"naturalLanguageQuestion": "q (내부용)"},
                                   "queryParameterValues": [{"name": "month", "value": "2026-11"}]}}},
        {"Data Retrieved": {"headers": ["a"], "rows": [[1]], "summary": "s"}},
        {"text": {"parts": ["약 1원"], "textType": "FINAL_RESPONSE"}}]}
    e = evidence(r, "internal")
    assert e["status"] == "OK" and e["rows"] == [[1]] and e["params"] == {"month": "2026-11"} and "약" not in str(e), e
    no = evidence(r, "client")
    assert no["status"] == "NOT_ALLOWED" and not _INTERNAL.search(no["note"]), no
    r2 = {"status": "SUCCESS", "response": [{"data": {"matchedQuery": {"exampleQuery": {"naturalLanguageQuestion": "q (고객용)"}}}},
                                            {"Data Retrieved": {"headers": ["title", "score"], "rows": [["t", 9]]}}]}
    assert evidence(r2, "client")["headers"] == ["title"] and evidence(r2, "client")["rows"] == [["t"]]
    assert evidence(r2, "internal")["rows"] == [["t", 9]]
    assert evidence({"status": "SUCCESS", "response": [{"data": {"generatedSql": "x"}}]}, "internal")["status"] == "NO_VERIFIED_QUERY"
    a = {}
    pin_scope(type("T", (), {"name": "search_entries"}), a, None)
    assert a["scopeType"] == "PROJECT" and a["scopeId"] == PROJECT == a["projectId"]
    kc = {"content": [{"type": "text", "text": json.dumps({"results": [
        {"dataplexEntry": {"name": "projects/1/locations/x/entryGroups/cost-ontology-queries/entries/vq-1",
                           "entryType": "projects/1/locations/x/entryTypes/verified-query",
                           "entrySource": {"displayName": "q", "description": "d"}}},
        {"dataplexEntry": {"name": "projects/1/locations/x/entryGroups/account-brief-docs/entries/b"}}]})}]}
    assert kc_brief(kc, "internal") == {"results": [{"entry": "x/entryGroups/cost-ontology-queries/entries/vq-1",
                                         "type": "verified-query", "name": "q", "description": "d"}]}
    ent = lambda n, d: {"dataplexEntry": {"name": "projects/1/locations/x/entryGroups/g/entries/e", "entrySource": {"displayName": n, "description": d}}}
    kc = {"content": [{"type": "text", "text": json.dumps({"results": [
        ent("(내부용) 산식", "(내부용) [rule] 산식"), ent("범위", "Hyperbilling 데이터를 쓴다. 최근 3개월을 본다.")]})}]}
    assert [(x["name"], x["description"]) for x in kc_brief(kc, "client")["results"]] == [("범위", "최근 3개월을 본다.")]
    o = ent("규칙", "본문 요약")
    o["dataplexEntry"]["entryType"] = "projects/1/locations/x/entryTypes/okf-doc"
    o = {"content": [{"type": "text", "text": json.dumps({"results": [o]})}]}
    assert [kc_brief(o, m)["results"][0]["description"] for m in ("client", "internal")] == ["", "본문 요약"]
    assert len(kc_brief(kc, "internal")["results"]) == 2 and kc_brief({"error": "secret"}, "client")["status"] == "ERROR"
    # client 답: 내부 항목의 존재를 언급한 문장·줄만 빠지고, 다 빠지면 짧은 안내만 남는다
    leak = "내부 우선순위 점수 및 가설 등 내부용 지표는 제공되지 않습니다."
    assert guard("추천은 A입니다. " + leak + "\n- 미팅 확인 질문: x\n- B", [], client=True) == "추천은 A입니다.\n- B"
    assert guard(leak, [], client=True) == "제공하지 않는 정보입니다." and guard(leak, []) == leak
    ctx = lambda m: type("C", (), {"state": {"mode": m}, "invocation_id": "i"})()
    for role in ROLES:   # 지시문에 이름이 있으면 모델이 옮겨 적는다
        assert not _INTERNAL.search(instruction_for(role)(ctx("client"))), role
    assert "점수" in instruction_for("고객 맞춤 전략")(ctx("internal"))
    msg = lambda *p: LlmResponse(content=types.Content(role="model", parts=list(p)))
    call = types.Part(function_call=types.FunctionCall(name="f", args={}))
    assert cite(ctx("client"), msg(types.Part(text=leak), call)).content.parts == [call]
    assert cite(ctx("internal"), msg(types.Part(text=leak), call)) is None
    assert cite(ctx("client"), msg(types.Part(text=leak))).content.parts[0].text == "제공하지 않는 정보입니다."
    ev = [{"verified_query": "월 총비용 (임계 0.2%)", "params": {"month": "2026-11"},
           "headers": ["service", "cost", "ratio"], "rows": [["A", 1234567.891, 0.0899]]}]
    assert _nums("2026-11 청구월 2026년 1,234,567원 8.99% 3개") == [1234567.0, 8.99]
    assert unverified("2026년 A 1,234,567.89원 / 1,234,567원 / 8.99% / 9.0% / 0.2%", ev) == []
    assert unverified("합계 2,469,135원", ev) == [2469135.0]
    assert unverified("약 120만 내외", ev) == [1200000.0] and unverified("임계 1만 원", ev) == [10000.0]
    g = guard("A는 2,469,135원입니다.\n근거: 지어낸 근거", ev)
    assert g.startswith("결과 행에 없는") and "| A | 1234567.891 | 0.0899 |" in g and "지어낸" not in g, g
    assert g.endswith('근거: 검증된 쿼리(예시 문장) "월 총비용 (임계 0.2%)" · 실제 파라미터 month=2026-11 · 데이터 cost_ontology(청구월 기준)'), g
    ms = "2026-10, 2026-11"
    assert not_loaded({"month": "2026-12"}, ms) and not_loaded({"month_from": "2025-09", "month_to": ""}, ms)
    assert not any(not_loaded(p, ms) for p in ({"month": "2026-11"}, {"month_from": "2026-09", "month_to": "2026-10"}, {"month_from": ""}, {}))
    assert not not_loaded({"month": "2026-12"}, "")   # 적재 월 조회 실패 시 막지 않는다
    assert "되묻지 말고" in customer_rule(1, "X") and "X" not in customer_rule(2, "X")
    assert guard("A는 1,234,567원입니다.", ev).startswith("A는 1,234,567원입니다.\n\n근거:")
    assert guard("총 5,000원", []).startswith("검증된 계산 없음") and guard("데이터에 없음", []) == "데이터에 없음"
    # OKF 본문: OKF 그룹만 읽고, client는 internal_only=False만, 형식이 다르면 원본을 넘기지 않는다
    T = lambda n: type("T", (), {"name": n})
    a = {"entry": "projects/9/locations/x/entryGroups/cost-ontology-okf/entries/rule-a", "projectId": "other", "view": "ALL"}
    assert pin_scope(T("lookup_entry"), a, None) is None
    assert a == {"projectId": PROJECT, "location": "x", "view": "FULL",
                 "entry": f"projects/{PROJECT}/locations/x/entryGroups/cost-ontology-okf/entries/rule-a"}, a
    for bad in ("x/entryGroups/account-brief-docs/entries/b", "x/entryGroups/cost-ontology-okf/entries/../b", ""):
        assert pin_scope(T("lookup_entry"), {"entry": bad}, None)["status"] == "NOT_ALLOWED", bad
    okf = lambda **k: {"content": [{"type": "text", "text": json.dumps({"entry": {"aspects": {"1.x.okf-doc": {"data": {
        "okf_id": "r.a", "title": "규칙 A", "version": "1.0.0", "settings": '{"a.diff_min": 1000000, "a.share_min": 0.005}',
        "body": "1. `a.diff_min`, `a.share_min` 이상이면 판정한다 (x.py L10, 보고서 PDF p.3).", **k}}}}})}]}
    d = kc_doc(okf(internal_only=False), "client")
    assert d["status"] == "OK" and d["body"] == "1. `a.diff_min`, `a.share_min` 이상이면 판정한다.", d
    assert json.loads(d["settings"]) == {"a.diff_min": 1000000, "a.share_min": 0.005}
    b = kc_doc(okf(internal_only=False, body="1. `a.diff_min` 이상\n- 구현 차이: a.share_min"), "client")
    assert b["body"] == "1. `a.diff_min` 이상" and b["settings"] == '{"a.diff_min": 1000000}', b   # 넘기지 않은 부분의 기준값도 뺀다
    b = ("## 순서\n- 표지: 배지\n  1. `1. 요약` — 카드 4개\n  2. `2. 신호와 사업 가설` — 조사 안내 블록\n- 시트: 채용 키워드\n")
    assert kc_doc(okf(internal_only=False, body=b), "client")["body"] == "  1. `1. 요약`\n  2. `2. 신호`"   # 번호 목록의 항목 이름만
    assert kc_doc(okf(internal_only=False, body=b), "internal")["body"] == b
    b = "- 없는 것: CPU 사용률은 없다.\n- 사업 가설: 확인이 필요하다."
    assert kc_doc(okf(internal_only=False, body=b), "client") == {"status": "NO_CONTENT", "note": "제공할 본문 없음"}   # 번호 목록이 없으면 닫는다
    assert kc_doc(okf(internal_only=False, body=b), "internal")["body"] == b
    c = type("C", (), {"state": {"mode": "client"}, "invocation_id": "i"})()
    rows_only(T("lookup_entry"), {}, c, okf(internal_only=False, body=b))
    assert DOC not in c.state and scrub("score를 쓴다.") == scrub("risk_score는 score가 아니다.") == "" != scrub("scoreboard, risk_score")
    for hidden in (okf(internal_only=True), okf()):
        assert kc_doc(hidden, "client") == {"status": "NOT_ALLOWED", "note": "제공하지 않는 문서"}
    assert kc_doc(okf(internal_only=True), "internal")["status"] == "OK" and kc_doc({"error": "secret"}, "client")["status"] == "ERROR"
    # 숫자 경계: 기준값 인용은 허용, 기준값으로 만든 계산·반올림·지어낸 예시는 계속 막는다
    assert unverified("증가액 100만(1,000,000) 이상, 비중 0.5%(0.005) 이상", [], [d]) == []
    assert unverified("증가액 1,000,000 이상", []) == [1000000.0]   # 문서를 읽지 않았으면 근거 없음
    assert unverified("합계 1,005,000 / 200만 / 1,000,000.4 / 1.5%", [], [d]) == [1005000.0, 2000000.0, 1000000.4, 1.5]
    assert unverified("A 1,234,567.89, 기준보다 234,567.89 초과", ev, [d]) == [234567.89]
    assert guard("증가액 100만 이상\n근거: 지어냄", [], [d]) == '증가액 100만 이상\n\n근거: OKF 문서 "규칙 A" (r.a v1.0.0)'
    assert guard("예: 5,000,000 → 6,500,000", [], [d]).startswith("검증된 계산 없음")
    print("demo ok")


if __name__ == "__main__":
    demo()
