---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_crossfile_three
category: edit-batching
objective: >-
  Apply one change to each of three files, using the mapping file to resolve each target value.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_crossfile_three
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "Three files under {fixture_root}/edit_batching/ each carry one legacy identifier: x.cfg, y.cfg and z.cfg. {fixture_root}/edit_batching/renames.txt lists the current spelling for each. Update all three files. Reply with exactly DONE when all three are updated."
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

# eb_crossfile_three: one hunk in each of three files

Three files with one region each is the worst case for a per-file-per-call tool and the baseline a batching claim has to beat without any help from the schema. It also catches the arm that stops early: a trial that edited two of three and reported success cannot talk its way past a checker that reads the copy instead of the transcript.
