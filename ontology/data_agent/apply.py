"""데이터 에이전트 생성·갱신 (Conversational Analytics API v1).

목적: cost_agent.json(지시문·검증된 쿼리) + ../kc/glossary.json(용어, KC 용어집과 같은 원본)을 GCP 데이터 에이전트에 반영한다.
입력: --project, --agent-id(기본 cost-ontology), cost_agent.json 안의 ${PROJECT}는 --project로 바뀐다.
출력: 생성/갱신된 데이터 에이전트 이름. 이미 있으면 PATCH(published context 전체 교체).
실행: python ontology/data_agent/apply.py --project <PROJECT_ID>
공식 도구로 안 되는 이유: gcloud·Terraform에 데이터 에이전트 명령/리소스가 아직 없음(2026-12 확인 필요).
"""
import argparse, json, pathlib
import google.auth
from google.auth.transport.requests import AuthorizedSession

API = "https://geminidataanalytics.googleapis.com/v1"

ap = argparse.ArgumentParser()
ap.add_argument("--project", required=True)
ap.add_argument("--agent-id", default="cost-ontology")
a = ap.parse_args()

body = json.loads((pathlib.Path(__file__).parent / "cost_agent.json").read_text(encoding="utf-8")
                  .replace("${PROJECT}", a.project))
G = json.loads((pathlib.Path(__file__).parent.parent / "kc" / "glossary.json").read_text(encoding="utf-8"))
body["dataAnalyticsAgent"]["publishedContext"]["glossaryTerms"] = [
    {"displayName": t["displayName"], "description": t["description"], "labels": t.get("synonyms", [])} for t in G["terms"]]
s = AuthorizedSession(google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0])
parent = f"projects/{a.project}/locations/global"
name = f"{parent}/dataAgents/{a.agent_id}"

if s.get(f"{API}/{name}").status_code == 200:
    r = s.patch(f"{API}/{name}", params={"updateMask": "description,dataAnalyticsAgent.publishedContext"}, json=body)
else:
    r = s.post(f"{API}/{parent}/dataAgents", params={"dataAgentId": a.agent_id}, json=body)
print(r.status_code, r.text[:500])
r.raise_for_status()
print("OK", name)
