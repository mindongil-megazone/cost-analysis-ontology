"""데이터 에이전트의 검증된 쿼리(SQL·GQL) → Knowledge Catalog 엔트리. 원본은 cost_agent.json 하나.

목적: 에이전트가 KC 자연어 검색(search_entries)·lookup_context로 "이 질문에 맞는 승인된 계산"과 그 쿼리·파라미터·출처를 찾게 한다.
      계산 실행은 데이터 에이전트(ask_data_agent)가 하고, KC는 근거·메타데이터를 준다.
입력: --project. 출력: 엔트리 그룹 cost-ontology-queries 에 엔트리 vq-01.. upsert, 남는 번호는 삭제.
실행: python ontology/data_agent/sync_kc.py --project <PROJECT_ID>   (cost_agent.json 바꾼 뒤 apply.py와 함께)
"""
import argparse, json, pathlib, re, time
import google.auth
from google.auth.transport.requests import AuthorizedSession

API, LOC = "https://dataplex.googleapis.com/v1", "asia-northeast3"
GROUP, ETYPE, ATYPE = "cost-ontology-queries", "verified-query", "verified-query"


def to_entry(q: dict) -> dict:
    sql = q["sqlQuery"]
    return {"question": q["naturalLanguageQuestion"],
            "language": "GQL" if sql.lstrip().upper().startswith("GRAPH") else "SQL",
            "query": sql,
            "parameters": json.dumps(q.get("parameters", []), ensure_ascii=False),
            "sources": ", ".join(sorted(set(re.findall(r"cost_ontology\.(\w+)", sql))))}


def demo():
    e = to_entry({"naturalLanguageQuestion": "q", "sqlQuery": "GRAPH `p.cost_ontology.cost_graph` MATCH (c) FROM cost_ontology.x"})
    assert e["language"] == "GQL" and e["sources"] == "cost_graph, x" and e["parameters"] == "[]", e


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    a = ap.parse_args()
    cfg = json.loads((pathlib.Path(__file__).parent / "cost_agent.json").read_text(encoding="utf-8"))
    queries = cfg["dataAnalyticsAgent"]["publishedContext"]["exampleQueries"]
    s = AuthorizedSession(google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0])
    s.headers["x-goog-user-project"] = a.project
    base = f"projects/{a.project}/locations/{LOC}"

    def ensure(kind, rid, body):
        if s.get(f"{API}/{base}/{kind}/{rid}").status_code != 404:
            return
        op = s.post(f"{API}/{base}/{kind}", params={f"{kind[:-1]}Id": rid}, json=body)
        if op.status_code >= 400:
            raise RuntimeError(f"{kind}/{rid}: {op.status_code} {op.text[:300]}")
        op = op.json()
        while "/operations/" in op.get("name", "") and not op.get("done"):
            time.sleep(1)
            op = s.get(f"{API}/{op['name']}").json()
        print(f"created {kind}/{rid}")

    f = lambda name, i, label, desc: {"name": name, "type": "string", "index": i, "constraints": {"required": True},
                                      "annotations": {"displayName": label, "description": desc}}
    ensure("aspectTypes", ATYPE, {
        "displayName": "Verified Query",
        "description": "Approved SQL/GQL that the cost-ontology data agent runs with parameters. Agents never write their own SQL/GQL.",
        "metadataTemplate": {"name": "VerifiedQueryTemplate", "type": "record", "recordFields": [
            f("question", 1, "Question", "Example natural-language question this query answers."),
            f("language", 2, "Language", "SQL or GQL (BigQuery Graph)."),
            f("query", 3, "Query", "Parameterized query text (@name parameters)."),
            f("parameters", 4, "Parameters", "JSON list of {name, dataType, description}."),
            f("sources", 5, "Sources", "cost_ontology tables, views or property graph the query reads."),
            f("data_agent", 6, "Data Agent", "Conversational Analytics data agent that executes the query.")]}})
    ensure("entryTypes", ETYPE, {
        "displayName": "Verified Query",
        "description": "One entry per verified query in ontology/data_agent/cost_agent.json, synced by sync_kc.py.",
        "system": "cost-ontology", "platform": "BigQuery",
        "requiredAspects": [{"type": f"{base}/aspectTypes/{ATYPE}"}]})
    ensure("entryGroups", GROUP, {
        "displayName": "Cost Ontology Verified Queries",
        "description": "Approved SQL/GQL calculations over BigQuery dataset cost_ontology."})

    agent = f"projects/{a.project}/locations/global/dataAgents/cost-ontology"
    for i, q in enumerate(queries, 1):
        e = to_entry(q)
        e["query"] = e["query"].replace("${PROJECT}", a.project)
        e["data_agent"] = agent
        body = {"entryType": f"{base}/entryTypes/{ETYPE}",
                "entrySource": {"displayName": e["question"][:500],
                                "description": f"[{e['language']}] {e['question']} | parameters: "
                                               + ", ".join(p["name"] for p in q.get("parameters", [])) + f" | sources: {e['sources']}",
                                "system": "cost-ontology", "platform": "BigQuery",
                                "resource": f"bigquery:{a.project}.cost_ontology"},
                "aspects": {f"{a.project}.{LOC}.{ATYPE}": {"data": e}}}
        r = s.patch(f"{API}/{base}/entryGroups/{GROUP}/entries/vq-{i:02d}",
                    params={"allowMissing": "true", "updateMask": "aspects,entry_source"}, json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"vq-{i:02d}: {r.status_code} {r.text[:300]}")
    # cost_agent.json에서 줄어든 쿼리 정리
    i = len(queries) + 1
    while s.delete(f"{API}/{base}/entryGroups/{GROUP}/entries/vq-{i:02d}").status_code < 400:
        i += 1
    print(f"verified-query entries: {len(queries)} ({base}/entryGroups/{GROUP})")


if __name__ == "__main__":
    demo()
    main()
