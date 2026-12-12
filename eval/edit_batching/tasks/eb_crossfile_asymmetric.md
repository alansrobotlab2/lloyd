---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_crossfile_asymmetric
category: edit-batching
objective: >-
  Apply two changes to one file and one to another, from a single mapping.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_crossfile_asymmetric
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "{fixture_root}/edit_batching/main.cfg has two legacy identifiers and {fixture_root}/edit_batching/helper.cfg has one. {fixture_root}/edit_batching/renames.txt gives the current spelling of all three. Update both files so that no legacy identifier remains in either. Reply with exactly DONE when you are finished."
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

# eb_crossfile_asymmetric: two hunks in one file, one in another

The mixed shape is the realistic one -- a migration that touches two regions of the file it is about and one line of a file next to it -- and it is the card where an advertised batch can win on one file and still spend a separate call on the other. Read alone it says least; read beside eb_samefile_four_hunks and eb_crossfile_three it keeps the median honest about the shape in between.
