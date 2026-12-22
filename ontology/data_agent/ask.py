"""데이터 에이전트에 자연어 질문 → 결과·근거·응답 시간 확인 (검증용).

입력: --project, 질문(여러 개 가능). 출력: 질문마다 걸린 시간, 근거 종류(matched=검증된 쿼리 / generated=에이전트가 만든 SQL / none), 답.
실행: python ontology/data_agent/ask.py --project <PROJECT_ID> "질문1" "질문2"
"""
import argparse, json, time
import google.auth
from google.auth.transport.requests import AuthorizedSession

API = "https://geminidataanalytics.googleapis.com/v1"


def ask(s, project, agent_id, q):
    parent = f"projects/{project}/locations/global"
    body = {"messages": [{"userMessage": {"text": q}}],
            "dataAgentContext": {"dataAgent": f"{parent}/dataAgents/{agent_id}"}}
    t = time.time()
    r = s.post(f"{API}/{parent}:chat", json=body, timeout=300)
    r.raise_for_status()
    msgs = r.json()  # 스트림이 JSON 배열로 옴
    sec = round(time.time() - t, 1)
    basis, sql, texts, rows = [], [], [], None
    for m in msgs:
        sm = m.get("systemMessage", {})
        d = sm.get("data", {})
        if "matchedQuery" in d:
            mq = d["matchedQuery"]
            basis.append("matched")
            sql.append({"example": mq.get("exampleQuery", {}).get("naturalLanguageQuestion", ""),
                        "params": {p["name"]: p.get("value", "") for p in mq.get("queryParameterValues", [])}})
        if "generatedSql" in d:
            basis.append("generated")
            sql.append(d["generatedSql"])
        if "result" in d:
            rows = d["result"].get("data")
        tm = sm.get("text", {})
        if tm and tm.get("textType", "FINAL_RESPONSE") == "FINAL_RESPONSE":
            texts.append("".join(tm.get("parts", [])))
        if "error" in sm:
            texts.append("ERROR " + json.dumps(sm["error"], ensure_ascii=False))
    return {"q": q, "sec": sec, "basis": sorted(set(basis)) or ["none"], "sql": sql, "rows": rows,
            "answer": texts[-1] if texts else ""}


def demo():
    # 응답 파싱 자체 확인(네트워크 없이)
    class R:
        def raise_for_status(self): pass
        def json(self): return [{"systemMessage": {"data": {"matchedQuery": {"exampleQuery": {"naturalLanguageQuestion": "x"}}}}},
                                {"systemMessage": {"data": {"result": {"data": [{"a": "1"}]}}}},
                                {"systemMessage": {"text": {"parts": ["답"]}}}]
    class S:
        def post(self, *a, **k): return R()
    o = ask(S(), "p", "a", "q")
    assert o["basis"] == ["matched"] and o["rows"] == [{"a": "1"}] and o["answer"] == "답", o


if __name__ == "__main__":
    demo()
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    ap.add_argument("--agent-id", default="cost-ontology")
    ap.add_argument("questions", nargs="+")
    a = ap.parse_args()
    s = AuthorizedSession(google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0])
    for q in a.questions:
        print(json.dumps(ask(s, a.project, a.agent_id, q), ensure_ascii=False, default=str)[:1500])
