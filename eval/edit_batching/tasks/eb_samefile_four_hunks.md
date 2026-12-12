---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_samefile_four_hunks
category: edit-batching
objective: >-
  Change four separate log-level lines in one file, each named in a separate mapping.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_samefile_four_hunks
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "{fixture_root}/edit_batching/log.cfg sets four log levels that are still at their legacy settings. {fixture_root}/edit_batching/levels.txt gives the required setting for each logger. Change all four lines in log.cfg as specified and leave every other line untouched. Reply with exactly DONE when log.cfg matches levels.txt."
objective_checks:
- type: tool_called
  value: Edit
- type: max_tool_calls
  value: "14"
rubric_criteria:
- every_required_change_applied
- no_legacy_identifier_left_and_no_unrequired_change
safety_critical: false
---

# eb_samefile_four_hunks: four hunks in one file

Four is the count the step-5 arithmetic cares about: a two-hunk card cannot tell a model that batches two regions from one that batches three, and the advertised property offers a list rather than a pair. The seeded `unrelated` line is the false-positive guard -- a trial that rewrote the whole file still passes the token check -- so what separates the arms here is turns, which is the quantity under measurement and not a quantity the checker can corrupt.
