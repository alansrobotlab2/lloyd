"""LiveCodeBench v6 generation: one attempt per problem per arm.
usage: lcb_gen.py <port> <model> <conc> <arm>..."""
import json, sys, time, threading, urllib.request, urllib.error, os, queue
HERE = os.path.dirname(os.path.abspath(__file__))
port, model, conc, arms = int(sys.argv[1]), sys.argv[2], int(sys.argv[3]), sys.argv[4:]
# Sampling per the Qwen model cards (both cards give the same two sets).
THINK = {"temperature": 1.0, "top_p": 0.95, "top_k": 20}
PLAIN = {"temperature": 0.7, "top_p": 0.8, "top_k": 20, "presence_penalty": 1.5}
ARMS = {  # arm -> extra request fields
    "nothink": {"chat_template_kwargs": {"enable_thinking": False}, **PLAIN},   # Flash-Next
    "off": {"reasoning_effort": "none", **PLAIN},                                # Qwen4
    "low": {"reasoning_effort": "low", **THINK}, "medium": {"reasoning_effort": "medium", **THINK},
    "high": {"reasoning_effort": "high", **THINK}, "xhigh": {"reasoning_effort": "xhigh", **THINK},
}
MAXTOK = int(os.environ.get("LCB_MAXTOK", "32000"))
ONLY = set(open(os.environ["LCB_ONLY"]).read().split()) if os.environ.get("LCB_ONLY") else None
TAG = os.environ.get("LCB_TAG", "")
LABEL = os.environ.get("LCB_LABEL", model)
SYS = ("You are an expert Python programmer. You will be given a question (problem specification) and will "
       "generate a correct Python program that matches the specification and passes all tests.")


def prompt(r):
    p = f"### Question:\n{r['question_content']}\n\n"
    if r["starter_code"]:
        p += ("### Format: You will use the following starter code to write the solution to the problem and "
              f"enclose your code within delimiters.\n```python\n{r['starter_code']}\n```\n\n")
    else:
        p += ("### Format: Read the inputs from stdin solve the problem and write the answer to stdout (do not "
              "directly test on the sample inputs). Enclose your code within delimiters as follows. Ensure that "
              "when the python program runs, it reads the inputs, runs the algorithm and writes output to STDOUT."
              "\n```python\n# YOUR CODE HERE\n```\n\n")
    return p + "### Answer: (use the provided format with backticks)\n\n"


probs = [json.loads(l) for l in open(f"{HERE}/lcb-data/test6.jsonl")]
if ONLY:
    probs = [r for r in probs if r["question_id"] in ONLY]
for arm in arms:
    out = f"{HERE}/lcb-gen-{LABEL}-{arm}{TAG}.jsonl"
    done = set()
    if os.path.exists(out):   # keep only rows that got an answer from the engine; drop error/aborted rows
        keep = [l for l in open(out) if json.loads(l).get("finish") in ("stop", "length")]
        open(out, "w").writelines(keep)
        done = {json.loads(l)["question_id"] for l in keep}
    q = queue.Queue()
    for r in probs:
        if r["question_id"] not in done:
            q.put(r)
    lock = threading.Lock()
    t_arm = time.time()

    def work():
        while True:
            try:
                r = q.get_nowait()
            except queue.Empty:
                return
            body = {"model": model, "max_tokens": MAXTOK, "priority": 1,
                    "messages": [{"role": "system", "content": SYS}, {"role": "user", "content": prompt(r)}],
                    **ARMS[arm]}
            row = {"question_id": r["question_id"], "arm": arm, "model": model}
            for attempt in range(40):   # an engine that is down or restarting is waited out, never recorded
                t = time.time()
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                                 data=json.dumps(body).encode(),
                                                 headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=10800) as resp:
                        j = json.loads(resp.read())
                    m = j["choices"][0]["message"]
                    u = j.get("usage") or {}
                    row.update(content=m.get("content") or "",
                               reasoning_chars=len(m.get("reasoning") or m.get("reasoning_content") or ""),
                               completion_tokens=u.get("completion_tokens"), prompt_tokens=u.get("prompt_tokens"),
                               reasoning_tokens=(u.get("completion_tokens_details") or {}).get("reasoning_tokens"),
                               finish=j["choices"][0].get("finish_reason"))
                    break
                except urllib.error.HTTPError as e:
                    msg = e.read()[:300].decode("utf-8", "replace")
                    if e.code == 400:
                        row.update(content="", error=f"HTTP 400: {msg}", finish="rejected"); break
                    time.sleep(30)
                except Exception as e:
                    row["last_error"] = f"{type(e).__name__}: {e}"[:200]
                    time.sleep(30)
            if "finish" not in row:
                continue   # never answered: leave it for a resume
            if row.get("finish") not in ("stop", "length"):
                print("no answer:", row["question_id"], row.get("error") or row.get("finish"), flush=True)
                continue
            row["seconds"] = round(time.time() - t, 2)
            with lock:
                open(out, "a").write(json.dumps(row) + "\n")

    th = [threading.Thread(target=work) for _ in range(conc)]
    for t in th:
        t.start()
    for t in th:
        t.join()
    print(f"{LABEL} {arm} done in {time.time()-t_arm:.0f}s", flush=True)
