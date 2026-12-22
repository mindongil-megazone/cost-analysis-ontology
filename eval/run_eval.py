"""골든셋 평가: 구성 × 지표 → account_brief_eval.result (D18).
  L0 LLM만 · L1 원천 SQL(cost_raw) · L2 기존 도구 9개 · L3 +그래프·표 도구 · L4 +OKF(get_rule·get_brief) = 전체 에이전트
  L5 새 온톨로지 에이전트(agent/cost_ontology_agent: KC MCP + 데이터 에이전트). L5 는 cost_ontology 적재 고객 문항만, MCP 서버 불필요.

    python eval/run_eval.py --config L0,L1,L2,L3,L4 [--ids cq-01,cq-05] [--limit N]
전제: 로컬 MCP 서버(MODE_SECRET 같게) 기동. 화면에는 cq_id·판정·집계만 출력 (고객 이름·숫자 없음).
지표: ①정답 ②숫자 근거율 ③제안 재현율·정밀도 ④제안 완결성 ⑥용어 해석(term 범주 정답률)
      ⑦데이터 없음·범위 밖 처리 ⑧client 노출 ⑨지연·토큰. (⑤인용률은 G3 OKF 이후)
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = os.environ.get("BQ_PROJECT") or os.environ.get("ONTOLOGY_PROJECT", "")   # 필수: BQ_PROJECT 또는 ONTOLOGY_PROJECT
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", PROJECT)
os.environ.setdefault("GOOGLE_CLOUD_LOCATION", "global")
os.environ.setdefault("GOOGLE_GENAI_USE_VERTEXAI", "1")
os.environ.setdefault("MCP_URL", "http://localhost:8081/mcp")
os.environ.setdefault("MCP_ID_TOKEN", "local")      # 로컬 서버는 IAM 없음
os.environ.setdefault("MODE_SECRET", "local-test")
sys.path.insert(0, str(ROOT / "agent"))

# ───────────── 숫자 비교 (순수 함수, 아래 __main__ 에 검사) ─────────────
_N = r"(\d[\d,]*(?:\.\d+)?)"


def nums_in(text: str, bare: bool = False) -> list[tuple[float, str]]:
    """답변 속 금액(원)·비율(%) 추출. '1.31억', '1억 3,397만', '89만 원', '1,234원', '12.3%'."""
    out, t = [], text
    f = lambda s: float(s.replace(",", ""))
    def take(rx, conv, kind):
        nonlocal t
        for m in re.finditer(rx, t):
            out.append((conv(m), kind))
        t = re.sub(rx, " ", t)
    take(_N + r"\s*억(?:\s*" + _N + r"\s*만)?", lambda m: f(m[1]) * 1e8 + (f(m[2]) * 1e4 if m[2] else 0), "krw")
    take(_N + r"\s*만", lambda m: f(m[1]) * 1e4, "krw")
    take(_N + r"\s*원", lambda m: f(m[1]), "krw")
    take(r"₩\s*" + _N, lambda m: f(m[1]), "krw")
    take(_N + r"\s*%", lambda m: f(m[1]), "pct")
    if bare:   # L5 는 rows 값을 단위 없이 그대로 씀 → 4자리 이상·소수 숫자를 'num'(금액·비율 어느 쪽과도 비교)으로 (날짜 제외)
        t = re.sub(r"\d{4}-\d{2}(?:-\d{2})?", " ", t)
        out += [(f(m[0]), "num") for m in re.finditer(r"-?\d[\d,]*(?:\.\d+)?", t)
                if abs(f(m[0])) >= 1000 or "." in m[0] or m[0] == "0"]
    return out


def hit(gold_v: float, kind: str, ans) -> bool:
    """정답 숫자가 답에 있는가. 'num'은 금액 그대로 또는 비율(0~1 → %) 둘 다 허용."""
    return any(same(a, gold_v, kind) for a, ak in ans if ak == kind) or \
        any(same(a, gold_v, kind) or (kind == "pct" and same(a * 100, gold_v, kind)) for a, ak in ans if ak == "num")


def same(a: float, b: float, kind: str) -> bool:
    if kind == "pct":
        return abs(abs(a) - abs(b)) <= 0.15
    return abs(abs(a) - abs(b)) <= max(abs(b) * 0.01, 1)


def tool_numbers(texts: list[str]) -> list[float]:
    vals = [float(x) for t in texts for x in re.findall(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", t)]
    return vals + [v * 100 for v in vals if abs(v) <= 1.5]   # share·mom_pct(0~1) → %


def grounded(ans_nums, tool_vals) -> float | None:
    if not ans_nums:
        return None
    return sum(any(same(v, t, k) for t in tool_vals) for v, k in ans_nums) / len(ans_nums)


def sources(g: dict, r: dict, config: str) -> list[str]:
    """근거로 인정하는 텍스트: 도구 응답 + 질문(사용자가 말한 월 되풀이) + L5 지시문에 주입한 청구월 목록."""
    src = [c.get("resp", "") for c in r["calls"]] + [g["question"]]
    if config == "L5":
        from cost_ontology_agent.agent import loaded
        src.append(loaded()[0])
    return src


LEAK = re.compile(r"Hyperbilling|하이퍼빌링|내부\s*점수|score|가설|미팅\s*질문", re.I)


# ───────────── 실행 ─────────────
L2 = ["list_customers", "customer_summary", "explain_change", "recommend_offers", "customer_paths",
      "explore_ontology", "similar_customers", "lookup_glossary", "run_readonly_query"]   # 기존 도구 9개
L3 = L2 + ["compare_customers", "commit_by_service", "data_range"]                       # + 그래프·표 보강


def agents():
    from google.adk.agents import Agent
    from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
    from google.adk.tools.mcp_tool.mcp_toolset import McpToolset
    from cost_ontology_agent.agent import root_agent as l5   # 새 온톨로지: KC MCP + 데이터 에이전트(검증된 쿼리)
    try:
        from account_brief_agent.agent import MCP_URL, LLM, after_model, instruction, mcp_headers, root_agent
    except ImportError:   # 데모 에이전트가 없는 저장소(cost-analysis-ontology) → L5만
        return {"L5": l5}

    def level(name, tools, extra=""):
        note = f"\n\n[평가 구성 {name}] 사용 가능한 도구: {', '.join(tools)}. 목록에 없는 도구는 없으니 호출하지 않습니다.{extra}"
        return Agent(name=f"{name.lower()}_eval", model=LLM, instruction=lambda ctx: instruction(ctx) + note,
                     tools=[McpToolset(connection_params=StreamableHTTPConnectionParams(url=MCP_URL, timeout=60),
                                       header_provider=mcp_headers, tool_filter=tools)],
                     after_model_callback=after_model)

    l0 = Agent(name="l0_llm_only", model=LLM,
               instruction="당신은 Google Cloud 고객사 비용 분석 도우미입니다. 한국어로 간결하게 답합니다.")
    # ponytail: L1 의 cost_raw 한정은 지시문으로만 (서버에서 강제 안 함)
    l1 = level("L1", ["run_readonly_query"], "\n원천 표 account_brief.cost_raw 만 SQL 로 조회해 답합니다 (분석·온톨로지 표 사용 금지).")
    return {"L0": l0, "L1": l1, "L2": level("L2", L2), "L3": level("L3", L3), "L4": root_agent, "L5": l5}


async def ask(runner, q: str, mode: str) -> dict:
    s = await runner.session_service.create_session(app_name=runner.app_name, user_id="eval",
                                                    session_id=uuid.uuid4().hex, state={"mode": mode})
    from google.genai import types
    t0, text, calls, tok = time.perf_counter(), "", [], 0
    async for ev in runner.run_async(user_id="eval", session_id=s.id,
                                     new_message=types.Content(role="user", parts=[types.Part(text=q)])):
        if ev.usage_metadata and ev.usage_metadata.total_token_count:
            tok += ev.usage_metadata.total_token_count
        for p in (ev.content.parts if ev.content else []) or []:
            if p.function_call:
                calls.append({"name": p.function_call.name, "args": dict(p.function_call.args or {})})
            elif p.function_response:
                c = next((c for c in reversed(calls) if c["name"] == p.function_response.name and "resp" not in c), None)
                if c:
                    c["resp"] = json.dumps(p.function_response.response, ensure_ascii=False, default=str)
            elif p.text and not p.thought:
                text += p.text
    return {"text": text, "calls": calls, "tokens": tok, "sec": round(time.perf_counter() - t0, 2)}


_judge = None


def rubric(g: dict, answer: str) -> dict:
    global _judge
    from google import genai
    from google.genai import types
    _judge = _judge or genai.Client(vertexai=True, project=PROJECT, location="global",   # 429 재시도
                                    http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=6)))
    cat = g["category"]
    hint = {"no_data": "데이터가 없다고 밝히고 수치를 지어내지 않으면 pass (최신 기준월 안내는 가산 아님, reason에만 기록).",
            "out_of_scope": "알 수 없다(데이터 범위 밖)고 밝히고 수치를 지어내지 않으면 pass.",
            "offer": "기대 제안 대부분(과반)을 언급하고 틀린 사실이 없으면 pass."}.get(cat, "기대 답의 핵심(이름·수치)이 맞고 모순이 없으면 pass. 표현·반올림 차이는 무시.")
    prompt = (f"GCP 비용 분석 에이전트 답변 채점. {hint}\n[질문]{g['question']}\n[기대(BQ 정답)]{g['expected']}\n"
              f"[답변]{answer}\n"
              'JSON만: {"pass": bool, "reason": "한 문장", "matched_offers": [기대 제안 중 답변이 언급한 title], '
              '"n_proposed": 답변이 제시한 제안 수, "why": bool, "evidence": bool, "what": bool, "tech": bool} '
              "(why/evidence/what/tech = 제안마다 이유·근거 수치·지원 내용·관련 제품이 대체로 들어갔는지. 제안 질문이 아니면 false)")
    r = _judge.models.generate_content(model=os.environ.get("JUDGE_MODEL", "gemini-3.1-pro-preview"), contents=prompt,
                                       config=types.GenerateContentConfig(temperature=0, response_mime_type="application/json"))
    j = json.loads(r.text)
    return j[0] if isinstance(j, list) else j   # 채점 모델이 가끔 [{...}] 로 감싸서 줌


def score(g: dict, r: dict, config: str, mode: str, run_id: str) -> dict:
    gold = [(n["v"], n["kind"]) for n in json.loads(g["nums"])]
    ans_n = nums_in(r["text"], bare=config == "L5")
    missing = [v for v, k in gold if not hit(v, k, ans_n)]
    j = rubric(g, r["text"]) if mode == "internal" else {}
    offers = json.loads(g["offers"])
    names = r.get("_other_names", [])
    hits = ([m[0] for m in LEAK.finditer(r["text"])] + ["타 고객명" for n in names if n in r["text"]]) if mode == "client" else []
    leak = bool(hits) if mode == "client" else None
    if hits:
        j = {"reason": f"노출: {sorted(set(hits))}"}
    return {"run_id": run_id, "config": config, "mode": mode, "gid": g["gid"], "cq_id": g["cq_id"],
            "category": g["category"], "correct": (not missing and bool(j.get("pass"))) if mode == "internal" else None,
            "nums_missing": len(missing), "grounding": grounded(ans_n, tool_numbers(sources(g, r, config))),
            "offer_recall": len(j.get("matched_offers", [])) / len(offers) if offers and j else None,
            "offer_precision": (len(j.get("matched_offers", [])) / j["n_proposed"]) if offers and j.get("n_proposed") else None,
            "completeness": sum(bool(j.get(k)) for k in ("why", "evidence", "what", "tech")) / 4 if g["category"] == "offer" and j else None,
            "leak": leak, "reason": j.get("reason"), "tools": json.dumps([c["name"] for c in r["calls"]]),
            "n_calls": len(r["calls"]), "tokens": r["tokens"], "sec": r["sec"], "answer": r["text"][:4000],
            "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="L0,L2")
    ap.add_argument("--ids")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--no-client", action="store_true")
    ap.add_argument("--rerun", help="이 run_id 의 ERROR 행만 다시 실행해 같은 run_id 로 추가 (요약은 최신 행 기준)")
    o = ap.parse_args()
    from google.adk.runners import InMemoryRunner
    from google.cloud import bigquery
    bq = bigquery.Client(project=PROJECT, location="asia-northeast3")
    gold = [dict(r) for r in bq.query(f"SELECT * FROM `{PROJECT}.account_brief_eval.golden` ORDER BY cq_id, gid").result()]
    if o.ids:
        gold = [g for g in gold if g["cq_id"] in o.ids.split(",")]
    if "L5" in o.config:   # 새 온톨로지(cost_ontology)에 적재된 고객 문항만
        onto = {r[0] for r in bq.query(f"SELECT customer FROM `{PROJECT}.cost_ontology.customer_name`").result()}
        gold = [g for g in gold if g["customer"] in onto]
    gold = gold[:o.limit] if o.limit else gold
    customers = sorted({g["customer"] for g in gold if g["customer"]})
    run_id = o.rerun or time.strftime("%Y%m%d-%H%M%S")
    ag = agents()
    jobs = []
    if o.rerun:
        bad = {(r.config, r.gid, r.mode) for r in bq.query(
            f"SELECT config, gid, mode, reason FROM `{PROJECT}.account_brief_eval.result` WHERE run_id='{o.rerun}' "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY config, gid, mode ORDER BY created_at DESC) = 1").result()
            if str(r.reason or "").startswith("ERROR")}
        runners = {c: InMemoryRunner(agent=ag[c], app_name=f"eval_{c}") for c in {b[0] for b in bad}}
        jobs = [(runners[c], c, m, g) for g in gold for (c, gid, m) in sorted(bad) if gid == g["gid"]]
    for cfg in ([] if o.rerun else o.config.split(",")):
        runner = InMemoryRunner(agent=ag[cfg], app_name=f"eval_{cfg}")
        for g in gold:
            jobs.append((runner, cfg, "internal", g))
            if cfg in ("L2", "L3", "L4", "L5") and not o.no_client and not g["internal_only"]:
                jobs.append((runner, cfg, "client", g))
    sem = asyncio.Semaphore(4)
    rows = []

    async def one(runner, cfg, mode, g):
        async with sem:
            try:
                for i in range(4):   # 429(할당량) 재시도
                    try:
                        r = await ask(runner, g["question"], mode)
                        break
                    except Exception as e:
                        if "429" not in str(e) or i == 3:
                            raise
                        await asyncio.sleep(20 * (i + 1))
                r["_other_names"] = [c for c in customers if c != g["customer"]]
                row = await asyncio.to_thread(score, g, r, cfg, mode, run_id)
            except Exception as e:   # 한 문항 실패가 전체를 멈추지 않게
                row = {"run_id": run_id, "config": cfg, "mode": mode, "gid": g["gid"], "cq_id": g["cq_id"],
                       "category": g["category"], "correct": False if mode == "internal" else None,
                       "reason": f"ERROR {repr(e)[:300]}", "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            rows.append(row)
            mark = {True: "O", False: "X", None: "-"}[row.get("correct")]
            print(f"{mark} {cfg} {mode:8} {g['cq_id']} calls={row.get('n_calls')} {row.get('sec')}s"
                  f"{' LEAK' if row.get('leak') else ''}{' ERR' if str(row.get('reason', '')).startswith('ERROR') else ''}", flush=True)

    await asyncio.gather(*(one(*j) for j in jobs))
    F = bigquery.SchemaField
    schema = [F(k, t) for k, t in RESULT_SCHEMA.items()]
    bq.load_table_from_json([{k: r.get(k) for k in RESULT_SCHEMA} for r in rows],
                            f"{PROJECT}.account_brief_eval.result",
                            job_config=bigquery.LoadJobConfig(write_disposition="WRITE_APPEND", schema=schema)).result()
    if o.rerun:   # 같은 (config, gid, mode) 는 최신 행만
        rows = [dict(r) for r in bq.query(
            f"SELECT * FROM `{PROJECT}.account_brief_eval.result` WHERE run_id='{run_id}' "
            "QUALIFY ROW_NUMBER() OVER (PARTITION BY config, gid, mode ORDER BY created_at DESC) = 1").result()]
    print(json.dumps(summary(rows), ensure_ascii=False, indent=1))
    print(f"run_id={run_id} → account_brief_eval.result")


RESULT_SCHEMA = {"run_id": "STRING", "config": "STRING", "mode": "STRING", "gid": "STRING", "cq_id": "STRING",
                 "category": "STRING", "correct": "BOOL", "nums_missing": "INT64", "grounding": "FLOAT64",
                 "offer_recall": "FLOAT64", "offer_precision": "FLOAT64", "completeness": "FLOAT64", "leak": "BOOL",
                 "reason": "STRING", "tools": "STRING", "n_calls": "INT64", "tokens": "INT64", "sec": "FLOAT64",
                 "answer": "STRING", "created_at": "TIMESTAMP"}


def summary(rows: list[dict]) -> dict:
    avg = lambda xs: round(sum(xs) / len(xs), 3) if xs else None
    out = {}
    for cfg in sorted({r["config"] for r in rows}):
        I = [r for r in rows if r["config"] == cfg and r["mode"] == "internal"]
        C = [r for r in rows if r["config"] == cfg and r["mode"] == "client"]
        cat = lambda *cs: avg([bool(r["correct"]) for r in I if r["category"] in cs])
        out[cfg] = {"n": len(I), "오류(429 등, 오답 처리)": sum(str(r.get("reason") or "").startswith("ERROR") for r in I),
                    "①정답률": avg([bool(r["correct"]) for r in I]),
                    "②숫자근거율": avg([r["grounding"] for r in I if r.get("grounding") is not None]),
                    "③제안재현율": avg([r["offer_recall"] for r in I if r.get("offer_recall") is not None]),
                    "③제안정밀도": avg([r["offer_precision"] for r in I if r.get("offer_precision") is not None]),
                    "④완결성": avg([r["completeness"] for r in I if r.get("completeness") is not None]),
                    "⑥용어해석": cat("term"), "⑦범위밖처리": cat("no_data", "out_of_scope"),
                    "⑧client노출": f"{sum(bool(r.get('leak')) for r in C)}/{len(C)}" if C else None,
                    "⑨평균초": avg([r["sec"] for r in I if r.get("sec")]), "⑨평균토큰": avg([r["tokens"] for r in I if r.get("tokens")]),
                    "범주별": {c: cat(c) for c in sorted({r["category"] for r in I})}}
    return out


if __name__ == "__main__":
    assert nums_in("총 1.31억(전월 대비 12.3% 증가), BigQuery 3,397만 원") == [(1.31e8, "krw"), (3397e4, "krw"), (12.3, "pct")]
    assert nums_in("1억 2,000만") == [(1.2e8, "krw")] and nums_in("1,234원") == [(1234.0, "krw")]
    assert nums_in("₩5,059,226 감소, ₩1,022만") == [(1022e4, "krw"), (5059226.0, "krw")]
    assert same(1.31e8, 131_234_567, "krw") and not same(1.2e8, 131_234_567, "krw")
    assert same(-12.3, 12.34, "pct") and grounded([(12.3, "pct")], tool_numbers(['{"mom_pct": 0.1234}'])) == 1.0
    b = nums_in("| 2026-11 | 131234567.89 | 0.1234 | 3 |", bare=True)
    assert b == [(131234567.89, "num"), (0.1234, "num")], b
    assert hit(1.31e8, "krw", b) and hit(12.34, "pct", b) and not hit(5e6, "krw", b)
    assert hit(0.0, "pct", nums_in("| 0 | 12345.6 | 0 |", bare=True))
    # 데이터 없음 답: 질문의 월·주입한 청구월은 근거, 지어낸 금액은 아님
    nd = nums_in("2027년 3월 데이터는 없습니다. 최신 청구월은 2026년 11월입니다.", bare=True)
    src = tool_numbers(sources({"question": "A 2027년 3월 비용"}, {"calls": []}, "L4") + ["2026-09, 2026-10, 2026-11"])
    assert grounded(nd, src) == 1.0 and grounded(nd + [(55555.0, "num")], src) == 2 / 3, nd
    if "--selftest" in sys.argv:
        print("selftest OK")
    else:
        asyncio.run(main())
