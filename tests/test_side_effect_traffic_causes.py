"""#5220: the effect-ledger carve-out must not move the badge a client reads.

`agent_mcp/annotations.py` is one table with several readers, and #5220 changed what
one of its answers means: `side_effecting` now consults the tool arguments, so
`vault_write` with `mode: "append"` is booked in the effect ledger while the name on its
own keeps answering "idempotent". Two consumers read the NAME and must see no change:

  * the MCP tool annotation (`idempotentHint`) served to every client, which is what
    `MCPPool._retry_safe` uses to decide that re-sending a dropped call is safe — an
    append's retry is still answered by `_APPENDS_BY_CALL` in `agent_mcp/vault.py`, so
    the served badge has to stay put for the retry to exist; and
  * `scripts/side_effect_traffic_census.py`, whose whole point (#1056) is that a zero in
    its ledger column is labelled with the table that structurally excludes the tool
    rather than reported as traffic measured at zero. If the census's provenance for the
    overwrite moved, every number already quoted from a census run would need
    re-deriving.

Both are pinned here rather than left to the two files that predate the change, because
the failure this guards is a *second* change quietly dropping `vault_write` from
`IDEMPOTENT` wholesale — which the item rejects: that replays an overwrite, the
documented #544 failure.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "side_effect_traffic_census.py"

from agent_mcp import annotations as A  # noqa: E402


def _load_census():
    spec = importlib.util.spec_from_file_location("side_effect_traffic_census", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_append_carve_out_leaves_the_served_idempotent_badge_put():
    """Clause 4, first half: what a client is told about `vault_write`."""
    assert "vault_write" in A.IDEMPOTENT
    assert A.annotations_for("vault_write").idempotent_hint is True, (
        "the served idempotentHint moved, so `MCPPool._retry_safe` no longer re-sends "
        "a dropped append and `_APPENDS_BY_CALL` never gets to answer it")
    # The name alone still answers "no second effect" — the argument is what changes it.
    assert A.side_effecting("vault_write") is False


def test_the_census_still_produces_the_overwrite_from_the_idempotent_table():
    """Clause 4, second half: the census reads the name and keeps its provenance.

    `build_census` calls `side_effecting(name)` with no arguments
    (`scripts/side_effect_traffic_census.py:466`), so the row it prints for
    `vault_write` is the overwrite's row — the one already cited in items and in
    `architecture/editing-safeguards.md`.
    """
    census = _load_census()
    assert census.classification_source("vault_write") == "annotations.IDEMPOTENT"
    assert bool(A.side_effecting("vault_write")) is False
    assert census.ledger_exclusion("vault_write"), (
        "the census lost the label that makes this cell an absence and not a zero")
