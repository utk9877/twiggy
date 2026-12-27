"""Run a typical ordering conversation against /api/chat and print per-turn latency, LLM calls and tokens.

Usage: python scripts/bench_chat.py http://localhost:8000   (uses a throwaway /api/eval/token user)
"""
import json, sys, time, httpx
BASE = sys.argv[1]
TURNS = ["paneer biryani for two", "add the first one", "place the order", "yes", "track my order"]
c = httpx.Client(base_url=BASE, timeout=180)
tok = c.post("/api/eval/token", json={"diet": "veg", "allergens": [], "city": "Bengaluru", "budget": 2000}).json()["token"]
H = {"authorization": f"Bearer {tok}"}
conv = f"bench{int(time.time())}"
tot = {"ms": 0, "llm": 0, "tok": 0, "wait": 0}
for msg in TURNS:
    t0 = time.perf_counter(); first = None; done = {}; text = ""; tools = []
    with c.stream("POST", "/api/chat", headers=H, json={"message": msg, "conversation_id": conv}) as r:
        for line in r.iter_lines():
            if not line.startswith("data:"): continue
            d = json.loads(line[5:])
            if d["type"] == "text":
                text += d["delta"]
                if first is None: first = time.perf_counter() - t0
            elif d["type"] == "tool_call": tools.append(d["name"])
            elif d["type"] == "retract": text = ""
            elif d["type"] == "error": text += f" [ERROR {d.get('message','')[:80]}]"
            elif d["type"] == "done": done = d
    ms = (time.perf_counter() - t0) * 1000
    tk = done.get("prompt_tokens", 0) + done.get("completion_tokens", 0)
    tot["ms"] += ms; tot["llm"] += done.get("llm_calls", 0); tot["tok"] += tk; tot["wait"] += done.get("rate_limit_wait_s", 0)
    print(f"{msg!r:28} {ms/1000:6.2f}s first-text {first or 0:5.2f}s llm={done.get('llm_calls')} tok={tk:5d} wait={done.get('rate_limit_wait_s')}s tools={tools} models={done.get('models')}")
    print("     ", text.replace("\n", " ")[:150])
print(f"TOTAL {tot['ms']/1000:.1f}s  llm_calls={tot['llm']}  tokens={tot['tok']}  rate-limit wait={tot['wait']:.1f}s")
