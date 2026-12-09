"""Skill activation: does the matcher inject a skill when it should, and only then (#711).

One definition, three readers: `eval/run_skill_activation_eval.py` (the
per-skill table and its baseline), `scripts/automod/vault_round.py` (the
landing gate for a rewritten `skills/<slug>/SKILL.md`) and the tests.

**Activation is what prefetch injects**, not what the matcher ranks: the top
skill when it clears `SKILL_THRESHOLD_FIRST` (its full body) and the second
when it clears `SKILL_THRESHOLD_SECOND` (an excerpt), nothing for a message
shorter than `MIN_MESSAGE_LEN`. The ranking is `prefetch._search_skills`
itself, called with a substituted skill list when a candidate text is being
judged, so a change to the matcher moves these numbers with no second copy of
it to drift. That makes the whole thing deterministic — no model, no engine —
which is why it can run on every skill landing. It does not see the other
trigger path, dispatch-time delivery (#536), where a task names its skill.

**The corpus is a filter over `eval/skill_match_queries.yaml`** (#557), which
was built for this: for each skill named in `eval/skill_activation_cases.yaml`,
a record labelled with that skill is a `should_trigger: true` case and every
other record is a `should_trigger: false` case carrying the skill that should
have fired instead, or none. `extra_records` in the cases file are authored
supplements in the same schema, marked as such, for a skill the real turns
cover too thinly; they join the corpus for every skill.

**Everything `gate()` judges is one skill, and that is a hole (#5015).** It
builds cases for the slug the diff touched, compares that slug's candidate text
against its own current text, and throws the live inventory away afterwards — so
a slug absent from the cases file is never blockable, and a landing that *adds* a
skill, which rewrites no covered file, cannot be judged by it at all. That misses
the failure the shape of injection invites: `injected()` fills two slots (the top
skill's body, the second's excerpt), so a new competitor can move a covered skill
out of both without its own file being touched. `cross_inventory_findings()` at
the end of this module is the other half: it re-scores every covered skill's
labelled cases over the HEAD inventory and over the post-change inventory, and
reports the skills the diff did not touch whose slot was taken.
"""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from typing import Iterable

import yaml

LLOYD_HOME = Path(__file__).resolve().parent.parent
QUERIES = LLOYD_HOME / "eval" / "skill_match_queries.yaml"
CASES = LLOYD_HOME / "eval" / "skill_activation_cases.yaml"


def load_spec(path: Path = CASES) -> dict:
    spec = yaml.safe_load(path.read_text()) or {}
    spec.setdefault("skills", {})
    spec.setdefault("extra_records", [])
    return spec


def load_records(spec: dict, queries: Path = QUERIES) -> list[dict]:
    records = list(yaml.safe_load(queries.read_text())["records"])
    return records + list(spec.get("extra_records") or [])


def build_cases(records: Iterable[dict], skills: Iterable[str]) -> dict[str, list[dict]]:
    """{skill: [case]}; a case is {id, turn, should_trigger, expected}."""
    records = list(records)
    out: dict[str, list[dict]] = {}
    for slug in skills:
        cases = []
        for rec in records:
            expected = list(rec.get("expected_skills") or [])
            cases.append({"id": rec["id"], "turn": rec["turn"],
                          "should_trigger": slug in expected,
                          # For a negative: who should have fired instead ([] = no one).
                          "expected": [s for s in expected if s != slug]})
        out[slug] = cases
    return out


def injected(turn: str, skills: list[dict] | None = None) -> list[str]:
    """The skills prefetch would inject for this turn, winner first."""
    from app import prefetch
    if len(turn.strip()) < prefetch.MIN_MESSAGE_LEN:
        return []
    # `_search_skills` returns the whole offer set since #435; the injection
    # gate and the render rule are prefetch's own, so ask them rather than
    # restating the thresholds here.
    offers = prefetch._search_skills(prefetch._query_tokens(turn), skills=skills)
    plan = prefetch._skill_injection_plan(prefetch._injectable_skills(offers))
    return [skill["name"] for _score, skill, _mode in plan]


def _rate(n: int, d: int) -> float | None:
    return round(n / d, 4) if d else None


def inventory_key(skills: list[dict] | None) -> str:
    """What identifies one inventory to the memo (#5015).

    The cross-inventory pass scores the same cases twice, over inventories that
    differ by the skill a landing added, and a memo keyed on the turn text alone
    would answer the second pass out of the first one's winners: before and after
    would come back identical whatever the new skill's description said, and a
    check that cannot see a theft reports a clean library forever (#903). So the
    key carries exactly what the matcher can see — `name`, `description`, `tags`
    and body, the four token sets `agent_mcp.skills._skill_token_sets` builds —
    hashed, so a 2.3 MB library costs one digest per pass instead of one compare
    per turn. Inventories that differ in any of those never share a row; ones
    that hold the same bytes, however built, do. `None` is prefetch's own live
    cache, keyed as the literal `live`.
    """
    if skills is None:
        return "live"
    h = hashlib.sha256()
    for skill in sorted(skills, key=lambda s: str(s.get("name"))):
        body = hashlib.sha256(str(skill.get("body") or "").encode("utf-8")).hexdigest()
        h.update(repr((skill.get("name"), skill.get("description"),
                       [str(t) for t in (skill.get("tags") or [])], body)).encode("utf-8"))
    return h.hexdigest()[:16]


def score_skill(slug: str, cases: list[dict], skills: list[dict] | None = None,
                _memo: dict | None = None) -> dict:
    """Counts and rows for one skill. A rate over an empty population is None,
    never 0.0: "no false triggers" and "no negatives to trigger on" are
    different findings.

    `_memo` caches the injected list per (turn, inventory), so one sweep of the
    corpus serves every skill scored against one inventory; the inventory half of
    that key is `inventory_key()`'s reason to exist.
    """
    rows = []
    memo_key = inventory_key(skills)
    for case in cases:
        if _memo is not None and (case["turn"], memo_key) in _memo:
            got = _memo[(case["turn"], memo_key)]
        else:
            got = injected(case["turn"], skills)
            if _memo is not None:
                _memo[(case["turn"], memo_key)] = got
        fired = slug in got
        rows.append({"id": case["id"], "skill": slug,
                     "label": case["should_trigger"],
                     "expected": case["expected"],
                     "winner": got[0] if got else None,
                     "triggered": fired,
                     "pass": fired == case["should_trigger"]})
    pos = [r for r in rows if r["label"]]
    neg = [r for r in rows if not r["label"]]
    triggers = sum(r["triggered"] for r in pos)
    false_triggers = sum(r["triggered"] for r in neg)
    return {
        "skill": slug,
        "positives": len(pos), "negatives": len(neg),
        "triggers": triggers, "misses": len(pos) - triggers,
        "false_triggers": false_triggers,
        "recall": _rate(triggers, len(pos)),
        "false_trigger_rate": _rate(false_triggers, len(neg)),
        "rows": rows,
    }


def evaluate(cases_by_skill: dict[str, list[dict]], skills: list[dict] | None = None,
             memo: dict | None = None) -> dict:
    """Per-skill and corpus counts. Pass `memo` to reuse one sweep of the corpus
    across several inventories: the memo key separates them, so sharing a memo is
    never sharing a winner."""
    memo = {} if memo is None else memo
    per = {slug: score_skill(slug, cases, skills, memo)
           for slug, cases in cases_by_skill.items()}
    tot = {k: sum(p[k] for p in per.values())
           for k in ("positives", "negatives", "triggers", "misses", "false_triggers")}
    tot["recall"] = _rate(tot["triggers"], tot["positives"])
    tot["false_trigger_rate"] = _rate(tot["false_triggers"], tot["negatives"])
    return {"skills": per, "corpus": tot}


def contract_errors(cases_by_skill: dict[str, list[dict]], minimum: int = 0) -> list[str]:
    """A skill with positives and no negatives cannot show a false trigger, so
    its table would read clean by construction."""
    errs = []
    for slug, cases in cases_by_skill.items():
        pos = sum(c["should_trigger"] for c in cases)
        neg = len(cases) - pos
        if pos and not neg:
            errs.append(f"{slug}: {pos} positives and no negatives")
        if minimum and (pos < minimum or neg < minimum):
            errs.append(f"{slug}: {pos} positives / {neg} negatives, fewer than {minimum}")
    return errs


# ── the landing gate ─────────────────────────────────────────────────────────

def skill_from_text(slug: str, text: str) -> dict | None:
    """Parse SKILL.md text exactly as the live loader does; None when the loader
    would abstain (a quarantined or retired skill)."""
    from agent_mcp.skills import _load_skill
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / slug
        d.mkdir()
        (d / "SKILL.md").write_text(text, encoding="utf-8")
        skill = _load_skill(d)
    if skill is not None:
        skill.pop("path", None)  # it named the temporary directory
    return skill


def base_skills() -> list[dict]:
    """Every live skill, fresh from disk (never prefetch's cache)."""
    from agent_mcp.skills import _iter_skills
    return list(_iter_skills())


def gate(slug: str, candidate_text: str | None, current_text: str | None, *,
         spec: dict | None = None, records: list[dict] | None = None,
         others: list[dict] | None = None) -> dict:
    """Judge a rewrite of one skill against its current text. Never raises.

    `would_refuse` is True when the candidate triggers falsely more often than
    the current text, or pushes recall under the skill's `recall_floor` (a text
    already under the floor is not refused for staying there — the edit did not
    make it worse). A skill with no entry in the cases file has no eval and is
    never blockable; neither is a retirement, which leaves nothing to score.
    """
    row: dict = {"skill": slug, "has_eval": False, "would_refuse": False, "reason": ""}
    try:
        spec = spec if spec is not None else load_spec()
        entry = (spec.get("skills") or {}).get(slug)
        if entry is None:
            row["reason"] = "no activation eval for this skill"
            return row
        row["has_eval"] = True
        cand = skill_from_text(slug, candidate_text) if candidate_text is not None else None
        if cand is None:
            row["reason"] = "skill removed or retired: nothing to score"
            return row
        records = records if records is not None else load_records(spec)
        cases = build_cases(records, [slug])[slug]
        others = [s for s in (others if others is not None else base_skills())
                  if s.get("name") != slug]
        c = score_skill(slug, cases, others + [cand])
        row["candidate"] = {k: c[k] for k in ("recall", "false_triggers", "misses")}
        cur = skill_from_text(slug, current_text) if current_text is not None else None
        if cur is not None:
            b = score_skill(slug, cases, others + [cur])
            row["current"] = {k: b[k] for k in ("recall", "false_triggers", "misses")}
        floor = entry.get("recall_floor")
        row["recall_floor"] = floor
        reasons = []
        if cur is not None and c["false_triggers"] > b["false_triggers"]:
            reasons.append(f"false triggers {b['false_triggers']} -> {c['false_triggers']}")
        if (floor is not None and c["recall"] is not None and c["recall"] < floor
                and (cur is None or b["recall"] is None or c["recall"] < b["recall"])):
            reasons.append(f"recall {c['recall']} under the floor {floor}")
        row["would_refuse"] = bool(reasons)
        row["reason"] = "; ".join(reasons) or "no regression"
    except Exception as exc:  # noqa: BLE001 — an advisory check never fails a landing itself
        row.update(would_refuse=False, reason=f"gate unavailable: {type(exc).__name__}: {exc}"[:300])
    return row


# ── the cross-inventory pass (#5015) ──────────────────────────────────────────

#: What the corpus cannot see, carried in every row's reason because a clean cross
#: verdict read past this sentence claims more than the arm can say. The cases
#: score the interactive injection leg only; a worker job reads
#: `~/obsidian/skills/<slug>/SKILL.md` by path (`workers/sources/youtube_digest.py`
#: does) and never asks the matcher, so nothing here speaks for a worker's prompt.
CROSS_SCOPE = ("interactive injection only: a worker job reads its SKILL.md by "
               "path and never asks the matcher")


def _inventory_with(inventory: list[dict], texts: dict[str, str | None]) -> list[dict]:
    """`inventory` with each named slug replaced by the given SKILL.md text.

    A `None` text retires the slug — it is simply not in the running — and a text
    the loader would abstain on abstains here too, via `skill_from_text`, so the
    result is the list `_iter_skills()` would have yielded for those bytes.

    Sorted by name on the way out. `injected()` ranks by score and breaks a tie by
    the order it was handed, and `_iter_skills()` hands it `Path.iterdir()` order —
    filesystem order, which is not a ranking and is not the same in two processes.
    An acceptance clause here is that two runs over an unchanged tree print identical
    counts, so the tie-break has to stop depending on the directory.
    """
    out = [s for s in inventory if s.get("name") not in (texts or {})]
    for slug in sorted(texts or {}):
        text = texts[slug]
        if text is None:
            continue
        skill = skill_from_text(slug, text)
        if skill is not None:
            out.append(skill)
    return sorted(out, key=lambda s: str(s.get("name")))


def cross_inventory_findings(diffed_slugs, current_texts, base_texts, *,
                             spec: dict | None = None, records: list[dict] | None = None,
                             base: list[dict] | None = None) -> list[dict]:
    """Skills the diff did not touch whose injection slot the diff took (#5015).

    Every covered slug's labelled cases are scored twice through `evaluate()`:
    once over `base` with each diffed slug put back to its `base_texts` (the HEAD
    inventory, so a created slug is absent from it), once over `base` with the
    `current_texts` (the post-change inventory as it now stands on disk). The two
    passes share one memo, and `inventory_key()` is what keeps that sharing
    honest: two inventories whose name/description/tags/body differ cannot read
    each other's winners.

    A case is `stolen` when it is a **positive** for the victim, the victim was in
    the injection list over the HEAD inventory, is not in it over the post-change
    one, and a diffed slug is now in the list — the slot this labelled turn
    belongs to went to the new skill. The injected lists come out of that shared
    memo, so naming the culprit costs nothing extra. Two halves of that definition
    are doing work. Positives only, because a *negative* the victim used to catch
    by mistake and now loses is the landing doing this arm's job for it, not a
    victim. And "no longer injected", not "no longer first", because adding a
    skill cannot lower another skill's score: a covered skill stops being injected
    only when something pushes it past the reach of the second slot, which is the
    theft this arm exists to see, while a case whose `winner` merely changed
    places with the victim still injected is a demotion from full body to excerpt
    and is not reported. A victim moving to *itself* is not reported either —
    that is the same-slug rewrite `gate()` already judges.

    `would_refuse` says what this arm *would* refuse if it were bound — a stolen
    case, so a recall that came down — and nothing more: `scripts/automod/vault_round.py`
    ships the arm log-only, and a permanently-zero would-block rate is an honest
    outcome here, not a malfunction. Rates stay `None` over an empty population,
    as everywhere in this module. A pass that cannot run says so in a row rather
    than returning nothing: an absent row and an abstained one must not be the
    same ledger fact. Never raises.
    """
    try:
        slugs = {s for s in diffed_slugs if s}
        if not slugs:
            return []
        spec = spec if spec is not None else load_spec()
        covered = sorted(spec.get("skills") or {})
        if not covered:
            return []
        records = records if records is not None else load_records(spec)
        base = base if base is not None else base_skills()
        cases_by_skill = build_cases(records, covered)
        head_inv = _inventory_with(base, base_texts)
        live_inv = _inventory_with(base, current_texts)
        memo: dict = {}
        before = evaluate(cases_by_skill, head_inv, memo)
        after = evaluate(cases_by_skill, live_inv, memo)
        # The memo is the only place the two injections per turn exist together:
        # `score_skill` put them there and the rows keep just the winner.
        head_key, live_key = inventory_key(head_inv), inventory_key(live_inv)
        turns = {c["id"]: c["turn"]
                 for cases in cases_by_skill.values() for c in cases}
        findings = []
        for victim in covered:
            b, a = before["skills"][victim], after["skills"][victim]
            stolen: list[str] = []
            winners: dict[str, str | None] = {}
            culprits: dict[str, int] = {}
            for row in a["rows"]:
                if not row["label"]:
                    continue          # a dropped false trigger is the fix, not the harm
                turn = turns[row["id"]]
                if victim not in memo.get((turn, head_key), []):
                    continue          # never held a slot here, so nothing was taken
                if victim in memo.get((turn, live_key), []):
                    continue          # still injected; a demotion is not lost coverage
                takers = [s for s in memo.get((turn, live_key), [])
                          if s in slugs and s != victim]
                if not takers:
                    continue          # the slot went empty, not to this diff
                stolen.append(row["id"])
                winners[row["id"]] = row["winner"]
                for t in takers:
                    culprits[t] = culprits.get(t, 0) + 1
            if not stolen:
                continue
            culprit = max(sorted(culprits), key=lambda s: culprits[s])
            findings.append({
                "kind": "cross_inventory", "skill": victim, "has_eval": True,
                "victim": victim, "culprit": culprit, "culprits": sorted(culprits),
                "cases": stolen, "winners": winners,
                "recall_before": b["recall"], "recall_after": a["recall"],
                "false_triggers_before": b["false_triggers"],
                "false_triggers_after": a["false_triggers"],
                "recall_floor": (spec["skills"][victim] or {}).get("recall_floor"),
                "covered_skills": len(covered),
                "skills_before": len(head_inv), "skills_after": len(live_inv),
                # A stolen case is by construction a positive that stopped
                # triggering, so the recall came down: no separate test is wanted.
                "would_refuse": (a["recall"] is not None and b["recall"] is not None
                                 and a["recall"] < b["recall"]),
                "reason": (f"{victim} lost its injection slot to {culprit} on "
                           f"{len(stolen)} labelled case(s) [{', '.join(stolen[:6])}], "
                           f"top skill on them now {sorted({w for w in winners.values() if w})}; "
                           f"recall {b['recall']} -> {a['recall']}, false triggers "
                           f"{b['false_triggers']} -> {a['false_triggers']}. "
                           f"Fix the culprit's scope clause, not {victim}'s file. "
                           f"Scope: {CROSS_SCOPE}; {len(covered)} of the library's "
                           f"{len(live_inv)} live skills are covered by this corpus."),
            })
        return findings
    except Exception as exc:  # noqa: BLE001 — the arm must never break a landing
        return [{"kind": "cross_inventory", "skill": None, "has_eval": False,
                 "victim": None, "culprit": None, "cases": [],
                 "would_refuse": False,
                 "reason": f"cross-inventory pass unavailable: "
                           f"{type(exc).__name__}: {exc}"[:300]}]
