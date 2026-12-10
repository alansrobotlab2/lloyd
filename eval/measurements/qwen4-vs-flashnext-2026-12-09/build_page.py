"""Build bench-chart.html from the scored LiveCodeBench files and the sweep/compare JSON."""
import json, os, statistics
H = os.path.dirname(os.path.abspath(__file__))
WALL = {"flashnext-xhigh": 10353, "flashnext-xhigh-run2": 9708, "flashnext-low": 2849, "flashnext-nothink": 1231,
        "flashnext-none-run2": 1198, "qwen4-fp8-xhigh": 5610, "qwen4-fp8-high": 5718, "qwen4-fp8-low": 4679,
        "qwen4-fp8-off": 117}
if os.path.exists(f"{H}/medium-wall.txt"):
    WALL["flashnext-medium"] = int(open(f"{H}/medium-wall.txt").read())


def arm(name):
    gen = [json.loads(l) for l in open(f"{H}/lcb-gen-{name}.jsonl")]
    ev = [json.loads(l) for l in open(f"{H}/lcb-eval-{name}.jsonl")]
    tok = [g["completion_tokens"] or 0 for g in gen]
    d = {"n": len(ev), "pass": sum(e["pass"] for e in ev), "cut": sum(g["finish"] == "length" for g in gen),
         "p50": int(statistics.median(tok)), "mean": int(sum(tok) / len(tok)), "max": max(tok),
         "wall": WALL.get(name)}
    for k in ("easy", "medium", "hard"):
        d[k] = sum(e["pass"] for e in ev if e["difficulty"] == k)
    return d


ROWS = [("Flash-Next", "xhigh", ["flashnext-xhigh", "flashnext-xhigh-run2"]),
        ("Flash-Next", "medium", ["flashnext-medium"]),
        ("Flash-Next", "low", ["flashnext-low"]),
        ("Flash-Next", "off", ["flashnext-nothink", "flashnext-none-run2"]),
        ("Qwen4 FP8", "xhigh", ["qwen4-fp8-xhigh"]),
        ("Qwen4 FP8", "high", ["qwen4-fp8-high"]),
        ("Qwen4 FP8", "low", ["qwen4-fp8-low"]),
        ("Qwen4 FP8", "off", ["qwen4-fp8-off"])]
arms = []
for model, level, files in ROWS:
    runs = [arm(f) for f in files if os.path.exists(f"{H}/lcb-eval-{f}.jsonl")]
    if runs:
        arms.append({"model": model, "level": level, "runs": runs})


def sweep(f):
    best = {}
    for r in json.load(open(f"{H}/{f}")):
        c = r["conc"]
        if c not in best or r["agg_tps"] > best[c]["agg_tps"]:
            best[c] = r
    return [best[c] for c in sorted(best)]


def pre(f):
    d = json.load(open(f"{H}/{f}"))
    p = [x for x in d["prefill"] if "prefill_tps" in x]
    m = [x for x in d["maxctx"] if "ttft_s" in x][0]
    return {"prefill_tps": round(statistics.median(x["prefill_tps"] for x in p)),
            "ttft_71k": round([x for x in p if x["prompt_tokens"] > 60000][0]["ttft_s"], 1),
            "ttft_254k": round(m["ttft_s"], 1), "max_prompt": m["prompt_tokens"]}


data = {"arms": arms,
        "speed": {"Flash-Next": {"sweep": sweep("sweep-flashnext.json"), **pre("compare-flashnext-run2.json"),
                                 "kv_tokens": 840330, "draft": 3},
                  "Qwen4 FP8": {"sweep": sweep("sweep-qwen4-fp8.json"), **pre("compare-qwen4-fp8.json"),
                                "kv_tokens": 3422236, "draft": 3}}}
html = open(f"{H}/bench-template.html").read().replace("/*DATA*/null", json.dumps(data))
open(f"{H}/bench-chart.html", "w").write(html)
for a in arms:
    print(a["model"], a["level"], [(r["pass"], r["n"]) for r in a["runs"]])
