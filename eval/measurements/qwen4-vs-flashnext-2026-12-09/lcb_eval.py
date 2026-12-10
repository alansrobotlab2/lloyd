"""Score lcb-gen-*.jsonl against LiveCodeBench hidden tests; model code runs in bubblewrap, no network.
usage: lcb_eval.py <gen-file>...   -> lcb-eval-<same>.jsonl (resumable) and a summary table."""
import base64, io, json, os, pickle, re, shutil, subprocess, sys, tempfile, zlib
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))


class _NoGlobals(pickle.Unpickler):
    def find_class(self, m, n):
        raise pickle.UnpicklingError(f"refused {m}.{n}")


def tests_of(r):
    priv = json.loads(_NoGlobals(io.BytesIO(zlib.decompress(base64.b64decode(r["private_test_cases"])))).load())
    return json.loads(r["public_test_cases"]) + priv


PROBS = {}
for line in open(f"{HERE}/lcb-data/test6.jsonl"):
    r = json.loads(line)
    PROBS[r["question_id"]] = r

HEADER = ("import sys, os, math, re, itertools, functools, collections, heapq, bisect, string, random, operator, json\n"
          "from typing import *\nfrom collections import *\nfrom functools import *\nfrom itertools import *\n"
          "from heapq import *\nfrom bisect import *\nfrom math import *\nfrom string import *\n"
          "from operator import *\nimport copy, decimal, fractions, statistics\n"
          "sys.setrecursionlimit(1 << 20)\n")

# Runs INSIDE the sandbox: one subprocess per test, 6 s each, stop at the first failure.
RUNNER = r'''
import json, subprocess, sys, resource
tests = json.load(open("tests.json")); meta = json.load(open("meta.json"))
def lim():
    resource.setrlimit(resource.RLIMIT_AS, (4 << 30, 4 << 30))
def close(a, b):
    ta, tb = a.split(), b.split()
    if ta == tb: return True
    if len(ta) != len(tb): return False
    try:
        return all(x == y or abs(float(x) - float(y)) <= 1e-6 * max(1.0, abs(float(y))) for x, y in zip(ta, tb))
    except ValueError:
        return False
res = {"passed": 0, "total": len(tests), "fail": None}
for i, t in enumerate(tests):
    try:
        if t["testtype"] == "stdin":
            p = subprocess.run([sys.executable, "-I", "sol.py"], input=t["input"], capture_output=True, text=True, timeout=6, preexec_fn=lim)
            ok = p.returncode == 0 and close(p.stdout, t["output"])
            why = "runtime_error" if p.returncode else "wrong_answer"
        else:
            p = subprocess.run([sys.executable, "-I", "harness.py", str(i)], capture_output=True, text=True, timeout=6, preexec_fn=lim)
            ok = p.returncode == 0 and p.stdout.strip().endswith("__OK__")
            why = "runtime_error" if p.returncode else "wrong_answer"
    except subprocess.TimeoutExpired:
        ok, why = False, "timeout"
    if not ok:
        res["fail"] = why; res["at"] = i; break
    res["passed"] += 1
print("@@RESULT@@" + json.dumps(res))
'''

HARNESS = r'''
import json, sys
src = open("sol.py").read()
g = {"__name__": "sol"}
exec(compile(src, "sol.py", "exec"), g)
tests = json.load(open("tests.json")); meta = json.load(open("meta.json"))
t = tests[int(sys.argv[1])]
args = [json.loads(line) for line in t["input"].split("\n") if line.strip()]
out = getattr(g["Solution"](), meta["func_name"])(*args)
exp = json.loads(t["output"])
if isinstance(out, tuple): out = list(out)
ok = out == exp
if not ok and isinstance(out, float) and isinstance(exp, (int, float)):
    ok = abs(out - exp) <= 1e-6 * max(1.0, abs(exp))
print("__OK__" if ok else "__WRONG__")
'''


def extract(text):
    blocks = re.findall(r"```(?:python|py|Python)?\s*\n(.*?)```", text or "", re.S)
    return blocks[-1] if blocks else ""


def score(row):
    r = PROBS[row["question_id"]]
    base = {"question_id": row["question_id"], "difficulty": r["difficulty"], "platform": r["platform"]}
    code = extract(row.get("content"))
    if not code.strip():
        return {**base, "pass": False, "fail": "no_code" if not row.get("error") else "gen_error"}
    d = tempfile.mkdtemp(prefix="lcb-", dir=f"{HERE}/lcb-work")
    try:
        open(f"{d}/sol.py", "w").write(HEADER + code)
        json.dump(tests_of(r), open(f"{d}/tests.json", "w"))
        json.dump(json.loads(r["metadata"] or "{}"), open(f"{d}/meta.json", "w"))
        open(f"{d}/runner.py", "w").write(RUNNER)
        open(f"{d}/harness.py", "w").write(HARNESS)
        cmd = ["bwrap", "--unshare-all", "--die-with-parent", "--ro-bind", "/usr", "/usr",
               "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib", "/lib64", "--symlink", "usr/bin", "/bin",
               "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--ro-bind", d, "/work", "--chdir", "/work",
               "/usr/bin/python3", "-I", "runner.py"]
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=400)
            m = re.search(r"@@RESULT@@(.*)", p.stdout)
            res = json.loads(m.group(1)) if m else {"passed": 0, "total": 0, "fail": "harness:" + p.stderr[-200:]}
        except subprocess.TimeoutExpired:
            res = {"passed": 0, "total": 0, "fail": "harness_timeout"}
        return {**base, "pass": res["fail"] is None and res["total"] > 0, **res}
    finally:
        shutil.rmtree(d, ignore_errors=True)   # a directory this function created


os.makedirs(f"{HERE}/lcb-work", exist_ok=True)
for gen in sys.argv[1:]:
    out = gen.replace("lcb-gen-", "lcb-eval-")
    rows = [json.loads(l) for l in open(gen)]
    done = {json.loads(l)["question_id"] for l in open(out)} if os.path.exists(out) else set()
    todo = [x for x in rows if x["question_id"] not in done]
    with ThreadPoolExecutor(10) as ex, open(out, "a") as f:
        for res in ex.map(score, todo):
            f.write(json.dumps(res) + "\n"); f.flush()
    ev = [json.loads(l) for l in open(out)]
    by = {}
    for e in ev:
        by.setdefault(e["difficulty"], []).append(e["pass"])
    tok = [x.get("completion_tokens") or 0 for x in rows]
    fails = {}
    for e in ev:
        if not e["pass"]:
            k = (e.get("fail") or "?").split(":")[0]
            fails[k] = fails.get(k, 0) + 1
    parts = " ".join(f"{k}={sum(v)}/{len(v)}" for k, v in sorted(by.items()))
    print(f"{os.path.basename(gen):38} pass {sum(e['pass'] for e in ev)}/{len(ev)}  {parts}  "
          f"median tok={sorted(tok)[len(tok)//2]} total tok={sum(tok)}  fails={fails}", flush=True)
