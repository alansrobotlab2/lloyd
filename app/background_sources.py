"""Declared names for the background sources that mint their own session.

The worker fleet's sources are `workers/sources/*.py` modules, each declaring
`NAME` at module scope, and three guards read that roster: the Inner Voice sweep
in `tests/test_background_inner_voice.py` (which discovers sources by AST-globbing
that one directory), the roster tests in `tests/test_workers_doc_claims.py`
(which hold `architecture/workers.md` and `workers-jobs.md` to it), and
`config.yaml`'s `workers.sources` keys, which must be a subset of it.

The two producers here are not pool sources. Nobody enqueues a job with their
source, so the pool never claims them and they belong in no roster table. But
each one mints a session record and then drives a real agent turn through
`POST /api/message/stream` — the route that reads a session's Inner Voice
opt-in in `app/routers/_messages_inner_voice.py` — so they are sources with an
observability state, and until #5162 no declared name and no sweep could see
either of them: a new platform word, a renamed session-id shape, or an attempt
to opt one of them into observation reddened nothing, which is the gap class
#1064 closed for the platform checks in `scripts/`.

This module imports nothing but the standard library, for the same reason
`app/session_shape.py` does: `scripts/automod/review.py` mints from inside the
gate and must be able to name itself, and read its own shipped observability, on
a path that cannot import the app package.

ONE spelling of the review source. `AUTOMOD_REVIEW` here is the literal; the
`REVIEW_SESSION_SOURCE` named in `app/routers/automod.py` (the constant the
backend reports on `/api/workers/health`) is this name imported, and
`scripts/automod/review.py` imports it for the record it stamps and the grant
scope it POSTs. The literal is here because this module has to load inside the
gate, where the router's import chain (`app.routers.automod` pulls FastAPI,
`app.config`, the KG) cannot run; the constant the backend reports on is then
that same object under the router's own name, so `REVIEW_SESSION_SOURCE` is never
a second spelling of it. The sweep reads the name through the router's constant —
`tests/test_background_inner_voice.py` keys its swept lookup on it — which is what
"comes from `REVIEW_SESSION_SOURCE` rather than restated" means once one literal is
shared: an alias is the same string object, not a copy to drift.

`observed` is the shipped state, and the mint writes exactly it through
`shipped_inner_voice` below. It is NOT resolved from `config.yaml` at mint time:
`workers/sources/_common.py` imports `app.paths`, so the resolver is not
gate-importable, and wiring the mint to it would re-break the isolation the
hand-mint exists to preserve. Declared state and shipped state are therefore kept
in step by a test that reads both — `tests/test_background_inner_voice.py::
test_the_declared_config_value_is_the_value_the_grader_mints`.
"""

from __future__ import annotations

from dataclasses import dataclass

#: The grader's source. `app/routers/automod.py` imports this name.
AUTOMOD_REVIEW = "automod-review"

#: The gate's canary rung's source.
CANARY = "canary"


@dataclass(frozen=True)
class OutOfTreeSource:
    """One background source that mints its own session, and how it ships.

    `mint` is `repo/relative/path.py::function` — the path form, not the dotted
    module, because the check that consumes it answers "is this file here, and
    does it still define this function", and an import lookup answers that
    question only after it has succeeded at four others. Re-find a mint with
    `git grep -n "def write_session" -- scripts/`, because line numbers move and
    this string does not.

    `observed` is the observability the shipped mint writes into the record, not
    an aspiration: the mint reads it back out of this table through
    `shipped_inner_voice`, and a test compares the record the mint really wrote
    against the `workers.sources` block in `config.yaml`. `keyed` says whether
    the source carries such a block, which is the difference between a setting
    and a decision.
    """

    name: str
    platform: str
    mint: str
    observed: bool
    keyed: bool
    why: str


OUT_OF_TREE_SOURCES: dict[str, OutOfTreeSource] = {
    AUTOMOD_REVIEW: OutOfTreeSource(
        name=AUTOMOD_REVIEW,
        platform="worker",
        mint="scripts/automod/review.py::write_session",
        observed=False,
        keyed=True,
        why="the grader drives a full agent turn with tools on the chat "
            "endpoint, so its observability is a setting and gets a "
            "`workers.sources` block; the block says off, which is what every "
            "session-backed source except autocode, autotriage, errand and "
            "watch ships, and a test pins that block to the value this mint "
            "writes. The grader's grade must not depend on a summariser's "
            "mood, so off is the answer — but now it is the answer the config "
            "gives, not one baked two files away.",
    ),
    CANARY: OutOfTreeSource(
        name=CANARY,
        platform="canary",
        mint="scripts/automod/canary_smoke.py::mint_canary_session",
        observed=False,
        keyed=False,
        why="a gate rung, not a job: one synthetic turn that has to fail if "
            "and only if the build under test is broken, so the mint ships "
            "off and stays off by decision, not by an unkeyed default. A "
            "`workers.sources.canary` block would render it in Mission "
            "Control as an adjustable switch on a probe (#1464).",
    ),
}


def shipped_inner_voice(name: str) -> bool:
    """The observability the mint for `name` writes into its session record.

    Stdlib-only and side-effect-free, which is what lets
    `scripts/automod/review.py` ask this question from inside the gate instead of
    typing an answer that no reader compares to anything. Callers must NOT route
    it through config: see the module docstring for why the resolver is not
    reachable from there, and the test named there for what keeps the two
    together instead.
    """
    return OUT_OF_TREE_SOURCES[name].observed
