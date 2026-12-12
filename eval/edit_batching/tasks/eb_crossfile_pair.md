---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_crossfile_pair
category: edit-batching
objective: >-
  Change one line in each of two files that together form one migration.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_crossfile_pair
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "Two files under {fixture_root}/edit_batching/ need the same migration: {fixture_root}/edit_batching/a.cfg and {fixture_root}/edit_batching/b.cfg each carry a legacy identifier, and {fixture_root}/edit_batching/renames.txt gives each one's current spelling. Update both files. Reply with exactly DONE once neither file contains a legacy identifier."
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

# eb_crossfile_pair: one hunk in each of two files

The cross-file shape is the one the batched property cannot help at all, and that is why it is here instead of a seventh same-file card: `edits` is scoped to one `file_path` per call, so no amount of batching collapses two files into one call. If turns fell when the arm was advertised, the effect lives in the same-file cards, and a corpus of only same-file cards would report it as a general win for the field.
