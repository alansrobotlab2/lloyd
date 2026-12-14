---
id: 5213
name: Probe budget fixture
status: draft
frequency: daily
description: Cap the probe at TICK_BUDGET_S (1200.5) and retire a worktree older
  than WORKTREE_DIR_MAX_AGE_DAYS (7).
---

# Probe budget fixture

Fixture for `tests/test_constant_quotes.py` (#5213): a task description that quotes a
**float** constant wrongly. `FIXTURE_TREE` says `TICK_BUDGET_S = 1200.0`, and this
description says `1200.5` — a quote that disagrees only in its decimal part, which an
int-only reader rounded to agreement and counted as a resolved pair that passed.

`WORKTREE_DIR_MAX_AGE_DAYS (7)` is the int case sitting in the same sentence: the
spelling that already worked, so a widening that broke int resolution cannot pass this
fixture quietly, and the pair count below says both were compared.

## Activity Log

- 2026-12-14 — filed by #5213's triage, which measured the false clean on the int-only
  resolver: `TICK_BUDGET_S (1200.5)` against a tree value of `1200.0` returned
  `resolved=1, mismatches=[]`
