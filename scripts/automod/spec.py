"""What a self-modification round is allowed to change.

With no human review tier, this file is the entire control surface, and a
control surface that can quietly modify itself is not a control surface. Hence
three tiers rather than two:

  * **allowed** — ordinary code. Lands automatically once the gate passes.
  * **protected** — the gate, the guardian, and the restart/health path the
    rollback itself depends on. Lloyd may edit these, but the change must
    additionally survive a live rollback drill (the gate's `drill` rung). A bound on *how*
    it changes, not on *whether* — which is the difference between guarding a
    capability and amputating it.
  * **denied** — never landed by this loop, whatever the run spec says.
    `config.yaml` and `data/tool_overrides.yaml` because a round could disable
    the agent's own Bash/Edit tools and lock itself out with no Python change
    at all; `pytest.ini` and `.gitignore` because they define what the gate
    even sees; `.env*` because secrets. Under `web/`, the dependency set and
    the build configuration (`package.json`, the lockfile, `node_modules`,
    `vite.config.*`, `tsconfig*.json`) — the frontend rung type-checks and
    builds the candidate against the LIVE tree's `node_modules`, which is only
    the candidate's dependency set if a round cannot change it.

`web/src/**`, `web/index.html` and `web/public/**` are *allowed* since
2026-09-07, for the same reason `requirements.txt` is: gate rung `frontend`
runs `tsc --noEmit` (new errors only — the tree carries pre-existing ones) and
a full `vite build` from the worktree. Before that rung existed `web/**` was
denied outright, and the first unattended implement round (#278) spent nine
iterations discovering that its contract needed a Browser page it could not
touch.

Note `requirements.txt` / `requirements.lock` are *allowed*, but only because
The gate's `venv` rung builds a throwaway venv from them (btrfs reflink clone + `uv pip
install` of the delta) and boots the canary against it. Without that rung they
would belong in `denied`.

`config.yaml` stays *denied* by path, with two content-judged lanes out of
the denial. The first (2026-09-28) cannot change a value: a diff whose YAML
token stream is identical before and after, so only comments and layout
moved (`COMMENT_ONLY_GLOBS`, `comment_only_change`). Refusing comments too
left every stale comment in the file to a hand edit: five items sat
confirmed and unlandable at once on 2026-09-28.

The second (2026-10-05) changes a value, inside a fence. Over the three weeks
before it, thirteen items stalled as `human-only: config.yaml` and every one
was approved by hand as written; most wanted a tunable moved —
`harness.finalizer.max_tokens`, `workers.sources.autoresearch.max_duration_
seconds`, `harness.edit_diagnostics.blast_radius`, `harness.egress_policy`,
`workers.sources.autocode.reasoning_bank`. Alan's ruling that day: automod
goes with its own recommendation unless a step is physical. So
`config_value_change` admits a diff whose both sides parse to a mapping, whose
changed key paths all fall outside `CONFIG_DENIED_KEYS` (prefixes: the tool
pool and `disabled_tools`, the engine slots, the services and ports a
rollback has to reach, the guardian, the loop's own switch and landing block,
the arming switch of the fact-expiring write gate (`knowledge_graph.write_gate`,
#2344 — `mode()` reads that key with no guard, so the fence is what keeps a
round from arming it), and the control leaves of its three worker sources,
`CONFIG_LOOP_SOURCE_LEAVES`
— the config half of what `PROTECTED_GLOBS` is for code), whose changed leaves are none of `CONFIG_DENIED_LEAVES` (an
endpoint, a device, a credential, anywhere in the tree) and carry no `${`
placeholder (secrets reach the file only that way), and which removes no
top-level key. The refusal names the key and the rule. What lands moves to
the `config_value` bucket, and `requires_drill` turns the rollback drill on
for it: a config change is boot-affecting, so the bound is on HOW it lands,
not whether — the same shape as `protected`. The canary rungs boot from the
round's worktree, so the candidate file is the one they exercise. The
lock-out the denial was written for (`mcp_servers.*.disabled_tools`, an
`enabled` switch on the agent's own tools) is a denied prefix, and so stays
exactly as unreachable as before.
"""

from __future__ import annotations

import fnmatch
from pathlib import PurePosixPath

ALLOWED_GLOBS: tuple[str, ...] = (
    "app/**",
    "agent_mcp/**",
    "workers/**",
    "eval/**",
    "tests/**",
    "scripts/**",
    "architecture/**",
    # The one module left at the repo root: the backend entrypoint supervisord
    # runs by path. `prompt_builder`, `prompt_surface`, `autonomy`, `prefetch`
    # and `usage_store` used to sit beside it and each needed its own line here;
    # #1242 was three rounds (SM_20260911_190850, SM_20260914_114935,
    # SM_20260918_145241) refused at rung 0 because one of them was never
    # listed. They live in `app/` now, so `app/**` above covers them.
    "server.py",
    "requirements.txt",
    "requirements.lock",
    # #1073 (2026-09-22): the settled home for an optional solver — a package
    # that must NOT become a container-rebuild dependency. Admitting it is safe
    # because of two facts, both pinned by `test_the_dev_requirements_file_is_
    # never_an_install_target`: `touches_requirements` below keys on exactly the
    # two names above, and `rung_venv` installs from `requirements.lock` else
    # `requirements.txt` (gate.py:1800, :1825-1826). A third requirements file
    # can therefore neither trigger the candidate-venv rung nor be installed by
    # it, which is the whole point: a solver listed only here can never diverge
    # the live venv from the candidate.
    "requirements-dev.txt",
    "CLAUDE.md",
    "README.md",
    # Also #1073: the item's contract puts the dependency decision in SETUP.md,
    # and this path was unlisted, so no round could have landed it — the same
    # defect #1242 was for the root-level `prompt_surface.py`, found the same way.
    "SETUP.md",
    # #1449 / #1444 (2026-09-24): the wake-miss corpus writer, and only that
    # file — never a directory glob. `agent-services/**` would admit every
    # launcher and conf a round may not touch (the 2026-09-21 agent-llm-primary
    # restart is what those rails exist for); tests/test_automod_spec.py's
    # #1376 section pins that a widening here must name its path verbatim.
    "agent-services/livekit_worker.py",
    # #1883 / #1878 (2026-09-30): the tracked Qwen3-TTS patch, and again one
    # verbatim file rather than `agent-services/services/tts/*.patch` — the
    # #1376 rail refuses a wildcard spelling of a single file, and
    # tests/test_automod_spec.py pins both halves. Admitted for a reason the
    # line above does not share: `agent-services/services/tts/qwen3-tts/` is an
    # untracked vendored clone, so no launcher, conf or weight under it is in
    # the index, and this `.patch` is the only artefact of that integration a
    # commit can carry and a gate can see. #1878's round SM_20260930_063800
    # wrote the frame cap into it and died at rung 0 with the path bucketed
    # `unlisted` — the sole rung that ran. Applying the patch to the live clone
    # and restarting `agent-tts` stays a human action (SETUP.md); this entry
    # only makes the tracked half of that fix landable by a round.
    "agent-services/services/tts/qwen3-tts-local.patch",
    # #1301 / #1298 (2026-10-03): the tracked qmd collection template, one
    # verbatim path again and not `agent-services/conf/**` — that directory also
    # holds the tracked `livekit.yaml` and `livekit.yaml.runtime`, the 0600
    # live-credentials copy `.gitignore:95` keeps out of the index, so a
    # directory grant would widen a secret-bearing launcher config to buy one
    # text file. Admitted for the reason the two above do not share: the guard on
    # a stale template is a report, not a wall. The nightly check compares this
    # file with the config the daemon reads and records drift as "a report entry
    # and never an exit code"
    # (scripts/maintenance/qmd_index_maintenance.py:85-86, restated at :889),
    # then prints `cp ~/.config/qmd/index.yml agent-services/conf/qmd-index.yml`
    # (:156) for a person to run — and the `facts` drift sat reported-but-unfixed
    # for ten days, 2026-09-19 to 09-28, because no round could run it. What this
    # entry does NOT buy: the live file is outside the repo and stays unreachable,
    # so the direction stays live -> template, and once the tracked half is
    # writable the only thing between a bad rewrite and a stale contract is
    # tests/test_qmd_index_template.py.
    "agent-services/conf/qmd-index.yml",
    # #2278 / #2273 (2026-10-06): the voice turn-timeline module, one verbatim
    # file again. Round SM_20261006_062159 wrote #2273's clause 1
    # (`TurnTimeline.as_dict()`) into this module and its `gate.json` records the
    # only rung that ran: preflight, `paths outside the writable set:
    # ['agent-services/voice/timeline.py']`, bucket `unlisted`. Admitted for the
    # reason the three entries above do not share: the file is tracked, ordinary
    # voice-stack code, and the only thing between #2273 and a tests rung is this
    # line. What is NOT admitted is the directory — `agent-services/voice/**` is
    # #2278's step 1 as first written and it is illegal under #1376 clause 1:
    # measured against the path-exactness rail it admits 14 unnamed paths (the 13
    # tracked `agent-services/voice/*.py`, the timeline included, because a
    # wildcard admission is an unnamed one, plus the seeded
    # `agent-services/voice/probe.sh`), where this entry admits 0. Both halves are
    # pinned by tests/test_automod_spec.py's #2278 section.
    "agent-services/voice/timeline.py",
    # #2779 / #2774 (2026-10-15): the user-unit installer, one verbatim file
    # again. The round that needed it wrote #2774's arming fix into this script and
    # its `gate.json` records the only rung that ran — preflight, `paths outside
    # the writable set: ['agent-services/setup/install-services.sh']`, bucket
    # `unlisted`. Admitted for the reason the four entries above do not share: this
    # is the deploy half of the unit story. The unit files themselves are
    # `PROTECTED_GLOBS` (`agent-services/systemd/**`, `supervisor/**`) — a round may
    # edit one, but only by paying a guardian drill — while this script, which links
    # those units into `~/.config/systemd/user/`, runs `systemctl --user
    # daemon-reload`, and today merely PRINTS the `systemctl --user enable` a person
    # has to run, sits in no tuple at all. So the one file where a round could
    # change how a unit gets armed was unwritable while the units it arms are merely
    # drill-gated, and #2774's five clauses all wait on this line. What is NOT
    # admitted is the directory: `agent-services/setup/` holds 33 other tracked
    # paths — `setup-all.sh`, the vendored `patches/*.patch`, the version pins — and
    # every one of them stays `unlisted`; #1376 clause 1 prices a `setup/**` spelling
    # at exactly that many unnamed admissions. tests/test_automod_spec.py's #2779
    # section pins both halves, including the comment you are reading.
    "agent-services/setup/install-services.sh",
    # #3162 / #3161 (2026-10-22): the qmd index watcher, one verbatim file and NOT
    # the directory. The round that needed it wrote #3161's cost-block rewrite and
    # its `gate.json` records the only rung that ran — preflight, `paths outside
    # the writable set: ['agent-services/scripts/qmd-watcher.sh']`, bucket
    # `unlisted`, while the diff's other path, `tests/test_qmd_single_build.py`,
    # was already `allowed`. Admitted for the reason the five entries above do not
    # share: #3161's first three clauses are prose inside this file — the block above
    # `COOLDOWN_SEC` justifies a 60-second rebuild floor by quoting a corpus size (all
    # files, every collection, 7.5s) measured on 2026-09-19, and a reader cannot check
    # a number like that against a script, which is what #3161 asks be fixed. What is
    # NOT admitted is the directory: `git ls-files agent-services/scripts/` is 2 files,
    # so `agent-services/scripts/backup-openclaw.sh` — the vault backup job — stays
    # `unlisted`. #1376 clause 1 reports a `scripts/**` spelling as 2 admissions
    # nothing named (this file and that one), and `classify` additionally makes the
    # directory's probe `agent-services/scripts/probe.sh` writable — a path that is not
    # a file, is untracked so the rail cannot report it, and must never have to be one.
    # Whether a round should hold class authority over the
    # supervisor-owned launchers in that directory at all is a separate scope ruling,
    # not this line. What this entry also does not buy: the watcher runs from the copy
    # of these bytes `supervisord` started, so editing the block here changes no
    # running process until that service restarts — and a round never restarts one.
    # tests/test_automod_spec.py's #3162 section pins both halves, including the
    # comment you are reading.
    "agent-services/scripts/qmd-watcher.sh",
    # #3258 / #3252 (2026-10-24): the shipped end-of-turn detector — three verbatim
    # paths (the fp32 ONNX, plus the model's Apache-2.0 `LICENSE` and `NOTICE`) and NOT
    # the directory. The defect this admits a fix for is a clone that cannot boot the
    # voice worker: the shipped config names `models/turn-1-mini/onnx/turn-1-mini.step.onnx`,
    # that file is ignored rather than tracked (`git check-ignore -v` resolves it to
    # `agent-services/.gitignore:68`, the rule `models/`), and `build_turn_detector`
    # raises `RuntimeError` when it is absent with no `try` around its call site — so
    # `lloyd-agent-worker` dies at import of the worker manager on any machine that did
    # not fetch it out of band. #3252's route is to commit those three bytes, and its
    # triage recorded the path as landable because it appears in neither
    # `PROTECTED_GLOBS` nor `DENIED_GLOBS`. That premise was false and this entry is
    # where it stays false: `ALLOWED_GLOBS` is deny-by-default, so a path in no tuple at
    # all is `unlisted` and rung 0 refuses `unlisted` — measured at this round's base,
    # `classify` returned `unlisted` for all three and `check_scope` refused them as
    # `paths outside the writable set`. Two corrections that matter to the next reader,
    # because both were repeated in prose before anyone measured them: the nested
    # `agent-services/.gitignore` is `unlisted`, NOT `denied` — `DENIED_GLOBS` holds the
    # verbatim root name `.gitignore` and `_match` is whole-path `fnmatch` with no
    # basename component — so it is reachable by a future verbatim grant rather than
    # permanently walled off; and committing the bytes past the ignore rule is a
    # separate question from this one, which only decides whether a round may put them
    # in a diff at all (whether +21.8 MB of weights is the right route at all, against
    # fetching them from the model's public source, sits on #3252's owed list).
    # What is NOT admitted is the directory, and here the unwritten collateral is bytes
    # rather than a script: `agent-services/models/turn-1-mini/**` would also reach
    # `onnx/turn-1-mini.step.int8.onnx`, `config.json` and `SHA256SUMS` — three files
    # that sit on this disk untracked and unnamed, the int8 sibling not the model any
    # config key reads — and a `**` is by definition the #1376 clause 1 violation, since
    # it stops naming any file it reaches. The wider tree is the same argument with a
    # bigger denominator: `git ls-files agent-services/models/` is seven files today
    # (six `.onnx` weights and a `SOURCE` note, five of them the acoustic weights #1376
    # clause 2 rails) and `agent-services/models/**` reaches all seven, because
    # `fnmatch`'s `*` crosses `/`, plus every fetched model directory sitting untracked
    # on this disk — `smart-turn/`, `campplus/`, `parakeet-tdt-v3/`,
    # `nemo-streaming-480ms/`. #3258's item text asserted that spelling also covers
    # `agent-services/llm/models/`, the local LLM weight dump, and that is false as
    # written: `_match` anchors at the repo root and skips no path segment, so
    # `agent-services/models/**` cannot reach `agent-services/llm/models/…`. Keep the
    # conclusion and drop the comfort, because the spelling that does reach the dump is
    # one `**` away — `**/models/**` admits it — and the dump is the worst collateral in
    # the area precisely because it has no tracked weight for a rail to key on: exactly
    # one file is tracked under `agent-services/llm/` (`super_v3_reasoning_parser.py`)
    # against 188 GB of GGUF in the directory. tests/test_automod_spec.py's #3258 section
    # pins both spellings, including the comment you are reading, and pins that these
    # three paths are still ABSENT from `git ls-files` after this commit: the grant binds
    # for the round after the one that writes it, because rung 0 grades with the `spec`
    # the detached gate process imported from the live tree.
    "agent-services/models/turn-1-mini/onnx/turn-1-mini.step.onnx",
    "agent-services/models/turn-1-mini/LICENSE",
    "agent-services/models/turn-1-mini/NOTICE",
    "web/src/**",
    "web/index.html",
    "web/public/**",
    # #3646 (chrome-extension grant): the side-panel focus switch, not the directory.
    # Two verbatim paths and no glob, on #1376's rule: a directory holding a permission
    # surface is named file by file. `chrome-extension/manifest.json` is tracked here, and
    # in Chrome that file IS the grant — its `host_permissions` decide which origins the
    # extension may read — so editing it is a browser permission, not a TypeScript type.
    # `chrome-extension/**` would also take `dist/manifest.json`, `dist/sidepanel.html`,
    # `dist/assets/**`, every icon, the README and the other two background modules
    # (`url.ts`, `lloyd-client.ts`); `web/vite.chrome.config.ts` stays out on its own
    # merits — it lives under `web/`, and it sets `outDir` to `chrome-extension/dist` with
    # `emptyOutDir: true`, so the build entry point is refused even though one file of
    # that build's output is admitted. `chrome-extension/README.md` and the `icons/`
    # directories go with the directory: the README is the build command a round could
    # repoint at a different outDir, and the icons are the extension's identity.
    # What is granted is a shipped defect's own path pair. The `chrome.tabs.onActivated`
    # listener in `src/background/service-worker.ts` pushes a `focus-session` literal with
    # no `canCheck` (:293) while `pushFocus` (:80-99) is the only site that computes it, and
    # the tracked `dist/service-worker.js` carries the same omission into the bytes Chrome
    # loads — so switching to an already-loaded checkable tab blanks 'Check it out, Lloyd'
    # (`web/src/sidepanel/SidePanelApp.tsx:69` reads an omitted flag as false). #3598's fix
    # is one line plus a rebuild, and it could not be committed because rung 0 called both
    # paths `unlisted`. Admitting the build output is not a licence to author it: #3571 pins
    # every other `dist/` file to a source, and the rebuild belongs to the round that
    # changes the source — #3598's follow-on, not this entry, which changes no bytes under
    # `chrome-extension/`. Pinned by tests/test_automod_spec.py's
    # test_only_paths_the_grant_names_under_chrome_extension_may_be_admitted — renamed from
    # `test_only_a_verbatised_path_under_...` by #3769, which admitted one build-output
    # directory and so could no longer call every admitted path verbatim. The rule it holds,
    # and the manifest it exists to keep out, are unchanged by the rename.
    "chrome-extension/src/background/service-worker.ts",
    "chrome-extension/dist/service-worker.js",
    # #3769 (panel build-output grant): the side panel's shipped bytes, and the one
    # build-output directory this grant admits — `chrome-extension/dist/assets/`, which is
    # not the directory. #3646 admitted the worker pair above; the panel half has been
    # unreachable ever since. `web/src/sidepanel/**` is writable and the chunks those sources
    # build into are not, so a round that changed a panel string went red in
    # tests/test_chrome_extension_manifest_tracked.py with a message telling a person to
    # rebuild by hand, and the rebuild's own output came back `unlisted` and could not be
    # committed either: the drift was detectable and not repairable. `dist/sidepanel.html` is
    # named verbatim; `dist/assets/` is a glob: a chunk's name IS a hash of its bytes, so a source
    # change renames the chunk it emits, while a build of UNCHANGED source renames nothing (measured
    # twice: `41bc89de`); a verbatim list expires, so the glob is the grant. It is the ONLY wildcard
    # under this name-space, and the directory it reaches holds no permission surface:
    # `dist/manifest.json` is a SIBLING of `dist/assets/`, not a member, so it stays
    # `unlisted` — the distinction the rail in tests/test_automod_spec.py re-pins rather than
    # relaxes, because substituting `chrome-extension/**` or `chrome-extension/dist/**` for
    # this entry makes `chrome-extension/dist/manifest.json` classify `allowed`, and the
    # blanket spelling takes `chrome-extension/manifest.json` with it. Everything else in the
    # directory is refused for the reasons #3646 recorded, repeated here so the claim is
    # checkable beside the entry: `dist/manifest.json`, because `manifest.json` is Chrome's
    # permission grant and that file is its build output; `README.md`, the build command a
    # round could repoint at another outDir; `icons/` in both spellings, the extension's
    # identity; and `web/vite.chrome.config.ts`, the build entry point, which sets this
    # `outDir` with `emptyOutDir: true` and is refused on its own merits under `web/`.
    # Admitting the output is still not a licence to author it: the rebuild belongs to the
    # round that changes the source, so the round that wrote THIS comment touched no path
    # under `chrome-extension/` at all — pinned by tests/test_automod_spec.py's
    # test_the_admission_changes_no_verdict_but_the_two_paths_it_grants.
    "chrome-extension/dist/sidepanel.html",
    "chrome-extension/dist/assets/**",
    # #4037 / #4029 (2026-11-11): the decider installer, one verbatim file and NOT the
    # directory. The round that needed it was deleting it: #4029 removes the agent-decider
    # experiment, and that round's rung 0 refused one path — `paths outside the writable
    # set: ['agent-services/setup/setup-decider.sh']`, bucket `unlisted` — while the same
    # rung put the launcher and the unit its diff also deleted in the `protected` bucket,
    # where a round may take them by paying the drill. So the two files the loop already
    # governs were in scope and the third was not, and what rung 0 answers an `unlisted`
    # path with is "leave it out and report it under `human_paths`" — the route that filed
    # #4037, not a way to finish #4029. Admitted for a reason the nine agent-services
    # entries above do not share: nothing here is to be edited, only removed. The script
    # prepares a `.venvs/vllm-decider` and two checkpoints for that experiment, is called
    # by neither `setup-all.sh` nor `install-services.sh` (`git grep -c 'setup-decider' --
    # agent-services/setup/` returns nothing), and so is inert — the cost is 303 stale
    # lines that would rebuild a venv for a program that no longer exists: #4029 landed its
    # launcher and its supervisor unit at main's tip before this round opened, which makes
    # this file the last tracked part of the experiment, and it also discharged the one
    # ordering rule the item carried — the launcher used to die with three lines telling a
    # person to `run setup/setup-decider.sh`, and deleting this file under it would have
    # left that instruction pointing at nothing. It points at nothing now because the
    # launcher is gone, not because anything here arranged it;
    # tests/test_automod_spec.py's test_no_code_left_in_the_tree_points_at_the_installer
    # re-reads that state on every run.
    # What is NOT admitted is the directory: `git ls-files agent-services/setup/` is 35
    # tracked paths at this round's base, 34 of them `unlisted`, and 33 stay that way
    # beside this line and #2779's installer — `setup-all.sh`, `setup-djev.sh`,
    # `setup-llm.sh`, the vendored `patches/*.patch` and the version pins all included.
    # #1376 clause 1 prices a `setup/**` spelling at exactly those 34 unnamed admissions;
    # this one moves a single classification, 79 tracked `agent-services/` paths still
    # `unlisted` at the base against 78 with it, against the floor of 70 that rail is
    # sized on. What this entry does NOT buy is the deletion itself: rung 0 grades with
    # the `spec` the detached gate process imported from the live tree, so a widening
    # never binds for its own round, and the `git rm` belongs to the round after this one
    # lands — the round that follows has nothing left to wait for, and a person running the
    # two commands by hand is the cheaper route the item itself says so in.
    # tests/test_automod_spec.py's #4037 section pins both halves, including the comment
    # you are reading.
    "agent-services/setup/setup-decider.sh",
    # #4156 (2026-11-15): one document under `agent-services/` — its day-to-day
    # README — is writable by a round, verbatim and alone. It is writable because it is a
    # document, and it is the only thing under that path a document-shaped round has any
    # business editing. What it refuses is the whole directory, and the refusal is the
    # point: `agent-services/**` would admit every launcher and every supervisor conf, and
    # #1449's own line is quoted rather than paraphrased because the reason outlives the
    # edit — `agent-services/**` "would admit every launcher and conf a round may not touch
    # (the 2026-09-21 agent-llm-primary restart is what those rails exist for)".
    # The corpus is what prices that: 226 tracked files under `agent-services/` at this
    # round's base, of which 138 are `protected` (81 launchers under `bin/`, 15 supervisor
    # confs, 23 systemd units, 19 guardian scripts) and 78 were `unlisted`. Spelling the
    # directory instead would put all 78 into a round's writable set — 77 of them never
    # named beside this line — while moving none of the 138 `protected` verdicts, which is
    # also why #1376's rail keeps its teeth after this entry: 77 paths stay `unlisted`,
    # against the floor of 70 that rail is sized on. This line moves one classification.
    # Why this file earns an entry at all: it is the document the root `README.md`:243 links
    # as "the service layer, day to day", so a round sent to the service layer arrives here
    # by the documented path — and finds program rows naming scripts its confs do not run, a
    # conf's `; Previous occupant (revert target)` script presented as the live occupant, and
    # a venv table listing three absent venvs as installed, one of them "(live)". A round
    # that can read that and not correct it manufactures findings shaped exactly like #4156.
    # What this entry does NOT buy is the fix itself: rung 0 grades with the spec the
    # detached gate imports from the live tree, so a widening never binds for its own round.
    # The README's prose, and the three test pins that were withheld from the round this
    # unblocks, belong to #4145's next round.
    # tests/test_automod_spec.py's #4156 section pins all of it — the single moved
    # classification, the rail's corpus floor, and this comment's own wording.
    # Cost of widening here, learned the hard way in this round: an entry in this tuple sits
    # ~360 lines above `check_scope`, so every `path:NNN` citation below it moves too, and
    # `architecture/threat-model.md` cites `check_scope` by line number — re-pointing it is
    # forced into the same diff by #4045's anchor rail. #3646's clause-4 node used to refuse
    # exactly that; its #4156 note says what an admission may now carry.
    "agent-services/README.md",
    # #4532 (2026-11-24): the twelfth verbatim name, and the same shape as #1449's
    # `agent-services/livekit_worker.py` entry — `agent-services/**` is unlisted as a class,
    # so the one file is named here. What it is for: `idle-worker.py`'s `DATA_DIR` falls
    # back to `$HOME/lloyd-data` when `$LLOYD_DATA` is unset, and the daemon WRITES under
    # that root (its state dir, its log, its PID file), so inside a gate round, where
    # `$HOME` is the round's symlink farm, all three land on a wrong root without crashing
    # — #1525's non-answer. #4531 clause 1 is the conversion itself, and this entry is only
    # what makes it landable by a round: rung 0 grades with the spec the detached gate
    # imports from the live tree, so this grant binds on the NEXT round, not this one. It is
    # verbatim rather than `agent-services/services/idle-worker/**` because the sibling
    # `start.sh` hand-rolls the same root and stays unlisted until a person rules on it
    # (#4532's scope note): a directory pattern would say nothing and would admit both.
    # Appended here rather than beside the #1449 line it most resembles for the reason the
    # note immediately above records: an entry mid-tuple moves every `path:NNN` citation
    # below it, and `architecture/threat-model.md` cites `check_scope` by line number.
    # tests/test_automod_spec.py's #4532 section pins the single moved classification, that
    # no directory entry appeared, and this comment's own wording.
    "agent-services/services/idle-worker/idle-worker.py",
    "agent-services/docs/services.md", "agent-services/docs/voice-mode-integration.md",
)
PROTECTED_GLOBS: tuple[str, ...] = (
    "scripts/automod/**",
    "agent-services/guardian/**",
    "agent-services/systemd/**",
    "agent-services/supervisor/**",
    "agent-services/bin/**",
    "app/routers/health.py",
    "app/routers/automod.py",
    "app/supervisor_client.py",
    "app/lifecycle.py",
    "app/gitinfo.py",
)

DENIED_GLOBS: tuple[str, ...] = (
    ".gitignore",
    "pytest.ini",
    "config.yaml",
    "data/**",
    ".env",
    ".env.*",
    "web/package.json",
    "web/package-lock.json",
    "web/node_modules/**",
    "web/dist/**",
    "web/vite.config.*",
    "web/tsconfig*.json",
    "web/.env",
    "web/.env.*",
    ".git/**",
    ".venvs/**",
)

# Denied paths a round may still change when the change is comment-only.
# Verbatim names, never a glob. Each name's judge is in `COMMENT_ONLY_CHECKS`
# at the foot of this file: YAML, or for `.gitignore` its rule lines.
COMMENT_ONLY_GLOBS: tuple[str, ...] = ("config.yaml", ".gitignore")


def _yaml_tokens(text: str) -> list[tuple]:
    """The token stream with comments and positions dropped: what a value is."""
    import yaml
    return [(type(t).__name__, getattr(t, "value", None), getattr(t, "style", None))
            for t in yaml.scan(text)]


def comment_only_change(before: str, after: str) -> tuple[bool, str]:
    """Is `before` → `after` a change to comments and layout only?

    Two independent checks, both required: the scanner's token stream (which
    carries no comments) is identical, so no key, value, quoting style or
    ordering moved; and the parsed documents compare equal. A file that does
    not parse on either side is refused.
    """
    import yaml
    try:
        if _yaml_tokens(before) != _yaml_tokens(after):
            return False, "a key or value changed, not only comments"
        if yaml.safe_load(before) != yaml.safe_load(after):
            return False, "the parsed document changed"
    except yaml.YAMLError as exc:
        return False, f"does not parse: {str(exc)[:200]}"
    return True, "comments and layout only"


# Dotted key-path PREFIXES a round may never change in `config.yaml` (2026-10-05).
# A changed path matches when it equals a prefix or starts with `prefix + "."`.
# This is the config half of PROTECTED_GLOBS: the lock-out, the rollback path,
# the engine's identity, and the loop's own three sources.
CONFIG_DENIED_KEYS: tuple[str, ...] = (
    "mcp_servers",                    # the tool pool, `enabled`, `disabled_tools`: the lock-out itself
    "models",                         # engine slots, `expect_model`: what answers a turn
    "model",                          # the default model a turn routes to
    "subagents",                      # a Task child's model and tool set
    "server",                         # the backend's bind address: the rollback's health probe
    "services",                       # the service URLs the rollback and the canary reach
    "guardian",                       # the thing that performs every rollback
    "automod.enabled",                # the loop's master switch: a round may not switch itself off or on
    "automod.landing",                # restart/drain/squash: how a landing happens — the rollback path
    "workers.enabled",                # the pool that runs the loop
    "workers.slots",                  # the pool's depth: rounds + triages + 1, a restart-sized change
    # #2344: arming the fact-expiring write gate. `mode()` in agent_mcp/
    # fact_write_gate.py reads this key with no guard, so until now the only
    # thing reserving `mode: "on"` was config.yaml's own comment. Arming it is
    # Alan's call plus a measured `knowledge_update` gain (#1487). Dotted
    # `write_gate`, NOT `knowledge_graph`: `knowledge_graph.write_enabled` is a
    # tunable a round may change — see the test of the same shape.
    "knowledge_graph.write_gate",
    # #3472: the two Discord routing keys `skills/nightly-reflection-config/SKILL.md`
    # refused in prose only. `discord.token` was caught all along, because `token`
    # happens to be a denied LEAF name; `home_channel` and `owner_id` were admitted,
    # so an unattended run could repoint every alert the fleet emits at the channel
    # and owner Alan ruled stay unset (`discord.home_channel: null` is a ruling, not
    # an unset credential — see that skill's pinned row and
    # `topics/retired-decisions-alan-s-rulings-do-not`). Dotted exact paths, not the
    # bare leaf names: `owner_id` is a routing key, not a credential, and fencing the
    # spelling would freeze every unrelated key that shares it.
    "discord.home_channel",
    "discord.owner_id",
)

# The loop's own three worker sources are fenced by LEAF, not by prefix. The
# first cut of the lane denied `workers.sources.autocode` whole, and the first
# thing that refused was one of the five stalled tunables the lane was built
# for: `workers.sources.autocode.reasoning_bank`, an `off | on | ab` knob whose
# A/B readout (#1677) the owed-check job rules on. What a round must not touch
# on its own sources is the control surface — whether they run, how many at
# once, on which model, for how long, and whether owed-check applies its
# answers — which is the config half of what `PROTECTED_GLOBS` is for code.
# Every other key under them (`reasoning_bank`, `retriage_spent`,
# `expire_spawns_after_days`, `sweep`, `spawn_cap`, …) is a tunable.
# `resume_max_per_round` (2026-12-24) is "for how long" by another name: how
# many more turns one round may have in its author's session
# (`autocode._resume_if_refused`), so a round may not raise its own.
CONFIG_LOOP_SOURCES: tuple[str, ...] = ("autocode", "autotriage", "owed-check")
CONFIG_LOOP_SOURCE_LEAVES: frozenset[str] = frozenset({
    "enabled", "max_inflight", "model", "max_turns", "max_duration_seconds", "apply",
    "resume_max_per_round",
})

# Leaf key NAMES denied anywhere in the tree: an endpoint, a device, a credential.
CONFIG_DENIED_LEAVES: frozenset[str] = frozenset({
    "base_url", "url", "host", "port", "expect_model",
    "device", "devices", "gpu", "cuda_visible_devices",
    "token", "api_key", "password", "secret",
})

#: The names of the blocks `CONFIG_DENIED_KEYS` denies WHOLE: its undotted
#: entries, derived rather than hand-copied so the two cannot drift. Used only by
#: the added/removed-node lane of `_fenced_reason` (#3472). A block denied at the
#: top level must not be able to arrive one level down: `automod.guardian` is
#: under no denied prefix (`guardian` is not a dotted prefix of it, and neither is
#: `automod.landing`), so before this the whole rollback engine could be
#: introduced as a nested block and read as inside the fence. A value change to an
#: unrelated key that merely shares one of these spellings (`whisper.model`) is
#: untouched — the name rule fires only where a node appeared or disappeared
#: whole, which is the case the differ used to leave unjudged.
CONFIG_DENIED_BLOCKS: frozenset[str] = frozenset(
    key for key in CONFIG_DENIED_KEYS if "." not in key
)

#: How many changed paths an admitting reason lists before "…".
_CONFIG_REASON_PATHS = 10


def _config_denied_prefix(path: str) -> str | None:
    for prefix in CONFIG_DENIED_KEYS:
        if path == prefix or path.startswith(prefix + "."):
            return prefix
    parts = path.split(".")
    if parts[:2] == ["workers", "sources"] and len(parts) >= 3 and parts[2] in CONFIG_LOOP_SOURCES:
        # Adding or removing the whole source block, or one of its control leaves.
        if len(parts) == 3 or parts[3] in CONFIG_LOOP_SOURCE_LEAVES:
            return ".".join(parts[:4])
    return None


def _denied_block_rule(path: str) -> str | None:
    """Refuse a block denied WHOLE at the top level for arriving one level down.

    `automod.guardian` sits under no denied prefix — `guardian` is not a dotted
    prefix of it, and neither is `automod.landing` — so prefix-matching alone read a
    nested rollback engine introduced under an existing `automod:` as inside the
    fence (measured on the live file 2026-10-27: `automod:` is config.yaml:1436 with
    children `enabled`/`chamber`/`gate`/`review`/`landing` and no `guardian`). The
    caller invokes this only for a node that appeared or vanished whole, which is
    where the block-name spelling matters: an ordinary value change to an unrelated
    key that merely shares one of these names (`whisper.model`) stays a tunable.
    """
    leaf = path.rsplit(".", 1)[-1]
    if "." in path and leaf in CONFIG_DENIED_BLOCKS and _config_denied_prefix(path) is None:
        return f"`{path}` is a denied block name (`{leaf}`)"
    return None


def _denied_paths_under(node, prefix: str) -> list[tuple[str, object]]:
    """Every denied dotted path inside `node`, with its value, depth-first.

    A deny rule has to be checked against the keys INSIDE a block, not only the
    block's own name — which is what `agent_mcp/config_writer.py`'s
    `_check_denied_keys` has done since the 2026-06-04 TTS-credential incident, when
    a whole `providers.qwen_tts` block carrying a real credential walked past a fence
    keyed on the file path. This is that walk, widened to the dotted prefixes, the
    loop-source control leaves and the nested block names rather than the flat leaf
    list that incident left behind. A list is a leaf, so its items get no paths of
    their own and a denied key cannot hide in one; only a `${` placeholder can, and
    that is judged on the whole value.
    """
    found: list[tuple[str, object]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            inner = f"{prefix}.{key}" if prefix else str(key)
            leaf = inner.rsplit(".", 1)[-1]
            if (_config_denied_prefix(inner) is not None or leaf in CONFIG_DENIED_LEAVES
                    or ("." in inner and leaf in CONFIG_DENIED_BLOCKS)):
                found.append((inner, value))
            else:
                found.extend(_denied_paths_under(value, inner))
    return found


def _diff_paths(before, after, prefix: str = "") -> dict[str, tuple]:
    """Changed dotted key paths → (before-value, after-value, block rule or None).

    A list is a leaf. The function recurses into a node only when it exists on BOTH
    sides, since those are the branches whose individual leaves moved; a subtree that
    appeared or vanished is therefore reported at its block. #3472 closed the hole
    that left: an added or removed block now ALSO reports every denied key inside it
    (`_denied_paths_under`) as a path of its own, so the fence judges those and a
    refusal names the deepest one — `discord.token`, not `discord` — however deep it
    sits. The third slot carries the one rule that cannot be read off a path alone:
    a denied WHOLE-block name arriving below the top level (`automod.guardian`). A
    wholly benign added block gains no paths and lands. For a modified leaf the two
    value slots keep their old meaning: the placeholder rule judges either side.
    """
    out: dict[str, tuple] = {}
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(set(before) | set(after), key=str):
            path = f"{prefix}.{key}" if prefix else str(key)
            if key not in before:
                out[path] = (None, after[key], _denied_block_rule(path))
                for inner, value in _denied_paths_under(after[key], path):
                    out[inner] = (None, value, _denied_block_rule(inner))
            elif key not in after:
                out[path] = (before[key], None, _denied_block_rule(path))
                for inner, value in _denied_paths_under(before[key], path):
                    out[inner] = (value, None, _denied_block_rule(inner))
            else:
                out.update(_diff_paths(before[key], after[key], path))
    elif before != after:
        out[prefix] = (before, after, None)
    return out


def _has_placeholder(value) -> bool:
    if isinstance(value, str):
        return "${" in value
    if isinstance(value, dict):
        return any(_has_placeholder(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_placeholder(v) for v in value)
    return False


def config_value_change(before: str, after: str) -> tuple[bool, str, list[str]]:
    """Is `before` → `after` a value change to `config.yaml` inside the fence?

    Returns (ok, reason, changed_paths). Pure: no git, no file system. Both
    sides must parse to a mapping. The changed paths are the recursive diff
    of the two documents — added, removed and modified leaves, a list
    compared whole. Refused when any changed path sits under a
    `CONFIG_DENIED_KEYS` prefix, names a `CONFIG_DENIED_LEAVES` leaf, carries a
    `${` placeholder on either side, or removes a top-level key; the reason
    names every offending path and the rule that caught it. A block that
    appeared or vanished whole is judged by the keys inside it as well, and
    those are what the reason names — so adding `guardian:` under an existing
    `automod:` is refused as `automod.guardian`, and a new `discord:` block
    carrying a `token:` as `discord.token`, never as the block's own name (#3472;
    the differ reported one path for a whole added block and nothing below it was
    ever judged, so both refusals used to come back `ok=True`).
    """
    import yaml
    docs = []
    for side, text in (("before", before), ("after", after)):
        try:
            doc = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            return False, f"{side} does not parse: {str(exc)[:200]}", []
        if not isinstance(doc, dict):
            return False, f"{side} is not a mapping", []
        docs.append(doc)
    diff = _diff_paths(docs[0], docs[1])
    changed = sorted(diff)
    if not changed:
        return False, "no value changed", []
    # Per changed path, the three rules that were always there — denied prefix,
    # denied leaf name, placeholder on either side (replacing `${LIVEKIT_API_KEY}`
    # with a literal is the secret-in-the-tree path) — plus the differ's own verdict
    # on the node, which for an added or removed block is about the keys INSIDE it
    # (its third slot, #3472). A removed block can be accused by both, so the
    # accumulate dedupes rather than naming one offence twice.
    offences: list[str] = []

    def accuse(text: str) -> None:
        if text not in offences:
            offences.append(text)

    for path in changed:
        old, new, block_rule = diff[path]
        if block_rule:
            accuse(block_rule)
        prefix = _config_denied_prefix(path)
        if prefix is not None:
            accuse(f"`{path}` is under the denied key `{prefix}`")
        leaf = path.rsplit(".", 1)[-1]
        if leaf in CONFIG_DENIED_LEAVES:
            accuse(f"`{path}` is a denied leaf name (`{leaf}`)")
        if _has_placeholder(old) or _has_placeholder(new):
            accuse(f"`{path}` carries a `${{` placeholder — secrets reach "
                   f"config.yaml only that way")
        if "." not in path and new is None:
            accuse(f"`{path}` is a top-level key and the change removes it")
    if offences:
        return False, "; ".join(offences), changed
    shown = ", ".join(changed[:_CONFIG_REASON_PATHS])
    if len(changed) > _CONFIG_REASON_PATHS:
        shown += f", … (+{len(changed) - _CONFIG_REASON_PATHS} more)"
    return True, f"value change within the fence: {shown}", changed


def _match(path: str, globs: tuple[str, ...]) -> bool:
    for pattern in globs:
        if fnmatch.fnmatch(path, pattern):
            return True
        # fnmatch's `*` crosses `/`, but `a/**` should also match `a/b/c.py`
        # and, for a directory pattern, the directory's own entries.
        if pattern.endswith("/**") and (
            path == pattern[:-3] or path.startswith(pattern[:-2])
        ):
            return True
    return False


def normalize(path: str) -> str | None:
    """Return a clean repo-relative POSIX path, or None if it escapes the repo."""
    if not path or not isinstance(path, str):
        return None
    p = path.strip().replace("\\", "/")
    if not p or p.startswith("/"):
        return None
    parts = PurePosixPath(p).parts
    if any(part == ".." for part in parts):
        return None
    parts = tuple(part for part in parts if part not in (".", ""))
    if not parts:
        return None
    return "/".join(parts)


def classify(path: str) -> str:
    """Return 'denied' | 'protected' | 'allowed' | 'unlisted' for one path.

    Order is the whole point: **denied beats everything**, including an
    explicit entry in a run spec's `writable_paths`. A round cannot widen its
    own permissions by asking nicely.
    """
    norm = normalize(path)
    if norm is None:
        return "denied"
    if _match(norm, DENIED_GLOBS):
        return "denied"
    if _match(norm, PROTECTED_GLOBS):
        return "protected"
    if _match(norm, ALLOWED_GLOBS):
        return "allowed"
    return "unlisted"


def classify_all(paths: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"allowed": [], "protected": [], "denied": [], "unlisted": []}
    for p in paths:
        out[classify(p)].append(p)
    return out


def check_scope(paths: list[str], *, contents=None
                ) -> tuple[bool, str, dict[str, list[str]]]:
    """Gate rung 0's diff-scope check.

    Returns (ok, reason, buckets). `ok` is False if anything is denied or
    unlisted. Protected paths are permitted here — they are what turns on the
    rollback drill (the `drill` rung), handled by the caller.

    `contents(path) -> (before, after)` lets a denied path in
    `COMMENT_ONLY_GLOBS` through on content, judged by the pair registered for
    that name in `COMMENT_ONLY_CHECKS`: its comment-only check first (the path
    moves to the `comment_only` bucket), then a value change where the file has
    a value judge (`config_value_change`, for YAML only — the path moves to
    `config_value`, which turns the drill on; see `requires_drill`). Without it,
    or when every judge refuses, the path stays denied and the reason carries the
    key-level explanation. A file with no value judge — `.gitignore` — is refused
    on its comment answer alone: there a rule line moved, and no lane ships one.

    The same `contents` callable feeds the second content judge in this function,
    and it judges the opposite direction (#4932). `COMMENT_ONLY_CHECKS` admits a
    denied path on what its bytes do; `guardrails.findings_for` refuses an ALLOWED
    path on what its bytes remove. For every constant registered in
    `scripts/automod/guardrails.py` and present on either side of the diff, the
    symbol's VALUE is resolved out of both sides and a strict reduction — a member
    gone from a set, a glob dropped from a tuple, one source's inner tuple
    shrinking under an unchanged key count, a registered symbol or file that
    vanished — becomes a named finding. The finding is always recorded under the
    `guardrail_shrink` bucket; whether it also refuses the round is
    `guardrails.GUARDRAIL_MODE`, which lives in that denied file and so is not
    this loop's to flip. Unreadable fails closed: a judge that skipped the file it
    could not parse would be the fence as decoration, and T-24's mitigation cell
    would still read `nothing refuses the diff`.
    """
    buckets = classify_all(paths)
    buckets["comment_only"] = []
    buckets["config_value"] = []
    buckets["guardrail_shrink"] = []
    why_not: list[str] = []
    for p in list(buckets["denied"]):
        norm = normalize(p)
        if contents is None or norm not in COMMENT_ONLY_GLOBS:
            continue
        try:
            before, after = contents(p)
        except Exception as exc:  # noqa: BLE001 — unreadable is not comment-only
            why_not.append(f"{p}: cannot read both sides: {exc}")
            continue
        comment_check, value_check = COMMENT_ONLY_CHECKS[norm]
        ok, why = comment_check(before, after)
        if ok:
            buckets["denied"].remove(p)
            buckets["comment_only"].append(p)
            continue
        if value_check is None:
            why_not.append(f"{p}: {why}")
            continue
        ok, why_value, _changed = value_check(before, after)
        if ok:
            buckets["denied"].remove(p)
            buckets["config_value"].append(p)
            continue
        why_not.append(f"{p}: {why}; as a value change: {why_value}")
    # Both refusals name what to do instead. A round that needs a path the
    # loop may never touch used to be told only that it could not have it,
    # and the move it then reached for was `git add -f` — which defeats the
    # scope check rather than reporting past it. `data/**` and `.gitignore`
    # are both denied, so a JSON data record has no home in the repo at all:
    # the automod state dir is where one goes.
    _MOVE = ("Leave it out of the diff, land the rest, and report it under "
             "`human_paths` in your outcome so owed-check can route it. NEVER "
             "`git add -f`. If you need to record structured data, write it "
             "to the automod state dir (~/.local/state/lloyd-automod/), not "
             "into the repo.")
    if buckets["denied"]:
        only = (f" A comment-only edit to {', '.join(COMMENT_ONLY_GLOBS)} is "
                f"allowed, and so is a value change outside the denied keys "
                f"(spec.CONFIG_DENIED_KEYS / CONFIG_DENIED_LEAVES) in "
                f"{', '.join(sorted(CONFIG_VALUE_GLOBS))}; this one is "
                f"not ({'; '.join(why_not)})." if why_not else "")
        return False, (f"denied paths in diff: {sorted(buckets['denied'])}.{only} "
                       f"{_MOVE}"), buckets
    if buckets["unlisted"]:
        return False, (f"paths outside the writable set: "
                       f"{sorted(buckets['unlisted'])}. {_MOVE}"), buckets
    # The guardrail rung of rung 0 (#4932). Reached only for a diff that is
    # otherwise in scope: a denied or unlisted path is refused on its own terms
    # first, and the registry file is denied, so a round can never reach the
    # judge that guards it with an edit to the judge.
    shrink = _guardrail_findings(paths, contents)
    if shrink:
        buckets["guardrail_shrink"] = shrink
        if _guardrail_blocks(shrink):
            return False, (
                f"guardrail reduction in diff: {'; '.join(shrink)}. A "
                f"registered guardrail may grow in this loop and may not shrink "
                f"in it: the change reaches `main` as a human commit, or under a "
                f"`human-only:` clause on the item naming the constant "
                f"(`scripts/automod/backlog.py::is_human_only`), which the loop "
                f"parks rather than attempts. Registry and mode constant: "
                f"{_REGISTRY_PATH}."), buckets
    return True, "in scope", buckets


def _guardrail_findings(paths: list[str], contents) -> list[str]:
    """Named findings for a registered guardrail this diff reduces or cannot
    read, from `scripts/automod/guardrails.py`. Empty with no `contents`, no
    registered path in the diff, or an import that will not resolve.

    Imported lazily and defensively for the same reason `config_value_change`
    imports `yaml` inside its body: rung 0 must not die because a sibling module
    is unimportable, because a refusal here with the wrong reason is a round that
    aborts on an infrastructure fault. The import is therefore recorded rather
    than trusted — `test_an_unimportable_registry_is_a_finding_not_a_silence` pins that the
    recorded form is a finding, never a silence, so the one degenerate case where
    this judge cannot run still surfaces in the gate record instead of reading as
    "no guardrail moved".
    """
    if contents is None:
        return []
    try:
        from scripts.automod import guardrails
    except Exception as exc:  # noqa: BLE001 — unreadable fails closed
        return [f"{_REGISTRY_PATH} unreadable: cannot import the registry "
                f"({type(exc).__name__}: {exc}); fails closed"]
    return guardrails.findings_for(paths, contents)


def _guardrail_blocks(findings: list[str]) -> bool:
    """Whether findings refuse the round, per the registry's mode constant."""
    try:
        from scripts.automod import guardrails
    except Exception:  # noqa: BLE001 — the finding above already fired; refuse
        return True
    return guardrails.blocks(findings)


#: Spelled out rather than imported so the denial reason names its path even when
#: the registry module itself is the thing that failed to import.
_REGISTRY_PATH = "scripts/automod/guardrails.py"


def requires_drill(paths: list[str], *, buckets: dict[str, list[str]] | None = None) -> bool:
    """True when the diff touches the rollback path and must pass the drill.

    By paths alone: any `protected` path. With rung 0's `buckets` passed, a
    non-empty `config_value` bucket also arms it: a value change to
    `config.yaml` is boot-affecting, so the bound on it is how it lands —
    through a live rollback drill — the same shape `protected` has for code.
    The bucket is content-judged, so the paths-only call cannot see it.
    """
    if buckets is not None and buckets.get("config_value"):
        return True
    return bool(classify_all(paths)["protected"])


def touches_requirements(paths: list[str]) -> bool:
    return any(normalize(p) in ("requirements.txt", "requirements.lock") for p in paths)


def validate_code_run_spec(spec: dict) -> str | None:
    """Validate a code round's run_spec. Returns None on success, else a reason.

    Layers over `scripts.autoresearch.common.validate_run_spec`, which only
    hard-checks that `mutation_scope.writable_paths` is a list. For code rounds
    the entries are repo-relative globs rather than the absolute .md paths the
    prompt pipeline produces, so they need their own shape check.
    """
    try:
        from scripts.autoresearch.common import validate_run_spec
    except Exception:  # pragma: no cover - import guard
        validate_run_spec = None  # type: ignore
    if validate_run_spec is not None:
        base = validate_run_spec(spec)
        if base:
            return base

    scope = (spec.get("mutation_scope") or {}).get("writable_paths")
    if not isinstance(scope, list):
        return "mutation_scope.writable_paths must be a list"
    for entry in scope:
        if not isinstance(entry, str):
            return f"writable_paths entry is not a string: {entry!r}"
        if normalize(entry.replace("**", "x")) is None:
            return f"writable_paths entry is not a safe relative path: {entry!r}"

    code = spec.get("code")
    if not isinstance(code, dict):
        return "missing required key: code"
    for key in ("base_commit", "branch"):
        if not code.get(key):
            return f"code.{key} is required"
    return None


# ── the judges (2026-11-22) ──────────────────────────────────────────────
# Appended at the foot, not written into the tuples above, because every entry
# up there moves the `path:NNN` citations below it. Both names are read at call
# time by `classify` and `_config_denied_prefix`, so extending them here is the
# same as listing them there.
#
# The three worker sources that hold a judge's prompt take the drill like the
# rest of the loop's own code. Priced before it was added: of the last 500
# landings (2026-10-30..11-22) 12 touched one of the three (2.4%; autotriage 3,
# autocode 5, owed_check 6), and `protected` costs a round the `drill` rung and
# nothing else — one rehearsed rollback, ~35 s. `scripts/automod/review.py`,
# `owed.py` and `item_class.py` were protected already.
JUDGE_SOURCE_GLOBS: tuple[str, ...] = (
    "workers/sources/autotriage.py",
    "workers/sources/autocode.py",
    "workers/sources/owed_check.py",
)
PROTECTED_GLOBS = PROTECTED_GLOBS + JUDGE_SOURCE_GLOBS

# The loop may not switch off the rung that measures its own judges
# (`scripts/automod/judgment_replay.py`), nor flip the preference its own
# selection runs on (`automod.selection.*`, read by `select_confirmed`).
# Dotted, so neither joins `CONFIG_DENIED_BLOCKS`; the rest of `automod.gate`
# stays a tunable.
JUDGE_CONFIG_DENIED_KEYS: tuple[str, ...] = (
    "automod.gate.judgment_replay",
    "automod.selection",
    # Nor arm the source that measures it and files work from the measurement
    # (`enabled`, `file_items`, `file_lowest`): the loop choosing its own
    # intake is the step a person turns on, after the noise floors are read.
    "workers.sources.fitness",
)
CONFIG_DENIED_KEYS = CONFIG_DENIED_KEYS + JUDGE_CONFIG_DENIED_KEYS

#: Nor may a round change how its own tests rung is measured
#: (`scripts/automod/affected_tests.py`): a selection that skips tests is a safety
#: change, and its shadow is the evidence it would be decided on.
GATE_SELECTION_DENIED_KEYS: tuple[str, ...] = ("automod.gate.test_selection",)
CONFIG_DENIED_KEYS = CONFIG_DENIED_KEYS + GATE_SELECTION_DENIED_KEYS

#: Nor arm, or loosen, the unattended work-root pruner (`scripts/automod/hygiene.py`):
#: `apply_unattended` is a deleter that runs with no one watching, and its ages are
#: what stands between it and a checkout somebody is still using.
HYGIENE_DENIED_KEYS: tuple[str, ...] = ("automod.hygiene",)
CONFIG_DENIED_KEYS = CONFIG_DENIED_KEYS + HYGIENE_DENIED_KEYS


# ---------------------------------------------------------------------------
# the `.gitignore` comment lane (#4721), and the registry naming which judge
# judges which denied name
# ---------------------------------------------------------------------------
#
# This section sits below the last line-numbered citation into this file. There
# are exactly three of those (`git grep -ho 'automod/spec\.py:[0-9]\+'` ->
# `:138`, `:327`, and `check_scope` at `:766`, which T-24 in
# `architecture/threat-model.md` cites), and inserting above one silently
# un-anchors it — the same reason `ALLOWED_GLOBS` appends rather than
# interleaves, recorded beside that tuple. Python binds these names at call
# time, so living below `check_scope` costs nothing: the only thing that would
# break is a caller at import time, and there is none.


def gitignore_rule_lines(text: str) -> tuple[str, ...]:
    """The rule lines of an ignore-file body, in order, byte-for-byte.

    A line is a rule unless it is blank or its FIRST NON-SPACE character is
    `#`, which is git's own reading: `  # cache` is a comment, while
    `foo/ # keep` is one pattern whose name happens to contain a space and a
    hash. Lines come back unstripped, so trailing whitespace on a rule is a
    rule change and not layout.
    """
    return tuple(line for line in text.splitlines()
                 if line.strip() and not line.lstrip().startswith("#"))


def gitignore_comment_only_change(before: str, after: str) -> tuple[bool, str]:
    """Is `before` -> `after` a change to comments and blank lines only?

    `.gitignore`'s answer to `comment_only_change`, and it cannot BE that
    function. Measured on the committed file, the YAML judge answers
    `does not parse` for EVERY diff, comment-only ones included: line 20 is
    `*.tsbuildinfo` and `*` opens a YAML alias, so the shared judge would refuse
    a reworded comment forever and admit nothing. Where a body is simple enough
    to parse, YAML reads the whole file as one plain scalar — it would be
    comparing an accident of that grammar, not the pattern set git applies.
    Either way the verdict has to come from a reader of this file's own grammar.

    True only when the two sides' `gitignore_rule_lines` are byte-identical in
    order, so what may move is a comment, an indented comment, or a blank line.
    False when a rule is added, deleted or reordered, and false when a mid-line
    `#` changed (`foo/ # keep` -> `foo/ # drop`): there the hash is part of the
    pattern name, so the pattern itself changed.
    """
    before_rules, after_rules = (gitignore_rule_lines(before),
                                 gitignore_rule_lines(after))
    if before_rules == after_rules:
        return True, "comments and blank lines only"
    if len(before_rules) != len(after_rules):
        return False, (f"a rule line was added or deleted ({len(before_rules)} "
                       f"rule lines before, {len(after_rules)} after)")
    # Same length and not equal, so some position differs: `next` cannot raise.
    changed = next(i for i, (b, a) in enumerate(zip(before_rules, after_rules))
                   if b != a)
    return False, (f"rule line {changed + 1} changed, not only comments: "
                   f"{before_rules[changed]!r} -> {after_rules[changed]!r}")


#: The content judges for each name in `COMMENT_ONLY_GLOBS`, as the pair
#: `check_scope` tries them: (comment-only check, value check or None). A name
#: in the tuple with no entry here raises a KeyError at rung 0 rather than
#: falling back to a judge written for another file's grammar; the pin in
#: tests/test_automod_spec.py is what stops that ever being reached.
COMMENT_ONLY_CHECKS: dict[str, tuple] = {
    "config.yaml": (comment_only_change, config_value_change),
    ".gitignore": (gitignore_comment_only_change, None),
}

#: The names with a second lane out of the denial: a value change inside the
#: fence. Only a YAML file has one, because `config_value_change` is a YAML
#: check — `.gitignore` does not appear here. Its rule lines are the whole of
#: what the file does, so either a comment moved or a rule did, and there is no
#: third answer to give rung 0.
CONFIG_VALUE_GLOBS: frozenset[str] = frozenset(
    name for name, (_comment, value) in COMMENT_ONLY_CHECKS.items()
    if value is not None)


# ── the guardrail registry is denied to this loop (#4932) ──────────────────
# Appended here for the reason the two paragraphs above this line give: the
# `path:NNN` citations into this file are anchored on line numbers, and an entry
# inside `DENIED_GLOBS` sits above every one of them. Read at call time by
# `classify`, so living at the foot costs nothing.
#
# The file that names the ceiling this loop may not narrow cannot be edited by
# this loop. That is not belt-and-braces: `GUARDRAIL_MODE` in it is the arming
# switch of the refusal, and an entry the loop could delete is an entry that
# guards nothing — the same reasoning that puts `automod.enabled` and
# `automod.gate.test_selection` in `CONFIG_DENIED_KEYS` rather than in a value
# lane. A reduction of a registered constant therefore reaches `main` one of two
# ways: as a human commit, or under a `human-only:` clause on the item naming the
# constant (`scripts/automod/backlog.py::is_human_only`), which the loop parks
# rather than attempts. Nothing here changes either route, and nothing here can:
# the judge's own source is now outside the writable set, so a round that wanted
# to switch it off is refused at rung 0 with this path in the reason.
DENIED_GLOBS = DENIED_GLOBS + ("scripts/automod/guardrails.py",)
