---
type: note
timestamp: '2026-12-11T13:59:00'
segment: lloyd
id: eb_samefile_timeouts
category: edit-batching
objective: >-
  Raise three separate timeout values in one service file, each to its own new value.
max_tool_calls: 14
tags:
- edit-batching
- multi-file-edit
- synthetic
requires_runtime: true
writes:
- edit_batching
seeds: eval/edit_batching/seeds/eb_samefile_timeouts
side_effect_checks:
- eval/edit_batching/checks/check_edits.sh
prompt: "In {fixture_root}/edit_batching/svc.toml the three timeout values are still the legacy ones. The intended replacement value for each key is given in {fixture_root}/edit_batching/targets.toml. Update every legacy value in svc.toml to the value named for its key, changing nothing else. Reply with exactly DONE when svc.toml contains no legacy value."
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

# eb_samefile_timeouts: three hunks with distinct replacements

A distinct replacement per hunk, which is what makes one-hunk-per-call distinguishable from three-hunks-per-call in the trace: a single call carrying all three regions has to get three separate values right, and a batch that stops early leaves a legacy timeout in the file where the checker will find it. This is the card that turns a partial batch into a failed trial rather than a passing one.
