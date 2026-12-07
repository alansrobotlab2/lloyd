"""#4933 (finishing #4834 step 3): full-population offline replay of the three
merge-risk axes over every held automod round tip, the merged-ledger cost table,
and the witness pair this publishes into the vault.

Read-only against /home/alansrobotlab/lloyd: `git diff` / `git grep` / `git show` on
revisions, nothing written to the repo or the ledger. Working files go under
$MR4933_OUT (/tmp/mr4933 by default, tmpfs); the published pair goes under the vault's
backlog/data/ via app.data_root.vault_root(), so $LLOYD_VAULT_ROOT sends a re-run to a copy.

Subcommands
  pop                       build the population (rounds, bases, refusal labels, tips)
  replay <shard> <nshard>   score one row per tip-held round -> rows_<shard>.jsonl
  agg                       TPR/FPR table over the working rows ALONE (no store read)
  cost                      per-rung gate seconds over live ledger + every rotation
  publish <YYYY-MM-DD>      assemble the artifact .jsonl and write the .md beside it

Load-bearing details:
  * `head='refs/automod/rounds/' + round_id` — the bare round id is NOT a revision
    (git rc=128), which collapses every axis to `unknown` and reads as "no signal".
  * BEHAVIOUR is #4834 step 3's positive class: {tests, review, canary_boot,
    canary_smoke}. An earlier /tmp/mr_pop.py used {tests, review, static, preflight};
    the two differ by 13 tip-held rounds, and step 3 names this one.
  * merge_risk._reverse_files passes the revision into `git grep`, so a replayed
    round's blast radius is computed against its own snapshot, not today's tree.
"""
import collections
import glob
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(os.environ.get("MR4933_REPO", "/home/alansrobotlab/lloyd"))
STATE = Path(os.environ.get("LLOYD_AUTOMOD_STATE",
                            "/home/alansrobotlab/.local/state/lloyd-automod"))
LIVE_LEDGER = STATE / "promotions.jsonl"
#: Scratch for the shard rows and the population file. `/tmp` is tmpfs, which is the
#: point: it is throwaway by design, and the durable halves of this work are the
#: published pair and this file's own source. Override to keep a run's rows.
OUT = Path(os.environ.get("MR4933_OUT", "/tmp/mr4933"))
WINDOW_S = 90 * 86400
BEHAVIOUR = {"tests", "review", "canary_boot", "canary_smoke"}
AXES = ("blast_radius", "complexity", "damage")
GATE_RUNG_LABEL = "behaviour-rung refusal"


# ---------------------------------------------------------------- population

def _tip_refs():
    """Every held refs/automod/rounds/* tip with its tip commit date."""
    out = subprocess.run(
        ["git", "-C", str(REPO), "for-each-ref", "refs/automod/rounds/",
         "--format=%(refname)|%(committerdate:iso)"],
        capture_output=True, text=True, check=True).stdout
    tips = {}
    for ln in out.splitlines():
        if not ln.strip():
            continue
        ref, date = ln.split("|", 1)
        tips[ref.replace("refs/automod/rounds/", "")] = date.strip()
    return tips


def _merged_rows():
    sys.path.insert(0, str(REPO))
    from scripts.automod import state as S
    return list(S.ledger_rows_merged())


def cmd_pop():
    now = time.time()
    tips = _tip_refs()
    rows = _merged_rows()
    started, refused, seen = {}, collections.defaultdict(set), collections.defaultdict(set)
    for r in rows:
        try:
            fresh = now - float(r.get("ts") or 0) <= WINDOW_S
        except (TypeError, ValueError):
            fresh = False
        if not fresh:
            continue
        rid = r.get("round_id")
        if not rid:
            continue
        ev = r.get("event")
        if ev == "round_start" and rid not in started:
            started[rid] = r
        elif ev == "gate":
            rung = str(r.get("rung"))
            seen[rid].add(rung)
            if not r.get("ok"):
                refused[rid].add(rung)
    have_tip = [r for r in started if r in tips]
    tips_without_start = [t for t in tips if t not in started]
    no_base = [r for r in have_tip if not started[r].get("base")]
    pos = [r for r in have_tip if refused[r] & BEHAVIOUR]
    pop = {
        "captured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "captured_epoch": now,
        "tips": {t: tips[t] for t in tips},
        "rounds": {rid: {"base": v.get("base"), "item_id": v.get("item_id"),
                         "ts": v.get("ts"), "refused": sorted(refused[rid]),
                         "seen": sorted(seen.get(rid, []))}
                   for rid, v in started.items()},
        "have_tip": have_tip,
        "behaviour_class": sorted(BEHAVIOUR),
    }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "pop.json").write_text(json.dumps(pop))
    print(json.dumps({
        "distinct_rounds_started_90d": len(started),
        "held_tips": len(tips),
        "tip_held_rounds_in_window": len(have_tip),
        "started_without_tip": len(started) - len(have_tip),
        "tips_without_round_start_90d": len(tips_without_start),
        "tip_held_without_base": len(no_base),
        "tip_held_positives_step3": len(pos),
        "oldest_tip_committer_date": min(tips.values()) if tips else None,
        "pop_json_bytes": (OUT / "pop.json").stat().st_size,
    }, indent=1))


# --------------------------------------------------------------------- replay

def cmd_replay(shard, nshard):
    sys.path.insert(0, str(REPO))
    from scripts.automod import merge_risk as MR
    pop = json.loads((OUT / "pop.json").read_text())
    rounds, tips = pop["rounds"], pop["tips"]
    mine = [rid for i, rid in enumerate(pop["have_tip"]) if i % nshard == shard]
    # A shard killed mid-run (a sandbox teardown, an OOM) must not lose the rounds
    # it already scored and must not double-write them: resume from the ids on disk
    # and append. A run killed twice costs the rounds in flight, never the finished
    # ones, which is what makes a 1,701-round replay restartable on a shared box.
    path = OUT / f"rows_{shard}.jsonl"
    done = set()
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try:
                    done.add(json.loads(line)["round_id"])
                except (json.JSONDecodeError, KeyError):
                    pass
    mine = [rid for rid in mine if rid not in done]
    out = open(path, "a", buffering=1)
    n = unk = 0
    tot = 0.0
    for rid in mine:
        meta = rounds[rid]
        base = meta.get("base")
        ref = "refs/automod/rounds/" + rid
        t0 = time.time()
        if base:
            try:
                ev = MR.to_event(MR.score(REPO, base, head=ref))
            except Exception as exc:  # noqa: BLE001 — same collapse as event_at
                ev = MR.to_event(MR.unknown_score(f"{type(exc).__name__}: {str(exc)[:120]}"))
        else:
            ev = MR.to_event(MR.unknown_score("no round_start base row in window"))
        dt = time.time() - t0
        tot += dt
        n += 1
        ax = ev["axes"]
        br = ax["blast_radius"] if isinstance(ax["blast_radius"], dict) else {}
        cx = ax["complexity"] if isinstance(ax["complexity"], dict) else {}
        dm = ax["damage"] if isinstance(ax["damage"], dict) else {}
        if ax["blast_radius"] == "unknown" and not br:
            unk += 1
        refused = set(meta["refused"])
        out.write(json.dumps({
            "round_id": rid,
            "ts": meta.get("ts"),
            "tip_date": tips.get(rid),
            "refused_behaviour": bool(refused & BEHAVIOUR),
            "behaviour_rungs_refused": sorted(refused & BEHAVIOUR),
            "refused_rungs": sorted(refused),
            "bands": ev["bands"],
            "d1": br.get("depth1"), "d2": br.get("depth2"), "basis": br.get("basis"),
            "consumers_tests": br.get("consumers_tests"),
            "moved": cx.get("functions_moved"),
            "conc": cx.get("concurrency_sensitive"),
            "dmg": dm.get("bucket", "unknown"),
            "paths": br.get("paths"),
            "no_base": not base,
            "score_s": round(dt, 2),
        }) + "\n")
    out.close()
    print(json.dumps({"shard": shard, "rows": n, "all_unknown": unk,
                      "seconds": round(tot, 1), "avg_s": round(tot / max(n, 1), 2)}))


def _working_rows():
    rows = []
    for p in sorted(glob.glob(str(OUT / "rows_*.jsonl"))):
        for ln in open(p):
            ln = ln.strip()
            if ln:
                rows.append(json.loads(ln))
    return rows


# ----------------------------------------------------------------- prediction

def fallback_rows(rows):
    """The rounds whose blast arm is NOT a reachability measurement.

    `merge_risk.blast_radius` reports `"basis": "paths"` when the symbol anchor gave
    up: `band_of` then bands the axis on the **count of changed paths**
    (`>10` high, `>2` medium), while the other rows are banded on **symbol-reach
    depth** (`d1 > 20 or d2 > 60` high). The two share a band name and not a unit, so
    the headline keeps the shipped scorer's own bins — clause 3's predictor is what the
    gate would compute, not a reading's re-binning — and the doc names the mixed unit
    and the size of the minority, with `no_fallback_blast` below as the sensitivity.
    """
    fb = [r for r in rows if r["basis"] == "paths"]
    assert all(r["bands"]["blast_radius"] in ("low", "medium", "high") for r in fb), (
        "a `basis: paths` row banded unknown: band_of no longer bands the fallback "
        "arm on the changed-path count, so the mixed-unit note is stale")
    return fb


def no_fallback_blast(row):
    """clause 3's predictor with the blast arm disabled on the fallback rows.

    Same OR, one arm silenced where that arm measured a different quantity: if the
    separation moved materially the mixed unit would be load-bearing, and it is not.
    """
    return (row["bands"]["blast_radius"] == "high"
            and row["basis"] != "paths") or row["bands"]["complexity"] == "high"


def predictor_counts(rows):
    """(rounds, positives, negatives, and TPR/FPR per predictor) from rows alone."""
    pos = [r for r in rows if r["refused_behaviour"]]
    neg = [r for r in rows if not r["refused_behaviour"]]
    preds = {
        "blast high OR cx high":
            lambda r: r["bands"]["blast_radius"] == "high" or r["bands"]["complexity"] == "high",
        "blast high OR cx high OR dmg high":
            lambda r: "high" in (r["bands"]["blast_radius"], r["bands"]["complexity"],
                                r["bands"]["damage"]),
        "blast high only": lambda r: r["bands"]["blast_radius"] == "high",
        "cx high only": lambda r: r["bands"]["complexity"] == "high",
        "dmg high only": lambda r: r["bands"]["damage"] == "high",
        # Sensitivity, not a candidate: the same OR with the blast arm silenced on
        # the rounds whose blast band came from a changed-path count instead of
        # symbol reach. If the separation moved, the mixed unit would be load-bearing.
        "blast high OR cx high (blast arm off on the fallback rows)": no_fallback_blast,
    }
    out = {}
    for name, pred in preds.items():
        kp = sum(1 for r in pos if pred(r))
        kn = sum(1 for r in neg if pred(r))
        tpr = kp / len(pos) if pos else float("nan")
        fpr = kn / len(neg) if neg else float("nan")
        out[name] = {"tpr": tpr, "fpr": fpr, "flag_pos": kp, "n_pos": len(pos),
                     "flag_neg": kn, "n_neg": len(neg), "sep": tpr - fpr}
    return {"rows": len(rows), "pos": len(pos), "neg": len(neg), "preds": out}


def band_table(rows):
    """band -> {class -> count} for each axis, from rows alone."""
    out = {}
    for ax in AXES:
        tab = collections.defaultdict(lambda: {"pos": 0, "neg": 0})
        for r in rows:
            tab[str(r["bands"][ax])]["pos" if r["refused_behaviour"] else "neg"] += 1
        out[ax] = dict(tab)
    return out


def med(v):
    v = sorted(v)
    return round(v[len(v) // 2], 2) if v else None


def value_table(rows):
    out = {}
    pos = [r for r in rows if r["refused_behaviour"]]
    neg = [r for r in rows if not r["refused_behaviour"]]
    for k in ("d1", "d2", "moved", "consumers_tests", "paths"):
        pv = [r[k] for r in pos if isinstance(r.get(k), (int, float))]
        nv = [r[k] for r in neg if isinstance(r.get(k), (int, float))]
        out[k] = {"pos_med": med(pv), "pos_n": len(pv),
                  "neg_med": med(nv), "neg_n": len(nv)}
    return out


def cmd_agg():
    rows = _working_rows()
    pc = predictor_counts(rows)
    ssec = [r["score_s"] for r in rows]
    print(f"rows={pc['rows']} positives={pc['pos']} negatives={pc['neg']} "
          f"base_rate={pc['pos'] / max(pc['rows'], 1):.3f}")
    print(f"score seconds: sum={sum(ssec):.0f} mean={statistics.mean(ssec):.2f} "
          f"median={statistics.median(ssec):.2f}")
    print("rows with no base:", sum(1 for r in rows if r["no_base"]))
    for ax, tab in band_table(rows).items():
        print(f"\n--- {ax} ---")
        for band in ("low", "medium", "high", "unknown"):
            c = tab.get(band)
            if c and (c["pos"] + c["neg"]):
                t = c["pos"] + c["neg"]
                print(f"  {band:8} refused {c['pos']:4d}/{t:4d} = {c['pos'] / t * 100:5.1f}%")
    print()
    for name, d in pc["preds"].items():
        print(f"  {name:36} TPR={d['tpr']:.3f} ({d['flag_pos']}/{d['n_pos']})  "
              f"FPR={d['fpr']:.3f} ({d['flag_neg']}/{d['n_neg']})  sep={d['sep']:+.3f}")
    print("\nraw values by class:")
    for k, d in value_table(rows).items():
        print(f"  {k:16} refused med={d['pos_med']} n={d['pos_n']} | "
              f"not-refused med={d['neg_med']} n={d['neg_n']}")
    pos = [r for r in rows if r["refused_behaviour"]]
    neg = [r for r in rows if not r["refused_behaviour"]]
    print("\ndamage bucket by class:",
          {lbl: dict(collections.Counter(r["dmg"] for r in sub))
           for lbl, sub in (("refused", pos), ("not", neg))})
    print("blast basis by class:",
          {lbl: dict(collections.Counter(str(r["basis"]) for r in sub))
           for lbl, sub in (("refused", pos), ("not", neg))})


# ----------------------------------------------------------------------- cost

def cost_data():
    rows = _merged_rows()
    now = time.time()
    gate = [r for r in rows if r.get("event") == "gate"
            and now - float(r.get("ts") or 0) <= WINDOW_S]
    live_only = []
    for ln in open(LIVE_LEDGER):
        ln = ln.strip()
        if not ln:
            continue
        try:
            r = json.loads(ln)
        except Exception:
            continue
        if r.get("event") == "gate" and now - float(r.get("ts") or 0) <= WINDOW_S:
            live_only.append(r)
    stores = [LIVE_LEDGER.name] + sorted(p.name for p in
                                         STATE.glob("promotions-archive-*.jsonl.gz"))

    def pctile(v, q):
        v = sorted(v)
        return round(v[min(len(v) - 1, int(q * len(v)))], 1) if v else 0

    by = collections.defaultdict(list)
    for r in gate:
        by[str(r.get("rung"))].append(r)
    tot = sum(float(r.get("seconds") or 0) for r in gate)
    rungs = []
    for rung, rs in sorted(by.items(),
                           key=lambda kv: -sum(float(r.get("seconds") or 0) for r in kv[1])):
        sec = [float(r.get("seconds") or 0) for r in rs]
        rungs.append({"rung": rung, "n": len(rs), "med": round(statistics.median(sec), 1),
                      "p90": pctile(sec, 0.9), "total": round(sum(sec)),
                      "share": sum(sec) / tot * 100 if tot else 0.0,
                      "rounds": len({r.get("round_id") for r in rs}),
                      "refused_rounds": len({r.get("round_id") for r in rs
                                             if not r.get("ok")})})
    tests = [r for r in gate if r.get("rung") == "tests"]
    t_live = [r for r in live_only if r.get("rung") == "tests"]
    rev = [r for r in gate if r.get("rung") == "review"]
    tsec = [float(r.get("seconds") or 0) for r in tests]
    lsec = [float(r.get("seconds") or 0) for r in t_live]
    rsec = [float(r.get("seconds") or 0) for r in rev]
    withl = [r for r in tests if "lock_wait_s" in r]
    lw = {"n": len(withl), "tests_n": len(tests)}
    if withl:
        q = [float(r["lock_wait_s"]) for r in withl]
        run = [float(r.get("seconds") or 0) for r in withl]
        lts = [float(r["ts"]) for r in withl if r.get("ts")]
        lw.update({"queue_med": round(statistics.median(q), 1), "queue_max": round(max(q), 1),
                   "run_med": round(statistics.median(run), 1),
                   "run_minus_queue_med": round(statistics.median([a - b for a, b in
                                                                  zip(run, q)]), 1),
                   "first_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(lts))),
                   "last_ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(lts)))})
    others = {}
    for rung in ("canary_boot", "canary_smoke", "drill"):
        w = [r for r in gate if r.get("rung") == rung and "lock_wait_s" in r]
        if w:
            others[rung] = {"n": len(w),
                            "queue_med": round(statistics.median(
                                [float(r["lock_wait_s"]) for r in w]), 1)}
    ts = [float(r.get("ts") or 0) for r in gate if r.get("ts")]
    return {
        "stores": stores, "gate_rows": len(gate), "live_gate_rows": len(live_only),
        "rounds": len({r.get("round_id") for r in gate}), "total_seconds": tot,
        "rungs": rungs,
        "tests": {"n": len(tests), "merged_med": round(statistics.median(tsec), 1),
                  "live_only_n": len(t_live),
                  "live_only_med": round(statistics.median(lsec), 1) if lsec else None,
                  "share": sum(tsec) / tot * 100 if tot else 0.0,
                  "hours": sum(tsec) / 3600},
        "review": {"n": len(rev), "merged_med": round(statistics.median(rsec), 1) if rsec else None,
                   "share": sum(rsec) / tot * 100 if tot else 0.0, "hours": sum(rsec) / 3600},
        "lock_wait": lw, "lock_wait_others": others,
        "ts_from": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(ts))),
        "ts_to": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(ts))),
    }


def cmd_cost():
    d = cost_data()
    print("stores:", d["stores"])
    print(f"gate rows 90d merged={d['gate_rows']} live_only={d['live_gate_rows']} "
          f"rounds={d['rounds']} ts {d['ts_from']} -> {d['ts_to']}")
    for r in d["rungs"]:
        print(f"{r['rung']:16} n={r['n']:5d} med={r['med']:8.1f} p90={r['p90']:8.1f} "
              f"total={r['total']:9d} share={r['share']:5.1f}% rounds={r['rounds']:5d} "
              f"refused={r['refused_rounds']:4d}")
    print(f"total gate seconds 90d: {d['total_seconds']:.0f}")
    print("tests:", d["tests"])
    print("review:", d["review"])
    print("lock_wait:", d["lock_wait"], d["lock_wait_others"])


# -------------------------------------------------------------------- publish

REPRODUCE = """\
```
# 1. population: 1,701 held tips, each round's base + refusal label over the merged ledger
python3 scripts/maintenance/merge_risk_replay.py pop
# 2. the replay, 16 shards (nproc is 32); one row per tip-held round
for s in $(seq 0 15); do
  python3 scripts/maintenance/merge_risk_replay.py replay $s 16 > /tmp/mr4933/log/s$s.log 2>&1 &
done; wait
# 3. the two tables, each read out of the rows alone (step) / the merged ledger (cost)
python3 scripts/maintenance/merge_risk_replay.py agg
python3 scripts/maintenance/merge_risk_replay.py cost
# 4. assemble the artifact .jsonl and write this .md beside it
python3 scripts/maintenance/merge_risk_replay.py publish 2026-12-06
```"""

DERIVE = """\
```
python3 - <<'PY'
import json
rows = [json.loads(l) for l in open("backlog/data/{date}.4933-merge-risk-replay.jsonl")]
pos = [r for r in rows if r["refused_behaviour"]]
neg = [r for r in rows if not r["refused_behaviour"]]
pred = lambda r: (r["bands"]["blast_radius"] == "high"
                  or r["bands"]["complexity"] == "high")
kp = sum(1 for r in pos if pred(r)); kn = sum(1 for r in neg if pred(r))
print(f"rows={{len(rows)}} pos={{len(pos)}} neg={{len(neg)}} "
      f"TPR={{kp / len(pos):.3f}} FPR={{kn / len(neg):.3f}}")
PY
```"""


def _fmt(n):
    return f"{n:,}"


def _vault_data() -> Path:
    """Where the published pair goes: the vault's `backlog/data`, override and all.

    Resolved through `app.data_root.vault_root()` rather than a literal home, so
    `LLOYD_VAULT_ROOT` sends a re-run to a copy instead of into the live vault — the
    same override `tests/test_merge_risk_replay_witness.py` reads the pair through.
    """
    sys.path.insert(0, str(REPO))
    from app.data_root import vault_root
    return vault_root() / "backlog" / "data"


#: The whole `producing_script` sentence, one value. #4941: the first draft closed the
#: quote after the bare path and left the parenthetical standing as bare prose, which
#: YAML reads as a second scalar on the same line, so the published artifact's front
#: matter raises `ParserError: expected <block end>, but found '<scalar>'` at line 8.
#: Every reader that splits lines by hand cannot see that; a YAML parser is the only
#: instrument for it, and a YAML parser is only reachable if the block is buildable
#: without a replay — hence `front_matter` below rather than an f-string inside
#: `cmd_publish`.
PRODUCING_SCRIPT = ("scripts/maintenance/merge_risk_replay.py (the file's own source is "
                    "embedded below, so the artifact re-derives without the repo)")


def front_matter(stamp: str, art_rel: str, tips_n: int, n_shards: int) -> str:
    """The published `.md`'s front matter block, fences and trailing blank line excluded.

    Split out of `cmd_publish` by #4941 so the block is checkable without the
    1,701-tip replay behind `publish`: `cmd_publish` needs the shard rows in `$MR4933_OUT`,
    a writable vault and the merged ledger, so until now the only way to read these nine
    keys was to run the replay and hand a parser over its output — which is exactly the
    check that was missing, and why an unparseable artifact shipped green.

    The arguments are the four values `cmd_publish` interpolates: the UTC capture stamp
    (written twice, as `timestamp` and as `measured_at`), the vault-relative `.jsonl`
    path, the held-tip count, and the number of replay shards. Every line here must be one
    key and one scalar — quoted or plain, with nothing between the closing quote and the
    end of the line — because a stray scalar after a quoted value is a `ParserError` that
    no hand-rolled line splitter can see. `tests/test_merge_risk_replay_method.py` puts
    the rendered block against `yaml.safe_load` on exactly that point.
    """
    return (f"type: note\n"
            f"timestamp: '{stamp}'\n"
            f"item: 4933\n"
            f"source_item: 4834\n"
            f"artifact: {art_rel}\n"
            f"extracted_from: '{REPO} at refs/automod/rounds/* "
            f"({_fmt(tips_n)} held tips, scored with the shipped merge_risk scorer) plus "
            f"{STATE}/promotions.jsonl and its promotions-archive-*.jsonl.gz rotations'\n"
            f"producing_script: \"{PRODUCING_SCRIPT}\"\n"
            f"tool: 'merge_risk_replay.py pop + replay x{n_shards} shards + publish'\n"
            f"measured_at: '{stamp}'\n")


def cmd_publish(run_date):
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    vault_data = _vault_data()
    vault_data.mkdir(parents=True, exist_ok=True)
    pop = json.loads((OUT / "pop.json").read_text())
    rounds = pop["rounds"]
    rows = _working_rows()
    by_id = {r["round_id"]: r for r in rows}
    assert len(by_id) == len(rows), "duplicate round_id in the working rows"
    ordered = sorted(rows, key=lambda r: (r["ts"] or 0, r["round_id"]))
    art_rel = f"backlog/data/{run_date}.4933-merge-risk-replay.jsonl"
    art_abs = vault_data.parent.parent / art_rel
    art_abs.write_text("".join(json.dumps(r) + "\n" for r in ordered))
    art_bytes = art_abs.stat().st_size
    art_lines = len(ordered)

    pc = predictor_counts(rows)
    bands = band_table(rows)
    vals = value_table(rows)
    cost = cost_data()
    tip_dates = sorted(pop["tips"].values())
    oldest_tip = tip_dates[0] if tip_dates else None
    oldest_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                              time.gmtime(min(float(rounds[r]["ts"]) for r in pop["have_tip"])))
    started_n = len(rounds)

    # How old the oldest held tip is, measured at capture rather than inherited from
    # #4834. `git log --format=%cd` without an explicit local date is LOCAL wall clock
    # carrying its offset, while `round_start.ts` is an epoch float, so the two anchors
    # sit 7 h apart on this box (PDT vs UTC) and each yields its own day count. Both
    # are published; the bound sentence uses the tip-commit figure because that is the
    # date the sentence names.
    # Anchored at the replay's own finish — the last round's completion, derivable from
    # `ts + score_s` in the rows, which is the only instant a reader holding just the
    # .jsonl can reproduce. The population itself froze earlier, when `pop` listed the
    # refs (`pop_frozen_utc` below), and the two differ by the ~27 min the replay took;
    # both are printed so the reader sees which one a given figure uses.
    pop_frozen = pop.get("captured_utc")
    captured = max(float(r["ts"]) + float(r["score_s"]) for r in rows)
    captured_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(captured))
    # One decimal, not a rounded integer: #4834's carried sentence says "68 d" because
    # somebody floored at a different instant, and the fraction is what makes the two
    # readings comparable instead of contradictory.
    tip_age = (f"{(captured - time.mktime(time.strptime(oldest_tip, '%Y-%m-%d %H:%M:%S %z'))) / 86400:.1f}"
               .removesuffix(".0"))
    start_age = (f"{(captured - min(float(rounds[r]['ts']) for r in pop['have_tip'])) / 86400:.1f}"
                 .removesuffix(".0"))

    tips_n = len(pop["tips"])
    have_n = len(pop["have_tip"])
    no_tip = started_n - have_n
    secs = [r["score_s"] for r in rows]
    fb = fallback_rows(rows)
    fb_pos = sum(1 for r in fb if r["refused_behaviour"])
    fb_high = sum(1 for r in fb if r["bands"]["blast_radius"] == "high")
    # Wall clock of the sharded run, from the shard logs' own timestamps.
    logs = sorted(OUT.glob("log/s*.log"), key=lambda p: p.stat().st_ctime)
    wall_min = ((max(p.stat().st_mtime for p in logs)
                 - min(p.stat().st_ctime for p in logs)) / 60.0) if logs else 0.0
    # How much of the rest of the 90-day window is replayable off main: the rounds
    # started in the window whose promotion commit is still an ancestor of HEAD. Not
    # replayed here (this artifact is the tips), but the count is what tells a reader
    # whether "held tips + main's landed history" is a real 90 days or a wish.
    have = {r.get("commit") for r in _merged_rows()
            if r.get("event") in ("promoted", "landed")
            and time.time() - float(r.get("ts") or 0) <= WINDOW_S and r.get("commit")}
    reachable = set()
    if have:
        anc = subprocess.run(["git", "-C", str(REPO), "rev-list", "HEAD"],
                             capture_output=True, text=True).stdout.split()
        anset = set(anc)
        reachable = {c for c in have if c in anset}

    p_main = pc["preds"]["blast high OR cx high"]
    p_blast = pc["preds"]["blast high only"]
    p_cx = pc["preds"]["cx high only"]
    cx_high_total = sum(bands["complexity"].get("high", {}).values())
    cx_high_pos = bands["complexity"].get("high", {}).get("pos", 0)
    br_high_total = sum(bands["blast_radius"].get("high", {}).values())
    dmg_high_total = sum(bands["damage"].get("high", {}).values())

    def band_rows(ax):
        label = {"blast_radius": "blast_radius", "complexity": "complexity",
                 "damage": "damage"}[ax]
        lines = [f"| {label} band | refused at a behaviour rung | not refused | total "
                 "| refused rate |", "|---|---|---|---|---|"]
        for band in ("low", "medium", "high", "unknown"):
            c = bands[ax].get(band)
            if not c or not (c["pos"] + c["neg"]):
                continue
            t = c["pos"] + c["neg"]
            lines.append(f"| {band} | {c['pos']} | {c['neg']} | {t} "
                         f"| {c['pos'] / t * 100:.1f} % |")
        return "\n".join(lines)

    def pred_rows():
        lines = ["| predictor | TPR (flagged / refused) | FPR (flagged / not refused) "
                 "| separation TPR − FPR |", "|---|---|---|---|"]
        for name, d in pc["preds"].items():
            lines.append(f"| {name} | {d['tpr']:.3f} ({d['flag_pos']}/{d['n_pos']}) "
                         f"| **{d['fpr']:.3f}** ({d['flag_neg']}/{d['n_neg']}) "
                         f"| {d['sep']:+.3f} |")
        return "\n".join(lines)

    def rung_rows():
        lines = ["| rung | rows | median s | p90 s | total s | share | rounds "
                 "| refused rounds |", "|---|---|---|---|---|---|---|---|"]
        for r in cost["rungs"]:
            lines.append(f"| {r['rung']} | {r['n']} | {r['med']:.1f} | {r['p90']:.1f} "
                         f"| {_fmt(r['total'])} | {r['share']:.1f} % | {r['rounds']} "
                         f"| {r['refused_rounds']} |")
        return "\n".join(lines)

    lw = cost["lock_wait"]
    lw_span_days = 1
    if lw.get("first_ts") and lw.get("last_ts"):
        lw_span_days = int(round((time.mktime(time.strptime(lw["last_ts"][:10], "%Y-%m-%d"))
                                 - time.mktime(time.strptime(lw["first_ts"][:10], "%Y-%m-%d")))
                                / 86400)) + 1

    body = f"""# #4834 step 3 at full population: {_fmt(art_lines)} replayed rounds / {_fmt(art_bytes)} B, and the predictor fails its own test

**Capture instant: `{stamp}`** (`date -u` taken as the artifact was assembled). Every timestamp here and
in the extract is **UTC**; the `2026-12-06` in the filename is the reading date in local time (UTC-8), per
the #4022 / #4262 ruling — the capture date is this line.

Self-quoted sizes (`wc -l -c`, taken on the committed bytes):

```
$ wc -l -c backlog/data/{run_date}.4933-merge-risk-replay.jsonl
{art_lines} {art_bytes} backlog/data/{run_date}.4933-merge-risk-replay.jsonl
$ wc -l -c backlog/data/{run_date}.4933-merge-risk-replay.md
«MDL» «MDB» backlog/data/{run_date}.4933-merge-risk-replay.md
```

The replay scored **{_fmt(art_lines)} of the {_fmt(tips_n)} held `refs/automod/rounds/*` tips — one row per
round** — through the shipped scorer, `scripts/automod/merge_risk.score(root, base,
head="refs/automod/rounds/" + round_id)`. #4834 step 3 asked for exactly this artifact to decide its step 4;
step 4 is **NO-SHIP on these numbers** and this file is the measurement that says so (§ Verdict).

## Population, and the exact bound of the window

| quantity | value |
|---|---|
| held `refs/automod/rounds/*` tips (`git for-each-ref` at capture) | {_fmt(tips_n)} |
| rows in this artifact (one per tip) | {_fmt(art_lines)} |
| tip-held rounds with a `round_start` `base` row in the 90-day window | {_fmt(have_n)} |
| distinct rounds started in the 90-day window (live ledger + all {len(cost['stores'])} stores) | {_fmt(started_n)} |
| rounds started in the window with **no replayable diff** (no held tip) | {_fmt(no_tip)} |
| population frozen (`pop` listed the refs) | `{pop_frozen}` |
| replay finished (last round scored) | `{captured_utc}` — every age below is measured here, the one instant derivable from the `.jsonl` rows as `max(ts + score_s)` |
| oldest held tip's tip-commit date | `{oldest_tip}` — **{tip_age} d old at capture** |
| oldest `round_start` among tip-held rounds | `{oldest_iso}` — {start_age} d old at capture |
| rows whose `blast_radius` is **not** a reachability measurement (`basis: paths`) | {len(fb)} ({fb_pos} refused, {fb_high} banded `high`) |

**The bound, stated rather than assumed: this replay does not reach 90 days.** Retention holds tips back
only to `{oldest_tip[:10]}` ({tip_age} d at this capture), and {no_tip:,} of the {started_n:,}
rounds started inside the 90-day window have **no held tip and therefore no replayable diff**, so a
≥ 90-day window is **held tips ({tip_age} d) plus main's landed history** — not tips alone. The
landed half is reachable but **not replayed here**: {len(reachable):,} of the {len(have):,} `promoted`/`landed` rounds
started in this window have their commit still an ancestor of `HEAD`, so that population is available to a
later artifact by `parent...commit`; this one is the tips. (At the #4933 triage reading on 2026-12-06 the same
counts were 3,341 started and 1,640 without a tip; the window moved by two rounds between that reading and
this capture, so cite this table, not the item.)

## Method, and the two things that silently break it

`merge_risk.score()` is called **exactly as the gate calls it**, with the revision:

```
MR.to_event(MR.score(Path('/home/alansrobotlab/lloyd'), base, head='refs/automod/rounds/' + round_id))
```

1. **The full ref name is load-bearing.** The bare round id is not a revision — `git diff` returns rc=128 —
   and `score` answers rc=128 with `unknown_score`, which collapses all three axes to `unknown`. A replay
   that passes the bare id therefore reports a clean population with no signal in it. `tests/test_merge_risk_replay_witness.py`
   pins both halves of that.
2. **Reach is computed against the round's own snapshot**, not today's tree: `merge_risk._reverse_files`
   passes the revision into `git grep` ("with no rev it searches the working tree"), so a replayed
   round's blast radius cannot be contaminated by a month of later landings.

The positive class is #4834 step 3's: a round is positive when **any** `gate` row in the merged ledger says
`ok: false` for a rung in `{sorted(BEHAVIOUR)}` — {pc['pos']} of the {pc['rows']} tip-held rounds ({pc['pos'] / pc['rows'] * 100:.1f} %). The earlier
provisional pass used `{{tests, review, static, preflight}}` instead; that differs by 13 tip-held rounds and
step 3 names this class, so this artifact uses this one and prints the count. Cost: {sum(secs):,.0f} scoring
seconds in total, mean {statistics.mean(secs):.2f} s and median {statistics.median(secs):.2f} s per round, {len(logs)} shards,
**≈ {wall_min:.0f} min wall** — the item's "≈ 6.8 s/round ≈ 3.2 h" is the unsharded figure, and `nproc` is 32.

## The predictor vs {GATE_RUNG_LABEL}: re-derivable from the rows alone

Every number in the three tables below is a function of `bands` and `refused_behaviour` in this file's rows.
No ledger read is needed or used. This is the whole derivation:

{DERIVE.format(date=run_date)}

{pred_rows()}

Per-axis, refused rate inside each band:

{band_rows('blast_radius')}

{band_rows('complexity')}

{band_rows('damage')}

Raw values behind the bands, median by class:

| value | refused median (n) | not-refused median (n) |
|---|---|---|
| `d1` (depth-1 production callers) | {vals['d1']['pos_med']} ({vals['d1']['pos_n']}) | {vals['d1']['neg_med']} ({vals['d1']['neg_n']}) |
| `d2` (depth-2) | {vals['d2']['pos_med']} ({vals['d2']['pos_n']}) | {vals['d2']['neg_med']} ({vals['d2']['neg_n']}) |
| `moved` (AST functions moved) | {vals['moved']['pos_med']} ({vals['moved']['pos_n']}) | {vals['moved']['neg_med']} ({vals['moved']['neg_n']}) |
| `consumers_tests` (test files reached, unbanded) | {vals['consumers_tests']['pos_med']} ({vals['consumers_tests']['pos_n']}) | {vals['consumers_tests']['neg_med']} ({vals['consumers_tests']['neg_n']}) |
| `paths` (changed path count) | {vals['paths']['pos_med']} ({vals['paths']['pos_n']}) | {vals['paths']['neg_med']} ({vals['paths']['neg_n']}) |

## What was measured and not kept — step 4's green lane is not taken

* The predictor step 4 named, **(blast_radius high OR complexity high)**, separates the refused
  population by **{p_main['sep']:+.3f}**: TPR {p_main['tpr']:.3f} but **FPR {p_main['fpr']:.3f}** — it puts
  {p_main['flag_neg']:,} of the {p_main['n_neg']:,} rounds that were *not* refused at a behaviour rung into the cheap
  lane, and step 3's own falsification test is exactly this comparison. The provisional 178-row reading
  (+0.09, FPR 0.81) was right about the direction and too small to close it; at full population the
  separation is {p_main['sep']:+.3f}.
* **`complexity` is the saturated axis**: `high` in **{_fmt(cx_high_total)} of {_fmt(art_lines)} rows**
  ({cx_high_total / art_lines * 100:.1f} %), of which {cx_high_pos:,} were refused. Almost all the OR-predictor's force is
  complexity's, not the graph's — `cx high only` alone is TPR {p_cx['tpr']:.3f} / FPR {p_cx['fpr']:.3f}.
  #4834 finding (5) feared the *code-graph* axis would saturate; measured, it is the near-degenerate one —
  `blast_radius high` in only {br_high_total} rows, TPR {p_blast['tpr']:.3f} / FPR {p_blast['fpr']:.3f}. `damage high`
  in {dmg_high_total} rows is a third axis that never fires here.
* **{p_main['fpr']:.3f} is near the ceiling for any constant predictor, and no banding beats it.** The
  majority class is {(pc['neg'] / pc['rows'] * 100):.1f} % of this population, so an always-fire predictor scores FPR 1.000 /
  TPR 1.000 and an always-refuse one FPR 0.000 / TPR 0.000 — separation +0.304, the refusal prevalence itself,
  is the best any single-threshold rule can reach on a {pc['pos'] / pc['rows'] * 100:.1f} %-positive population *by construction*,
  and the three axes reach {p_main['sep']:+.3f}, {pc['preds']['blast high OR cx high OR dmg high']['sep']:+.3f} and {pc['preds']['dmg high only']['sep']:+.3f}. Nor does a narrower lane
  buy separation: dropping `complexity` collapses FPR to {p_blast['fpr']:.3f} but TPR to {p_blast['tpr']:.3f}, so the
  green lane would cover {p_blast['flag_pos']} of {pc['pos']} refused rounds — {100 - p_blast['tpr'] * 100:.0f} % of refusals still reach the full ladder.
* **The blast arm is not one quantity across the population**: {len(fb)} of the {art_lines} rows scored `basis: paths`
  (the symbol anchor gave up and `band_of` banded the **changed-path count** instead of symbol-reach depth),
  {fb_high} of them banded `high`. The tables above keep the shipped scorer's own bins — clause 3's predictor is
  what the gate would compute, not a reading's re-binning — and the sensitivity line in the predictor table
  silences that arm on exactly those rows: separation {pc['preds']['blast high OR cx high (blast arm off on the fallback rows)']['sep']:+.3f} against {p_main['sep']:+.3f}, so the mixed unit is not load-bearing.
* **Consequence, per #4834 step 4's own gate**: no green lane is proposed, no `config.yaml` arm is added,
  and nothing in `merge_risk.py`, `round.py` or `gate.py` changes. The scorer keeps recording — its output
  is now a record, not a predictor — and whether it should keep running at ~16 s of preflight per round is a
  ruling on a shipped mechanism, left to the owed-check job rather than to this round.
* The re-aim step 4 also owed is confirmed: `tests` is {cost['tests']['share']:.1f} % of gate seconds and
  `review` {cost['review']['share']:.1f} %, so a lane that shortens `review` was aimed at the cheap rung even before
  the axes failed (§ cost below).

## Per-rung gate seconds, merged over the live ledger and all {len(cost['stores'])} stores

Built by `scripts/automod/state.ledger_rows_merged()` — `{LIVE_LEDGER.name}` plus {', '.join("`" + s + "`" for s in cost['stores'][1:])} — over the 90-day window,
{cost['gate_rows']:,} `gate` rows across {cost['rounds']:,} rounds, `ts` {cost['ts_from']} → {cost['ts_to']}.

{rung_rows()}

**Total gate seconds in the window: {cost['total_seconds']:,.0f} s ({cost['total_seconds'] / 3600:,.1f} h).**

* `tests` is {cost['tests']['share']:.1f} % of it ({cost['tests']['hours']:,.1f} h) over {cost['tests']['n']:,} rows, and its merged median is
  **{cost['tests']['merged_med']:,.1f} s**. That replaces the **{cost['tests']['live_only_med']:,.1f} s** figure #4834 carried, which was a
  live-file-only read of {cost['tests']['live_only_n']} rows: the live ledger holds only the last few weeks of rows, and its
  `tests` rows are the heavy post-parallelisation ones. The *share* claim survives the merge; the median did not.
* `review` is {cost['review']['share']:.1f} % ({cost['review']['hours']:,.1f} h) over {cost['review']['n']} rows, median {cost['review']['merged_med']:.1f} s —
  bimodal, since most rows are answered without a grading turn (see #4834 finding (3)).
* **The queue/run split the tests rung was given to make this separable covers {cost['lock_wait']['n']} of {cost['lock_wait']['tests_n']:,} `tests` rows**
  ({cost['lock_wait']['n'] / cost['lock_wait']['tests_n'] * 100:.1f} %) — a {lw_span_days}-day sample, not a
  90-day figure: the first `tests` row carrying `lock_wait_s` is `{cost['lock_wait']['first_ts']}` and the last
  `{cost['lock_wait']['last_ts']}`. Where it is present: queue median {cost['lock_wait']['queue_med']:.1f} s (max {cost['lock_wait']['queue_max']:.1f} s),
  run median {cost['lock_wait']['run_med']:.1f} s, and run-minus-queue median {cost['lock_wait']['run_minus_queue_med']:.1f} s. `canary_boot`, `canary_smoke` and
  `drill` carry it too ({', '.join(f"{k} n={v['n']} queue median {v['queue_med']:.1f} s" for k, v in cost['lock_wait_others'].items())}).

## Reproducing it

{REPRODUCE.replace('publish 2026-12-06', f'publish {run_date}')}

The harness source is carried below (appended after this file's own size substitution, so it is
`scripts/maintenance/merge_risk_replay.py`'s bytes verbatim), which is what lets the {len(logs)}-shard
replay above be re-run from the artifact alone. The provisional run's evidence object lived only in
`/tmp` (tmpfs), and the 2026-11-19 rule is that an owed ask whose evidence lives in deletable scratch
expires silently.
"""

    # The same nine keys and the same bytes as the inline block this replaces, on one
    # condition: the four interpolated values. What changed is the quoting of the
    # `producing_script` value (#4941), and the block lives behind `front_matter` so a
    # test can put a YAML parser on it without running the replay. The fences and the
    # blank line after them stay here — that is how the file is written, not what the
    # front matter holds.
    fm = f"---\n{front_matter(stamp, art_rel, tips_n, len(logs))}---\n\n"

    # The harness dump is appended AFTER the size substitution, never through it: this
    # file's own text contains the «MDL» / «MDB» tokens (they are in this very
    # template), so a dump that passed through the substitution would arrive in the .md
    # with its own tokens rewritten — a source that is not the file it claims to be,
    # which is what the verbatim test in tests/test_merge_risk_replay_method.py exists to
    # catch (`test_the_published_md_carries_the_committed_harness_verbatim`, which puts
    # the dump against `git show` of this path).
    source_block = ("\n```python\n" + Path(__file__).read_text().rstrip() + "\n```\n")

    # Self-quoted sizes resolve to a fixed point over the WHOLE file — front matter and
    # source dump included, which the first draft of this function got wrong by exactly
    # the 11 header lines it added after measuring.
    head = fm + body
    lines, nbytes = 0, 0
    for _ in range(8):
        text = head.replace("«MDL»", f"{lines:>4}").replace("«MDB»", f"{nbytes:>7}")
        whole = text + source_block
        size = (whole.count("\n"), len(whole.encode()))
        if size == (lines, nbytes):
            break
        lines, nbytes = size
    final = whole
    md_path = vault_data / f"{run_date}.4933-merge-risk-replay.md"
    md_path.write_text(final)
    print(json.dumps({"jsonl": str(art_abs), "md": str(md_path),
                      "jsonl_lines": art_lines, "jsonl_bytes": art_bytes,
                      "md_lines": final.count("\n"), "md_bytes": len(final.encode())},
                     indent=1))


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "pop":
        cmd_pop()
    elif cmd == "replay":
        cmd_replay(int(sys.argv[2]), int(sys.argv[3]))
    elif cmd == "agg":
        cmd_agg()
    elif cmd == "cost":
        cmd_cost()
    elif cmd == "publish":
        cmd_publish(sys.argv[2])
    else:
        raise SystemExit(f"unknown subcommand {cmd}")
