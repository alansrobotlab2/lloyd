"""The one shape a new session record has, and the one clock that stamps it.

Two background producers mint their session file OUTSIDE `app/sessions_io.py`
because they run inside the self-modification gate:
`scripts/automod/review.py::write_session` (the grader's session) and
`scripts/automod/canary_smoke.py::mint_canary_session` (the canary rung's probe
session). Until #5162 each hand-typed its own dict literal, so the key set
`create_session` owns and theirs could only drift apart — and it had: neither
minted record carried `experiment_id` or `inner_voice_evaluate_user_turns`, and
the canary's `created_at` was `time.strftime("%Y-%m-%dT%H:%M:%SZ")`, a local
wall clock wearing a `Z` it did not earn: a naive stamp in a machine-facing
payload is read as UTC by whoever parses it, so on a box set to UTC-8 every
canary session was filed eight hours in its own past, and retention or age maths
that reads `created_at` believed it.

This module is the builder those two mints go through. `create_session` does NOT
import it, and that is the settled shape, not an oversight: `app/sessions_io.py`
is cited by line number twelve times across `architecture/`, and an import at its
head moves every one of those anchors — the previous attempt at this item died at
the gate's `tests` rung on exactly that. What stops the two shapes drifting is
therefore an execution pin rather than a shared symbol:
`tests/test_session_platform_checks.py::test_the_three_session_writers_agree_on_the_key_set`
runs `create_session` and both mints into one temp dir and compares the records
they actually put on disk, taking the expected key set from `create_session`'s own
written file. Add a key there without adding it here and that node reddens, so the
drift is caught where it is measured — on disk — instead of only being impossible
in one direction.

It imports nothing outside the standard library on purpose: both mints run inside
the gate process, which must be able to mint a session without importing the app
package. `tests/test_session_platform_checks.py::
test_the_shared_session_builder_is_importable_without_the_app_package` proves that
property by loading this file by path in a process that cannot import `app`.

What stays in each caller, deliberately:

* `create_session` keeps its own dict literal, plus `note_run_session` (the run
  attribution — a gate run has no autonomy run to attribute to) and
  `atomic_write_text`.
* The out-of-tree mints keep their own `write_text` call. `app/atomic_io` pulls
  `app.paths` in with it, which is the import the gate is avoiding; a grader
  session is written once, before its own turn starts, and read only after.
"""

from __future__ import annotations

from datetime import datetime


def session_now_iso() -> str:
    """Local wall clock with its UTC offset — the stamp every session record gets.

    `datetime.now().astimezone()`, not `datetime.now()` and not `utcnow()`:
    #1154 is the item that made session stamps offset-bearing, and
    `tests/test_session_platform_checks.py` refuses a session body writer that
    stamps a naive time. This is a deliberate second copy of
    `app/sessions_io.session_now_iso` — identical body — because sharing the one
    function means editing that module's import block, which is exactly what the
    line-citation constraint above forbids. Two copies of a one-line clock are a
    cheap split; twelve rotted anchors are not.
    """
    # Microsecond precision, byte-for-byte what `app.sessions_io.session_now_iso`
    # emits: `tests/test_dashboard_sections.py` documents the on-disk shape as
    # `2026-09-24T09:15:02.123456-07:00`. The review mint used to stamp at
    # `timespec="seconds"`; matching the builder is the point of this module, so
    # it gets the same string now.
    return datetime.now().astimezone().isoformat()


def session_record(
    *,
    session_id: str,
    platform: str,
    model: str = "",
    title: str = "",
    source: str = "",
    preview: str = "",
    inner_voice: bool = False,
    inner_voice_evaluate_user_turns: bool | None = None,
    experiment_id: str = "",
    created_at: str | None = None,
) -> dict:
    """Build the record for one brand-new session. Writes nothing.

    The key set is `create_session`'s, in its order, and callers that used to
    write a shorter record now get these keys too: `experiment_id` and
    `inner_voice_evaluate_user_turns` are read by every consumer that looks
    (`app/sessions_io._session_fields_of`, `app/routers/_messages_inner_voice.
    _session_iv_flags`) but a mint that omits them leaves the pairing on the
    master flag unrepresentable — which is why a `workers.sources` switch for
    `automod-review` could not have worked before this builder existed, however
    it was set: `_iv_should_fire_on_turn` needs
    `inner_voice_evaluate_user_turns` (or an ambient turn) to observe a turn
    that a human did not type.

    `inner_voice_evaluate_user_turns=None` means "pair it with the master flag",
    which is what a mint that asks for observation once means; a caller that
    collected the two flags separately passes both. `title` is clipped to 80 and
    `preview` to 60 because the session listing renders both.
    """
    now = created_at or session_now_iso()
    evaluate_user_turns = (bool(inner_voice) if inner_voice_evaluate_user_turns is None
                           else bool(inner_voice_evaluate_user_turns))
    return {
        "session_id": session_id,
        "id": session_id,
        "title": (title or "").strip()[:80],
        "model": model,
        "platform": platform,
        "source": source,
        "created_at": now,
        "last_active": now,
        "preview": preview[:60],
        "message_count": 0,
        "messages": [],
        "experiment_id": experiment_id,
        "inner_voice": bool(inner_voice),
        "inner_voice_evaluate_user_turns": evaluate_user_turns,
    }
