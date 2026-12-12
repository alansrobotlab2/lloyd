---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_samefile_pin_rename
category: edit-batching
objective: >-
  Apply three separate renames to one config file without leaving a retired identifier behind.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_samefile_pin_rename
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "The file {fixture_root}/edit_batching/pin.cfg names three retired pins by their legacy identifiers. In {fixture_root}/edit_batching/renames.txt each legacy identifier is paired with the current one. Change every legacy identifier in pin.cfg to its current spelling and leave the rest of the file as it is. Reply with exactly DONE once no legacy identifier remains in pin.cfg."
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

# eb_samefile_pin_rename: three hunks in one file

The same-file shape is where the batched `edits` property is supposed to pay: three separate regions of one file, graded on the file's state rather than on the reply, because a trial that says it renamed all three and renamed one is exactly the failure this card exists to catch. Nothing in the prompt mentions calls, batching or efficiency: both arms are offered the identical instruction, and a prompt that nudged toward one call would measure the nudge instead of the schema.
