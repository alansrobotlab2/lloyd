---
title: Desktop computer use
status: implemented
updated: 2026-12-24
---

# Desktop computer use

Lloyd can look at Alan's desktop and, when Alan lends it, drive it: capture a
window, read its interactable elements, click, type, press keys, scroll, drag,
set values. The design follows Nous Research's Hermes Agent `computer_use`
tool (MIT, `github.com/NousResearch/hermes-agent`, `tools/computer_use/`). The
backend, the lease and the dispatch rules are Lloyd's own, because this
desktop is Hyprland on Wayland and the seat is shared with a person.

Code:

| Piece | Where |
|---|---|
| Tools `desktop_capture`, `desktop_act` | `agent_mcp/desktop/__init__.py` |
| Hyprland backend (windows, grim, wtype, sendshortcut, helper client) | `agent_mcp/desktop/hypr.py` |
| Hard refusals (key combos, typed text, denied windows) | `agent_mcp/desktop/guards.py` |
| AT-SPI + uinput helper, system python | `agent-services/bin/lloyd-desktop-helper.py` |
| Lease | `app/desktop_lease.py`, file `~/lloyd-data/desktop/lease.json` |
| Desktop tab routes | `app/routers/desktop.py`, `web/src/components/pages/DesktopPage.tsx` |
| Images through the harness | `app/harness/tool_images.py` |
| Config | `desktop:` and `harness.images:` in `config.yaml` |
| Tests | `tests/test_desktop_module.py`, `tests/test_desktop_frame_mirror.py`, `tests/test_tool_images.py` |

## 1. What Hermes does, and what transferred

Hermes exposes one `computer_use` tool with an `action` discriminator. It speaks
MCP over stdio to `cua-driver` (trycua/cua, Rust, MIT). The loop is:

1. `capture(mode="som")` returns a screenshot plus a numbered list of
   interactable elements.
2. `click(element=N)` acts through accessibility where it can, and by pixel
   where it cannot.
3. Every result carries a `verdict` saying whether the effect was confirmed.
   The model re-captures to check anything unverified.

Around that loop it adds hard-blocked key combos and typed patterns,
per-action approval, screenshot dedup and eviction, an auxiliary vision model
for text-only models, and a private "Bot Screen" desktop with a human/agent
lease.

What transferred as-is:

- the capture → element index → act → verify loop;
- the element list format and the verdict and decision fields;
- the blocked combos and typed patterns;
- the unchanged-screen dedup rule (omit twice, then re-send);
- the outbound image cap and the eviction placeholder;
- the aux-vision prompt;
- the "stale element index is an error, never a guess" rule.

What did not transfer:

- **cua-driver itself.** Its supported Linux path is X11/XWayland (XTEST +
  AT-SPI), and its Linux validation document lists Hyprland as not validated.
  Every client on this desktop is native Wayland. The backend here uses the
  compositor's own tools instead.
- **Per-action approval.** A chat turn has no approval channel. It is replaced
  by a lease that the human grants for a period and can revoke by moving the
  mouse.
- **One tool.** A single tool cannot be both read-only (capture) and
  side-effecting (act), and Lloyd's annotations decide plan mode, parallel
  batches and the effect ledger. So there are two tools.

## 2. The backend (Hyprland, measured 2026-09-23)

| Need | Mechanism | Notes |
|---|---|---|
| Windows | `hyprctl clients/activewindow/monitors -j` | Matching goes address → exact class → exact title → substring. No match is an error that lists the windows; it never falls back to the focused one. |
| A window's pixels | `grim -T <stableId>` | ext-image-copy-capture reads the toplevel itself. It works on a window two workspaces away and on an occluded one. |
| The screen | `grim -g` over the monitor | Image only, no elements. |
| Downscale | `grim -s` | The longest edge is at most `max_dimension` (1456). JPEG q85 is ~150 KB, against ~1 MB as PNG. |
| Elements | AT-SPI in the helper | Interactable roles that are showing, with window-relative bounds. On Wayland, AT-SPI "screen" extents are window-relative, and an unlaid-out widget reports INT_MIN; both give `bounds: null`. |
| Background click | AT-SPI `do_action` | The pointer does not move. This is the first rung of the ladder. |
| Pixel click, wheel, drag | `hyprctl dispatch movecursor` then a uinput device | The helper owns a virtual relative mouse with three buttons, two wheels and modifier keys. A nudge (+1, -1) makes the compositor deliver motion at the warped position. |
| Keys to the focused window | `wtype` | Uses the virtual-keyboard protocol. |
| Hotkey to an unfocused window | `hyprctl dispatch sendshortcut MODS,KEY,address:` | Hyprland's one true background input path. |
| Text into a field | AT-SPI `set_text_contents` via `set_value` | Background. The result is verified by reading it back. |

The helper runs on `/usr/bin/python3` because that is the only interpreter
with `gi.repository.Atspi`. It uses the stdlib plus gi, so nothing needs
installing. It is a separate process for Hermes's reason: a hung toolkit
stalls an AT-SPI call, and a helper that times out is killed and restarted
while the aggregator keeps running. The uinput device lives and dies with the
helper, so a killed aggregator cannot leave a button held down.

**Coordinates.** Every coordinate the model sees or sends is in the
screenshot pixels of the capture it came from. `Capture.to_screen` maps a
coordinate back through that capture's origin and scale.
`desktop.coordinate_space: norm1000` switches both directions to a 0–1000 grid
per axis instead, which is how Qwen3-VL-family models ground. Which of the two
is in force is simply the key's default (`pixels`), and the code comment beside
it says so: `eval/desktop_grounding/`, the instrument that would choose it, is
not built (§7), so nothing has measured which space this primary actually
grounds in. Both branches are pinned behaviourally (`tests/test_desktop_module.py`),
which shows the mapping is consistent, not that either space is accurate.

### Accessibility coverage

GTK apps (Remmina, portal dialogs) expose a full tree. **Chromium, Electron
(VS Code) and Firefox/Thunderbird register with AT-SPI only if they start
with accessibility on.** Flipping `org.a11y.Status.IsEnabled` or
`ScreenReaderEnabled` at runtime did not make the running instances register
(measured). A fresh Chromium started with `ACCESSIBILITY_ENABLED=1` did.

For those apps to have element lists, two things are needed:

- Hyprland must export `ACCESSIBILITY_ENABLED=1`. This seat's Hyprland config
  is Lua, so the line is `hl.env("ACCESSIBILITY_ENABLED", "1")` in
  `~/.config/hypr/hyprland.lua`; the `env = ACCESSIBILITY_ENABLED,1` form
  belongs to a `hyprland.conf` and does nothing here. Nothing under
  `~/.config/hypr/` sets it — re-measured 2026-11-24, 0 hits across the five
  `.lua` files there;
- the apps must then be restarted.

Until then those windows are pixel-only. `desktop_capture` says so ("the app
exposes no AT-SPI tree"), and the model acts by coordinate from the image.

## 3. The lease and the tripwire

The seat is shared. `desktop_capture` needs no lease. Every `desktop_act`
action except `wait` needs one.

- `app/desktop_lease.py` keeps `{holder, epoch, expires_at, session_id,
  last_cursor, last_window}`. A grant may be pinned to one session
  (`session_id`); a pinned lease then covers only that session. That pin is
  set in-process only: the route ignores a `session_id` in the body, because
  #4533 found the only writer of one had been an unauthenticated caller naming
  whichever session it liked. A missing
  file, a corrupt file or an expired grant all mean the human holds the
  lease. That is the opposite of Hermes's private-desktop default, and it is
  on purpose.
- The Desktop tab is the only thing that asks for a lease (`POST
  /api/desktop/lease`, 10/30/60 minutes, capped at 240 —
  `desktop_lease.MAX_TTL_MINUTES`), and since #4533 the route enforces where
  that ask may come from: `op: grant` requires the loopback peer, the same test
  `_peer_is_loopback` puts on the frame publish beside it, so lending the
  keyboard and mouse is a decision made at the machine. `ApiPeerGate`'s address
  rule is not that test — it admits every network in `server.trusted_networks`,
  which this box never sets and so defaults to the whole tailnet — and before
  #4533 that was the only thing between a stranger and a four-hour lease, while
  the tripwire below protected only a seat Alan had already lent. `op: revoke`
  deliberately stays open to a trusted peer, so a phone across the house keeps
  the kill switch; the tab on the seat is unaffected, because the Vite dev
  server runs here and its `xfwd` rewrite hands the backend a `127.0.0.1` peer.
  A grant or a revoke toasts through `hyprctl notify`.
- Before each action the tripwire compares the pointer and the focused window
  with where Lloyd left them. A move of more than `tripwire_px` (24), or a focus
  change Lloyd did not make, revokes the lease and the action answers
  `human_has_control`.
- `epoch` is read before an action and again after it. A result produced
  across a takeover is void.
- Nothing Lloyd can call grants a lease. `safety.check_bash_command` refuses:
  - a request to the route (curl, wget, xh, and the `http`/`httpie` aliases);
  - a write to the file (`>`, tee, cp, mv…);
  - a Python call into `desktop_lease.grant`.

  The same matcher refuses a shell read of the frame mirror
  (`/api/desktop/frame`, `/api/desktop/state`) — a retained capture is Alan's
  screen too (#1418). `agent_mcp/main.call_tool` refuses any other
  non-read-only tool whose arguments name one of those routes or the lease
  file (`safety.desktop_refusal`). That covers `http_request` to loopback,
  and `Write`/`Edit`.

## 4. Who may call it

These rules are refused in `agent_mcp/main.call_tool`, the one path every tool
call takes, so it does not matter which hooks a caller installed:

- `desktop_*` is refused for a background session: worker, autonomy, or a
  `task:*` child of one, via `service_control.classify_session` — which
  refuses `BACKGROUND` and `UNKNOWN` alike, so a `task:*` id whose parent
  does not resolve no longer inherits the chat surface (#1961).
- It is also refused for a bench or eval session and for a sessionless call.
  The screen is Alan's private desktop.
- `_tool_sandbox.refusal` refuses `desktop_*`, capture included, for read-only
  sessions. An in-process capture is outside any bwrap.
- `discord_bot.NON_OWNER_DISALLOWED` lists both tools.
- Annotations:
  - `desktop_capture` is `READ_ONLY`;
  - `desktop_act` is `REPEAT_EXPECTED`, because a second identical click is a
    second click and the effect ledger must not replay it;
  - `desktop_` is open-world.

Refusals applied inside the module:

- **Key combos.** Lock, log out, power, the system menu and VT switches are
  blocked. Combos are canonicalised on `+` and `-` with aliases folded, and
  matched as subsets. The table is joined at runtime by every Hyprland bind
  whose description says lock, power, system or log out.
- **Typed text.** Hermes's shell patterns apply to every target. When the
  focused window is a terminal, the text also goes through
  `check_bash_command`, so typing into `foot` is exactly as guarded as Bash.
- **Password fields.** Click, type and `set_value` on role `password text` are
  refused.
- **Denied windows.** Windows on `desktop.deny_windows` can be neither captured
  nor acted on. That list covers password managers, polkit, pinentry and the
  lock screen.
- **Hidden windows.** Typing into a window other than the focused one is
  refused as `input_target_mismatch`. Pixel input into a window on a hidden
  workspace is refused as `not_visible`. `focus_window` is the visible,
  explicit rung.

## 5. Images through the harness

This is what made any of the above visible to a model, and it also fixed
`browser_screenshot`.

- `mcp_pool` used to flatten `ImageContent` to `{"type": "image"}`. It now
  carries images out as `images: [{data, mime_type}]`, and the key is absent
  when there are none.
- The loop persists each image beside the text spills
  (`<sid>.tool-results/<call_id>.img<N>.<ext>`). The event, the history, the
  session row and the SSE frame carry an `ImageRef` (path, sha256, dims,
  scale), never base64.
- The route is chosen per model from config:
  - **native** only when `models.<alias>.supports_vision` is literally `true`.
    Refs ride on `_image_refs` and become `image_url` parts in
    `wire_messages`, at send time only.
  - **aux** when `harness.images.aux_model` names a seeing alias. The image is
    described with Hermes's prompt.
  - **drop** otherwise, with a note to the model.
- A 400 that names image input raises `MultimodalRejectedError`. The loop
  strips every image, retries, and latches image attachment off for the rest of
  the turn: `_tool_history_message` keeps a later capture's element list and the
  path it saved to but attaches no more `_image_refs`, so a second screenshot
  cannot put an image back on the wire and end the turn (#1419). The flip logs
  one line — the advice to set `supports_vision: false` plus the engine's 400
  body, which is the only trace left of a 400 that was never about vision
  (`looks_like_multimodal_rejection` is a substring test). A refusal that
  arrives with the latch already down names an image the strip cannot reach, and
  still ends the turn.
- Budget:
  - At most 20 images or 24 MiB per request. Past either, the oldest 8
    image-bearing messages are evicted to `[screenshot removed to save
    context]`. This is the one rewrite of earlier history, and it happens once
    per crossing.
  - Relief rung 0 keeps the newest 3 images.
  - Microcompaction and truncation drop refs.
  - Each image is estimated at `models.<alias>.image_token_estimate` where the
    slot declares one, and at `harness.images.token_estimate` (1,500) otherwise
    (app/harness/tool_images.py:135). The primary is NemoChonk Nano since the
    2026-12-21 cutover; its estimate is 1,600, measured 2026-12-21 at 1,590
    tokens for a 1456×819 frame and 312 for 640×360 (config.yaml:1135).
- The chat renders refs from `GET /api/sessions/{sid}/tool-results/{name}`.
- Every capture is mirrored to the Desktop tab as well: `_push_frame` POSTs the
  JPEG and up to 300 element names to the desktop state route, and the backend
  holds the latest frame in a process global that the frame route returns to any
  loopback or trusted-network peer. That path checks neither the lease nor the
  session, which makes it a different surface from the tools §4 gates (#1418).
  Its boundary is decided, not missing: the peer address `server.ApiPeerGate`
  rules on (loopback, or `server.trusted_networks`) is the designed access
  boundary — #683 ruled "no per-device token for now" on 2026-09-27, so no
  read path carries a device identity by decision. Retention is bounded:
  `desktop.frame_ttl_seconds` (default 120 s) ages a stale frame out of the
  route and out of `latest_frame_summary`, and only a loopback peer may
  publish (#1418).

## 6. Turning it on

1. `desktop.enabled: true`.
2. The primary actually takes images. Since the 2026-12-21 cutover it is
   NemoChonk Nano, served by `agent-services/bin/start-nemochonk-primary.sh`
   (engine on :8098 behind `nemochonk-compat-proxy.py` on :8096), with
   `models.primary.supports_vision: true` (config.yaml:1134).

   The identity sweep sends a slot whose `supports_vision` is literally `true`
   one small image and reports `image_status` (`ok` / `REFUSED` / `unknown` /
   `unreachable`, `unchecked` for every other slot) on `GET
   /api/models/identity`, logging ERROR on a refusal (app/model_identity.py).
   That is the working image-input guard on the current primary.
   `flash-next-bootfacts.sh` now slices the log per engine boot: on a NemoChonk
   boot (no `A/B config:` marker of its own, no `limit_mm_per_prompt` in its own
   args) it scopes off the Qwen-only image and lm_head asserts and names
   `image_status` as the live guard, instead of borrowing an earlier Qwen boot's
   args; its KV dtype/pool asserts still read only the reported boot's slice
   (#5404). A `MultimodalRejectedError` still strips images, retries,
   and latches tool-image attachment off for the rest of the turn
   (app/harness/loop.py:845-876). When vision is false, captures reach the
   model as the element list only, which already works for GTK apps.
3. Accessibility for Chromium, Electron and Firefox apps: see §2.

## 7. Not built yet

- The bot screen: a private Xvnc desktop with cua-driver adopted as a second
  backend, for unattended work. The pacman prerequisites are installed
  (`Xvnc` and `xfwm4` are on the box as of 2026-10-24), so the remaining gap
  is the implementation itself, not the install.
- Capturing without a toplevel id (every current client has one).
- `eval/desktop_grounding/`, the instrument §2 says decides
  `desktop.coordinate_space` (#1421).
- An agent-cursor overlay on the real seat.

## Review log

- 2026-09-23 — **stale**. Checked every path, key, count and route in the doc
  against the tree at `30e5d989`; the mechanism descriptions (lease fields,
  tripwire, refusal sites, annotations, guards, grim/wtype/uinput paths, image
  budget, eviction and dedup numbers) all hold. Four things had moved: the
  vision cutover landed after this doc was written (`7c7d6d6` at +18 min,
  `b3dc8bf` at +50 min), so §6 described a finished change as pending; the
  image token estimate is a per-model key now (primary 1,300, not a flat
  1,500); §2's accessibility instruction gives `hyprland.conf` syntax on a box
  whose Hyprland config is Lua (and whose compositor env carries no
  `ACCESSIBILITY_ENABLED` — 0 hits over 72 env lines); and
  `eval/desktop_grounding/` does not exist, so §2 was citing an
  authority for `coordinate_space` that nothing built. Also added the capture →
  Desktop-tab frame mirror, which §4's gating claim does not cover. Filed
  #1418 (frame route serves the last capture lease-free), #1419 (rejection
  recovery is one-shot but re-arms), #1420 (nothing probes an engine for image
  input), #1421 (no grounding eval), #1422 (hypr.py docstring names the wrong
  grim path).
- 2026-10-24 — **stale**. Re-checked every path, key, count, route and refusal
  site against the tree at `7b92abf0`; the backend table, tripwire, guards,
  annotations, image budget/eviction/keep numbers and the §6 probe trio all
  hold. The drift is what this doc's own filings shipped since: the frame
  mirror now has a built boundary (§5 — `ApiPeerGate`'s peer address as the
  designed gate per the #683 ruling, `desktop.frame_ttl_seconds` default
  120 s, loopback-only publisher, and `/api/desktop/frame|state` reads added
  to the shell/argument refusals); the dispatch guard is `classify_session`,
  which also refuses an unresolvable `task:*` parent (#1961); the lease
  carries a pinned `session_id`; §7's bot-screen install blocker is
  obsolete — `Xvnc` and `xfwm4` are installed; and
  `tests/test_desktop_frame_mirror.py` joined the code table. Filed nothing:
  every finding was a line of this doc corrected in place, a shipped fix, or
  a ruled decision (#683).
- 2026-11-24 — **current**. Re-checked every path, key, count, route and
  refusal site against the tree at `f65d2310`: 0 commits touch
  `agent_mcp/desktop/`, `app/desktop_lease.py`, `app/routers/desktop.py`,
  `agent-services/bin/lloyd-desktop-helper.py` or `app/harness/tool_images.py`
  in the last 30 days, and the three pinned suites pass together at this head
  (127 passed, 2 skipped). The backend table, the tripwire and epoch rule, the
  `wait`-exempts-the-lease rule, the guard tables (VT switches included),
  `classify_session`, the annotations, the image budget/eviction/rung-0 numbers
  and the §6 probe trio all hold. Re-measured the two dated claims and both are
  still true: no `ACCESSIBILITY_ENABLED` anywhere under `~/.config/hypr/`, and
  `Xvnc`/`xfwm4` are installed. One over-claim corrected in place — §3's "only
  the Desktop tab grants a lease" describes Lloyd's tool refusals, not the
  route: `post_desktop_lease` takes no `Request` and checks no peer or session,
  while `post_desktop_state` beside it demands the loopback peer, so a
  trusted-network peer (the tailnet by default, since `config.yaml` never sets
  `server.trusted_networks`) can grant the lease outright. Filed #4533.
- 2026-11-24 — §3's open grant is closed (#4533). `post_desktop_lease` now takes
  the `Request` and requires `_peer_is_loopback` of an `op: grant` before it
  writes the lease, toasts or publishes, so the seat is lent at the machine and
  a tailnet peer gets 403; `op: revoke` is deliberately left open to a trusted
  peer, which is the kill switch, and a `session_id` in the body no longer pins
  a lease. The two dated anchors this section used to carry are gone rather
  than re-pointed: which two callers `_peer_is_loopback` has is the code's own
  story, and a line number in a doc is the part that rots. `tests/test_desktop_frame_mirror.py`
  gained the grant boundary as its third crossed pair, including the tailnet
  browser's rewritten peer under the real uvicorn producer.
- 2026-12-24 — **stale**. Re-checked the lease, frame mirror, capture, routing,
  retention and refusal claims against the tree at `2503005a3`; they still
  hold. Corrected §5/§6 for the 2026-12-21 NemoChonk primary cutover and filed
  #5404: `flash-next-bootfacts.sh` cannot parse the current primary's boot log.
