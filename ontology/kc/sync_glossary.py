"""비용 온톨로지 용어집 → Knowledge Catalog(Dataplex) 용어집 + 열 링크. 원본은 glossary.json 하나.

목적: 에이전트가 KC에서 용어를 찾으면 그 용어가 정의하는 BigQuery 열(표·뷰·그래프 뷰)까지 따라가게 한다.
입력: --project. glossary.json의 용어집·카테고리·용어·links("데이터셋.표.열").
출력: global 용어집 cost-ontology(카테고리·용어 upsert) + 용어 ↔ 열 definition 엔트리 링크(이미 있으면 건너뜀).
실행: python ontology/kc/sync_glossary.py --project <PROJECT_ID>   (glossary.json 바꾼 뒤. 데이터 에이전트 용어는 apply.py가 같은 파일에서 읽음)
공식 도구로 안 되는 부분: 용어집·용어는 gcloud에 있지만 엔트리 링크(용어 ↔ 열)는 gcloud 명령이 없어 REST로 만든다.
ponytail: glossary.json에서 지운 용어·링크는 KC에서 자동 삭제하지 않는다. 지울 때는 콘솔에서 지우거나 삭제 기능을 추가.
"""
import argparse, json, pathlib, re, time
import google.auth
from google.auth.transport.requests import AuthorizedSession

API, BQ_LOC = "https://dataplex.googleapis.com/v1", "asia-northeast3"
DEFINITION = "projects/dataplex-types/locations/global/entryLinkTypes/definition"
ID_PARAM = {"glossaries": "glossaryId", "categories": "categoryId", "terms": "termId"}
G = json.loads((pathlib.Path(__file__).parent / "glossary.json").read_text(encoding="utf-8"))


def describe(t):
    return t["description"] + (" 동의어: " + ", ".join(t["synonyms"]) if t.get("synonyms") else "")


def link_id(term, link):
    return re.sub(r"[^a-z0-9]+", "-", f"{link}-{term}".lower()).strip("-")[:63].strip("-")


def demo():
    ids = {t["id"] for t in G["terms"]}
    assert len(ids) == len(G["terms"]), "중복 용어 id"
    cats = {c["id"] for c in G["categories"]}
    for t in G["terms"]:
        assert t["category"] in cats, t["id"]
        assert all(l.count(".") == 2 for l in t["links"]), t["id"]
    assert link_id("cost", "cost_ontology.daily_cost.cost") == "cost-ontology-daily-cost-cost-cost"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", required=True)
    a = ap.parse_args()
    s = AuthorizedSession(google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])[0])
    s.headers["x-goog-user-project"] = a.project

    def call(method, path, **kw):
        r = s.request(method, f"{API}/{path}", **kw)
        if r.status_code >= 400 and r.status_code != 409:
            raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:300]}")
        op = r.json() if r.content else {}
        while "/operations/" in op.get("name", "") and not op.get("done"):
            time.sleep(1)
            op = s.get(f"{API}/{op['name']}").json()
        return r

    def upsert(parent, kind, rid, body, mask="displayName,description"):
        if s.get(f"{API}/{parent}/{kind}/{rid}").status_code == 404:
            call("POST", f"{parent}/{kind}", params={ID_PARAM[kind]: rid}, json=body)
            print(f"created {kind}/{rid}")
        else:
            call("PATCH", f"{parent}/{kind}/{rid}", params={"updateMask": mask}, json=body)

    loc = f"projects/{a.project}/locations/global"
    gl = f"{loc}/glossaries/{G['glossary']['id']}"
    upsert(loc, "glossaries", G["glossary"]["id"], {k: G["glossary"][k] for k in ("displayName", "description")})
    for c in G["categories"]:
        upsert(gl, "categories", c["id"], {"displayName": c["displayName"], "description": c["description"], "parent": gl})
    for t in G["terms"]:
        upsert(gl, "terms", t["id"], {"displayName": t["displayName"], "description": describe(t),
                                      "parent": f"{gl}/categories/{t['category']}"}, mask="displayName,description,parent")

    num = s.get(f"https://cloudresourcemanager.googleapis.com/v1/projects/{a.project}").json()["projectNumber"]
    eg = f"projects/{a.project}/locations/{BQ_LOC}/entryGroups/@bigquery"
    made = skip = 0
    for t in G["terms"]:
        term_entry = (f"projects/{num}/locations/global/entryGroups/@dataplex/entries/"
                      f"projects/{num}/locations/global/glossaries/{G['glossary']['id']}/terms/{t['id']}")
        for l in t["links"]:
            ds, table, col = l.split(".")
            bq_entry = (f"projects/{num}/locations/{BQ_LOC}/entryGroups/@bigquery/entries/"
                        f"bigquery.googleapis.com/projects/{a.project}/datasets/{ds}/tables/{table}")
            r = s.post(f"{API}/{eg}/entryLinks", params={"entryLinkId": link_id(t["id"], l)}, json={
                "entryLinkType": DEFINITION,
                "entryReferences": [{"name": bq_entry, "path": f"Schema.{col}", "type": "SOURCE"},
                                    {"name": term_entry, "type": "TARGET"}]})
            if r.status_code == 409:
                skip += 1
            elif r.status_code >= 400:
                raise RuntimeError(f"link {l} -> {t['id']}: {r.status_code} {r.text[:300]}")
            else:
                made += 1
    print(f"terms {len(G['terms'])}, categories {len(G['categories'])}, links created {made} / existing {skip}")


if __name__ == "__main__":
    demo()
    main()
