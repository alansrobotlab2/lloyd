"""All guardian tunables, in one pure-data module.

This file is read from the **pinned snapshot** at
``~/.local/state/lloyd-guardian/bin/policy.py``, never from the live repo.
That is deliberate and it is what makes "Lloyd may edit the guardian" safe:
editing the thresholds or the protected-path list in the working tree has no
effect until a staged copy has compiled and passed `selftest.py`. A bound on
how the parachute changes, not a ban on changing it.

Stdlib only. Nothing here may import from `app/`, `agent_mcp/` or `scripts/`.
"""

# ── Polling ────────────────────────────────────────────────────────────────
TICK_SECONDS = 5.0

# Grace after a (re)start during which a process cannot be judged down. The
# backend's own startsecs is 25s; this is the probe-side equivalent.
BOOT_GRACE = {
    "lloyd-mc:lloyd-backend": 45.0,
    "lloyd-mc:lloyd-mcp": 30.0,
    # The synthesiser answers /health only once its engines are up: ~2.5 min for
    # agent-tts-omni (`agent-tts-omni.conf`'s own comment), and up to ~4.6 min for
    # the vendored agent-tts this grace was sized for (retired 2026-11-10, kept at
    # `supervisor/retired/`). Without a grace of its own it would fall to
    # DEFAULT_BOOT_GRACE (30s) and be judged down, and restarted, every cold boot
    # long before it can serve. Kept at 360s so a revert to the vendored server
    # needs only TTS_PROGRAM and TTS_HEALTH_URL changed.
    "agent-tts-omni": 360.0,
}
DEFAULT_BOOT_GRACE = 30.0

# Consecutive failed HTTP probes before a RUNNING process is called down.
#
# Split by cause, because they mean different things. A REFUSED connection
# means nothing is listening — the process is gone, and 3 x 5s = 15s is
# plenty. A TIMEOUT means the socket accepted but the app did not answer in
# time, which for this backend is routine: /health is served by the same
# asyncio loop as the agent's own work, and an hourly autoresearch round fans
# 77 bench trials through it.
#
# This is not hypothetical. On 2026-09-06 an autoresearch round starting at
# 11:29:18 made /health miss three consecutive 2s probes, and the guardian
# reverted a perfectly good promotion at 11:30:39. A watchdog that reverts
# good code every time the machine gets busy is worse than no watchdog.
# Three causes, three budgets. Collapsing them is how a busy box gets its
# code reverted (see the 2026-09-06 incident) and how a merely *degraded*
# aggregator gets read as a dead one.
PROBE_FAIL_STREAK = 3            # REFUSED: nothing is listening. 3 x 5s = 15s.
# TIMEOUT: accepted but busy. A budget in SECONDS from the streak's first
# timeout (time.monotonic), not ticks: a timed-out tick costs the 10s probe plus
# the 5s sleep, so "24 ticks" was really >= 360s. It may outlast the 300s
# observation window: `maybe_settle` defers while any probe streak is open, so
# a hung promotion is still under observation when this budget trips.
PROBE_TIMEOUT_BUDGET_SECONDS = 300.0
PROBE_TIMEOUT_MIN_TICKS = 4     # and at least this many timed-out probes
# Settle defers while any probe streak is open. Kinds reset each other, so a
# box flapping between timeout and 503 defers forever: warn once past this.
SETTLE_DEFER_ALERT_SECONDS = 900.0
# HTTP_ERROR: the socket answered with a non-200. The process is demonstrably
# alive and serving, so this is never death — but a backend parked in
# `degraded` (a router that failed to mount, startup that never completed) is
# a real failure a promotion can cause, so it gets its own, wider budget.
# For the AGGREGATOR this counter is not consulted at all: a 503 there means
# "some module is degraded", which `mcp_degraded_is_fatal` judges properly
# against the last-known-good baseline. Counting it here instead reverted on
# any three consecutive ticks of a Thunderbird bridge being closed.
PROBE_HTTP_ERROR_STREAK = 36     # 36 x 5s = 3 minutes of answering, badly

# supervisord itself unreachable for this many consecutive ticks before we
# try to restart the unit. Never a code-rollback trigger.
SUPERVISORD_DOWN_STREAK = 3

# Consecutive ticks that raised before one alert says so. The heartbeat's
# `error` state is read by nothing and WATCHDOG=1 is still sent.
TICK_ERROR_ALERT_AFTER = 5

# Consecutive ticks `/api/workers/status` must report no running pool, with
# `/health` answering ok throughout, before the silence becomes an alert. Two
# intervals of grace — the same budget `SUPERVISORD_DOWN_STREAK` gets, for the
# same reason: `POST /api/workers/enable` stops the old pool and starts the new
# one inside one request, and a restart is the pool working, not an alarm being
# switched off. At 1 this fires on the tick a backend takes to boot its workers;
# at 6 a real silence is three minutes of nothing noticing. #1747.
POOL_SILENT_STREAK = 3

# Consecutive ticks an aggregator verdict must hold before it reverts code.
# `mcp_degraded_is_fatal` fires on a body reporting zero tools, and an
# aggregator answering mid-restart parses to exactly that — so without a
# streak a single bad response reverts a promotion on its own. Every other
# detector here confirms across ticks; this one reached that verdict only
# via a 503, which hid how sharp it was.
MCP_FATAL_STREAK = 3

# A crash loop that never reaches FATAL: the spawn timestamp advancing N times
# inside a window means the process is cycling even if every individual sample
# says RUNNING. This is the predicate that catches what `autorestart=true`
# plus a too-small `startsecs` produces.
CRASH_LOOP_STARTS = 3
CRASH_LOOP_WINDOW_SECONDS = 180.0

# ── Watched processes ──────────────────────────────────────────────────────
# Group-qualified, because supervisord's XML-RPC rejects bare names for
# grouped programs (Fault 10 BAD_NAME).
# `lloyd-frontend` is deliberately absent and stays absent: a dead Vite dev
# server does not justify rewriting history, and there was an `ADVISORY` tuple
# here that named it and that nothing ever read — a knob an operator would
# reasonably think was doing something.
#: The synthesiser every spoken alert goes through. `agent-tts-omni` (:8093) since
#: 2026-11-10; until then this watch pointed at the vendored `agent-tts` (:8090),
#: which had stopped speaking anything on 2026-10-09, so the engine that did speak was
#: watched by nobody but supervisord's autorestart.
TTS_PROGRAM = "agent-tts-omni"
WATCHED = ("lloyd-mc:lloyd-backend", "lloyd-mc:lloyd-mcp", TTS_PROGRAM)

# The synthesiser (`TTS_PROGRAM`) is watched but is NOT in `RESTART_ORDER`, and that asymmetry is the
# whole point of listing it here rather than appending it to the tuple below.
#
# Until #2256 the synthesiser was in neither tuple, so nothing read its supervisord
# state on any tick: a `stopProcess` on 2026-10-05 15:08:12 left it STOPPED with no
# following `spawned:` in `supervisord.log`, and `heartbeat.json` still read
# `"last_alert": ""` 45 minutes later while three guardian alerts went unspoken.
# supervisord's own `autorestart=true` covers a process that DIES; a stop is not a
# death, and after a stop nothing on the box was responsible for it.
#
# It stays out of `RESTART_ORDER` because that tuple is what a rollback stops and
# starts, and `guardian.tick` treats a liveness failure as evidence about the
# PROMOTED CODE. The synthesiser's engine is not in git (vLLM-Omni in its own venv;
# before it, the vendored `agent-services/services/tts/qwen3-tts/`), so a land cannot
# break it — and a dead voice channel must never become a reason to revert a
# landing. `RECOVERABLE_INFRA` below is what keeps those two facts in one place.
RESTART_ORDER = ("lloyd-mc:lloyd-mcp", "lloyd-mc:lloyd-backend")

#: Watched programs whose down-ness is not evidence about the promoted tree: the tick
#: restarts them through `_recover_service` and alerts when that fails, and the rollback
#: route is never offered one. Add a program here only when a landing cannot plausibly
#: have caused the outage.
#:
#: For the synthesiser the premise is that the code it SERVES is not in git: vLLM-Omni
#: runs from its own venv, untracked, as the vendored server it replaced did
#: (`git ls-files agent-services/services/tts/qwen3-tts | wc -l` answers 0), while the
#: same command on `app` answers over a hundred for the backend. What IS tracked is its
#: launcher, `agent-services/bin/start-qwen3-tts-omni.sh`; a landing that wrecked that
#: would leave it in BACKOFF/FATAL, and the recovery path's failed-restart alert names the
#: supervisor state for a human to judge, rather than the guardian silently reverting an
#: unrelated landing because the room went quiet.
RECOVERABLE_INFRA = (TTS_PROGRAM,)

# ── Endpoints ──────────────────────────────────────────────────────────────
#: The name a caller overrides the backend's address with. It joins
#: `LLOYD_VAULT_ROOT` and `LLOYD_GUARDIAN_STATE` rather than inventing a third style:
#: everything else a guardian measurement is built from already moves with the
#: environment, and the two sinks that did not (#3149's daily note, this one's pause
#: POST) are the two that wrote into, or halted, the live system from a copy.
#:
#: No unit sets it, so the deployed watchdog keeps the loopback literal byte for byte;
#: the value exists for the process that is NOT the watchdog. Verify:
#: `git grep -n LLOYD_BACKEND_URL -- agent-services/systemd/ agent-services/bin/`.
BACKEND_URL_ENV = "LLOYD_BACKEND_URL"
BACKEND_HEALTH_URL_FALLBACK = "http://127.0.0.1:8080/health"


def backend_health_url() -> str:
    """The backend's health URL: `$LLOYD_BACKEND_URL` when set, else loopback :8080.

    The override is accepted either whole (`http://host:port/health`) or as a bare base
    (`http://host:port`), because the two other ways this tree names a backend —
    `--backend-url`, which is a health URL, and the `base_url` `guardian.py:404` derives
    from it by `rsplit("/health", 1)` — are those two shapes respectively. A caller
    should not have to know which of the two a constant wants.
    """
    import os

    over = (os.environ.get(BACKEND_URL_ENV) or "").strip().rstrip("/")
    if not over:
        return BACKEND_HEALTH_URL_FALLBACK
    return over if over.endswith("/health") else over + "/health"


BACKEND_HEALTH_URL = backend_health_url()
MCP_HEALTH_URL = "http://127.0.0.1:8500/health"
# The synthesiser (`TTS_PROGRAM`). Not a /health of the same shape: it answers
# `{"status": "healthy"}` where backend and aggregator answer `"ok"` — vLLM-Omni on
# :8093 the same as the vendored server on :8090 did — see `probes.ok_statuses_for`.
TTS_HEALTH_URL = "http://127.0.0.1:8093/health"
# Generous: this is how long a BUSY event loop may take to answer, not how
# long a healthy one does (measured at 0.37ms).
PROBE_TIMEOUT_SECONDS = 10.0
HEALTH_WAIT_MCP = 60.0
HEALTH_WAIT_BACKEND = 90.0
# How long a recovered synthesiser gets to answer `TTS_HEALTH_URL` before the
# recovery is called failed: the slowest cold boot plus slack, for the same reason
# as `BOOT_GRACE[TTS_PROGRAM]`. The tick is blocked while this waits, which is what
# `on_tick=self._beat` is for — the unit's `WatchdogSec` is 90s.
HEALTH_WAIT_TTS = 420.0

# ── Maintenance lease ──────────────────────────────────────────────────────
# The promoter takes a short lease around its own restart. Capped here, in the
# snapshot, so a forgotten or malicious lease cannot disable the watchdog.
PAUSE_MAX_SECONDS = 1800.0
# How long past a promotion's observation window end a held pause lease may
# defer its settle. Past this, tick() settles anyway with a
# `settled_during_pause: true` marker on the settle record (#5421). A lease
# held longer than the window itself freezes `current.json` at `observing`,
# which `flush_due` and every landing wait behind — the lease is a maintenance
# tool, not a way to park a promotion forever.
SETTLE_DEFER_MAX_S = 1800.0

# ── Rollback ───────────────────────────────────────────────────────────────
REPO = "/home/alansrobotlab/lloyd"
# Paths cleaned after a reset. PATH-SCOPED, never the repo root: the root
# holds .env and .venvs/, gitignored and not replaceable. A bare
# `git clean -fdx` here is a data-loss event. (The runtime data — sessions,
# the databases, logs — moved out to DATA_ROOT after 2026-09-22.)
CLEAN_PATHS = ("app", "agent_mcp", "workers", "scripts", "eval", "tests")
PYCACHE_PATHS = ("app", "agent_mcp", "workers", "scripts")
ROLLBACK_MAX_ATTEMPTS = 2
ROLLBACK_RETRY_SECONDS = 60.0
INDEX_LOCK_STALE_SECONDS = 60.0
WRITER_DRAIN_SECONDS = 20.0
# Quiet period after a rollback in which only liveness may fire — an
# error-rate or eval trigger immediately post-rollback is almost certainly
# measuring the rollback itself.
POST_ROLLBACK_QUIET_SECONDS = 600.0

# ── Flap protection ────────────────────────────────────────────────────────
FLAP_WINDOW_SECONDS = 6 * 3600.0
FLAP_HALT_AFTER = 2      # halt promotions
FLAP_STOP_AFTER = 3      # also stop the backend

# ── Runtime data root ──────────────────────────────────────────────────────
# Sessions, databases and logs, outside the code tree since 2026-09-22
# (`app/paths.py` resolves the same place; `datawatch.py` guards it).
#
# Until #3208 this line read the environment variable straight, over an account-named
# absolute default — the resolver's rule 2 with neither the `.lloyd-data-root` marker check
# nor rule 3. It looked harmless while every consumer was a
# reader, but `datawatch.quarantine_inert` (`5b8d3e8d`, 2026-10-02) CREATES a stamped copy
# and a `log.jsonl` row under `QUARANTINE_DIR_RELATIVE` beneath that root and UNLINKS the
# code-tree copy, and `guardian.py` called it with this constant. So a gate's
# prefetch checkout, a sandbox clone or a round's worktree that imported the guardian was
# writing into, and deleting from, a root that belongs to a different checkout — the same
# asymmetry #2110 fixed for the *name inside* the root while the root itself stayed a
# literal. Resolution now goes through `app/data_root.py` loaded by path, for the tree that
# identifies the process, and the write route refuses when it cannot resolve.
_Os = __import__("os")
_Path = __import__("pathlib").Path

#: Which branch of `data_root_for_tree` / `data_root_or_fallback` answered. Same reason as
#: the `KG_SOURCE_*` pair below: on this box the resolver and the fallback name ONE
#: directory, so no printed path can tell the two branches apart (#1525's lesson).
DATA_SOURCE_RESOLVER = "resolver"
DATA_SOURCE_FALLBACK = "fallback-literal"
DATA_SOURCE_UNRESOLVED = "unresolved"
#: Rule 1 answered with no resolver to ask it. Separate from `DATA_SOURCE_FALLBACK`
#: because they are different kinds of answer: one is the operator's own instruction, the
#: other is this file naming a directory because it has nothing better. Collapsing them
#: would make a watchdog whose root was handed to it read like one that guessed.
DATA_SOURCE_ENV = "env-var"


def _env_data_root() -> "str | None":
    """Rule 1 read straight, and with NO default (#3208).

    The only line in this package that still looks at `LLOYD_DATA`, and the only reading
    of it that cannot be a guess: whoever sets the variable named a root, so honouring it
    is obeying an instruction, whereas the account-named ABSOLUTE DEFAULT this file used
    to hang off the same lookup is the thing #3208 deleted. `app.data_root` applies this
    rule itself, so nothing here reaches it while a resolver can be loaded — it answers
    only where there is no resolver to load (the shape `tests/test_guardian_selftest.py`
    case 4 builds: a tree with `app/data_root.py` deleted) AND the operator exported a
    root, which is exactly the relocation route rule 1 documents. Dropping it would make
    `LOG_FILES` and `KG_DB` stop following a root they follow today, which is clause 5's
    complaint.
    """
    return _Os.environ.get("LLOYD_DATA") or None


def _account_data_root() -> "str | None":
    """`<account home>/lloyd-data`, the home read off passwd and never off `$HOME`.

    What the deleted literal named, reconstructed instead of restated — the point of
    #3208 was that no file here may spell this directory, not that the watchdog may never
    name one. The home comes from passwd for the reason `app/data_root.py` gives for the
    same choice: "read off passwd and never off `Path.home()`: under a gate's `HOME` that
    name belongs to the round". A fallback computed from `$HOME` therefore points a
    gate's, a round's or a test's guardian at a temporary directory that holds no logs at
    all, and the error-rate check greps nothing while reporting a clean answer — the
    moved-root non-answer #1525 is about, arriving by a new route. Only when there is no
    passwd entry at all does it fall to `Path.home()`, which is exactly what
    `app/data_root.py`'s own `ACCOUNT_HOME` does on that same failure — one rule, not a
    second opinion.
    """
    try:
        import pwd

        home = _Path(pwd.getpwuid(_Os.getuid()).pw_dir)
    except Exception:      # noqa: BLE001 - no pwd module, or no entry for this uid
        home = _Path.home()
    return str(home / "lloyd-data")

#: The tree a caller wants THIS process to treat as its own. Nothing in production sets
#: it; a gate, a round or a test child names its checkout with it. `process_data_tree`
#: falls back to where the module was loaded from.
GUARDIAN_TREE = _Os.environ.get("LLOYD_TREE")


def _data_root_module(repo: str):
    """The stdlib-only data-root resolver, imported by file path, or None.

    By path and not by name for the reason `speak.py::_load_shaping_module`
    spells out: this file runs from the pinned snapshot under
    `~/.local/state/lloyd-guardian/bin` on `/usr/bin/python3`, where the repo is
    not on `sys.path`. The module's own header says nothing here may import from
    `app/`, and this is not an exception to that rule so much as the case the rule
    is written around: `app/data_root.py` is the stdlib-only half (#1415) with no
    import of its own and no venv behind it — `app.paths`, which does need one,
    stays out. Every failure shape (no repo, no module, a loader that refuses, a
    module that raises while executing) returns None rather than propagating,
    because an exception here is a watchdog that never starts.

    Moved above `DATA_ROOT` by #3208: the data root is now resolved through this
    loader, so it has to exist before the constant is computed.
    """
    path = _Path(repo) / "app" / "data_root.py"
    if not path.is_file():
        return None
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("lloyd_data_root", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:      # noqa: BLE001 - see the docstring: never propagate
        return None


def _module_tree() -> "str | None":
    """The checkout this module was loaded from, or None when it was loaded from none.

    `<tree>/agent-services/guardian/policy.py` → `<tree>`, decided structurally: the
    candidate counts as a tree only when the sibling module really sits where a checkout
    keeps it. A promoted snapshot at `~/.local/state/lloyd-guardian/bin/policy.py` fails
    that, which is the point — it is not a checkout, and the checkout it watches is `REPO`.
    """
    here = _Path(__file__).resolve()
    if len(here.parts) < 4:
        return None
    candidate = here.parents[2]
    if (candidate / "agent-services" / "guardian" / "policy.py").is_file():
        return str(candidate)
    return None


def process_data_tree() -> str:
    """Which checkout's data root is THIS process's, for the rules in `app/data_root.py`.

    In order: `LLOYD_TREE` when a caller named one; the checkout this module was loaded
    from; `REPO` — which is the promoted snapshot's case, since `guardian-stage.sh`
    installs this file outside any checkout and the watchdog that runs it exists to guard
    the production one.

    Deliberately not `REPO` in general. `REPO` is the rollback repo and is the same
    account-named literal whichever tree imported it, so keying the data root on it would
    answer the live root from everywhere and turn this fix cosmetic — which is what #3208's
    triage named. Whether `REPO` and `datawatch.TREE` should themselves be resolved is a
    scope ruling the item declined, and is not taken here.
    """
    return GUARDIAN_TREE or _module_tree() or REPO


def data_root_for_tree(tree: "str | None" = None, repo: "str | None" = None):
    """`(root, source, why)` for one tree, by the same three rules `app.paths` uses.

    `app/data_root.py` is loaded by path through `_data_root_module`, the route
    `kg_db_path`, `vault_root` and `quarantine_dir` already use, and the answer comes from
    its `resolve_data_root_for_tree` — all three rules, marker check and rule 3 included,
    with `LLOYD_DATA` winning as it does for `app.paths`. `repo` says only where that
    stdlib-only file is READ FROM and defaults to the process's own tree; `tree` is what
    the answer is ABOUT and defaults to `process_data_tree()`. Both are explicit
    parameters, which is what lets a test put a resolver anywhere and ask about any tree.

    Never raises. `root` is None when there is no answer at all — no resolver file, a
    resolver that raised, or `DataRootMissing` on an unmarked production root — and `why`
    carries the reason. Readers take `data_root_or_fallback`; the one route that creates
    and deletes takes this one and refuses on None.
    """
    resolver = _data_root_module(repo or process_data_tree() or REPO)
    if resolver is None:
        return (None, DATA_SOURCE_UNRESOLVED,
                f"no data-root resolver at "
                f"{_Path(repo or process_data_tree() or REPO) / 'app' / 'data_root.py'}")
    try:
        return (str(resolver.resolve_data_root_for_tree(
            _Path(tree or process_data_tree()))), DATA_SOURCE_RESOLVER, None)
    except Exception as exc:  # noqa: BLE001 - DataRootMissing and anything like it
        return (None, DATA_SOURCE_UNRESOLVED, f"{type(exc).__name__}: {exc}")


def data_root_or_fallback(tree: "str | None" = None, repo: "str | None" = None,
                          fallback_root: "str | None" = None):
    """`(root, source, why)` for a READ-ONLY consumer: always answers, and says how.

    Three answers in order, and `DATA_ROOT_SOURCE` is which one ran. The resolver's, if a
    resolver can be loaded and does not refuse. Then rule 1 read straight
    (`_env_data_root`), because a root somebody named is not a guess and the watchdog has
    to keep following the root it is given even with no `app/data_root.py` to ask. Then
    the account's `lloyd-data` off passwd (`_account_data_root`) — what the deleted
    literal named, reconstructed rather than restated.

    The file's own precedent for degrading instead of raising is explicit for readers: "a
    watchdog that dies because its resolver is missing or refuses is worse than one
    counting against a path it can name" (`kg_db_path`'s docstring, #1525), and the exact
    state the resolver refuses in — a production root that lost its `.lloyd-data-root`
    marker — is the state `datawatch.judge` exists to alert on. A watchdog that raised at
    import could not file that alert, which is why the raise belongs on the move route
    only (`datawatch.quarantine_inert`).
    """
    root, source, why = data_root_for_tree(tree, repo=repo)
    if root is not None:
        return (root, source, why)
    if fallback_root is not None:
        return (str(_Path(fallback_root)), DATA_SOURCE_FALLBACK, why)
    env = _env_data_root()
    if env is not None:
        return (env, DATA_SOURCE_ENV, why)
    return (_account_data_root(), DATA_SOURCE_FALLBACK, why)


#: The root this process's READ-ONLY consumers use: `LOG_FILES`, the KG store,
#: `datawatch.DataWatch`'s tripwire root, and the alerts that name either. It always
#: answers, because every one of them is a reader; `DATA_ROOT_SOURCE` says which rule
#: answered and `DATA_ROOT_SOURCE_WHY` why the resolver did not. The stray MOVE does not
#: use it — see `datawatch.quarantine_inert`.
DATA_ROOT, DATA_ROOT_SOURCE, DATA_ROOT_SOURCE_WHY = data_root_or_fallback()
# How often the tree is checked for a runtime name that came back into it.
STRAY_CHECK_SECONDS = 3600.0
# How often the snapshot directory is asked how old its newest snapshot is. The
# snapshots arrive hourly, so asking faster than a quarter of that buys nothing.
SNAPSHOT_CHECK_SECONDS = 900.0
# A snapshot older than this means the hourly timer has stopped delivering:
# three periods, so one skipped hour — a refusal while the data tripwire is set,
# a machine that was asleep — is not an alarm. A run of silent refusals is what
# this catches and nothing else does: `snapshot-data.sh` exits 0 on a refusal by
# design, its `Type=oneshot` unit still reports `Result=success`, and pruning
# never deletes the newest snapshot, so the entry count stays >= 1 forever
# (backlog #1416).
SNAPSHOT_MAX_AGE_SECONDS = 3 * 3600.0

# ── Tailnet TLS leaf ───────────────────────────────────────────────────────
# The leaf `web/vite.config.ts` prefers for the Mission Control frontend, named by
# the same two parts the script and Vite use: the directory under `REPO` and the
# host whose `.crt`/`.key` pair it selects BY EXISTENCE (`fs.existsSync`, not
# validity), so a pair that stands there expired is served tailnet-wide.
# `scripts/renew-tailnet-cert.sh` keeps its own `TAILNET_CERT_HOST` default — this is
# a read-side name, and the script is the writer.
TAILNET_CERT_DIR = "agent-services/cert"
TAILNET_CERT_HOST = "goliath.taile37041.ts.net"
# Alert at this many days left or fewer. Strictly BELOW the renew window, which is
# `CERT_RENEW_WINDOW_DAYS:-14` (`scripts/renew-tailnet-cert.sh:60`), and that gap is
# the whole point: at exactly 14 the page would fire on the first morning the window
# opens, before the 04:18 mint has had its chance, and a healthy box would hear from
# this every year on a day nothing is wrong. Ten days in, at least one daily run has
# already declined to produce a replacement — which is the condition this watch
# exists for, because nothing else reads it. #1727 made the unit's non-zero exit the
# ONLY signal of a refused mint, and `git grep -E 'is-failed|--failed|OnFailure'`
# over scripts/, workers/, app/ and agent-services/ answers with two prose comments
# and no code path, while `scripts/service_health_check.py:875` `_UNITS_FAIL_RE`
# matches `.timer` names only — so a service that exits 1 daily keeps every published
# row green.
TAILNET_LEAF_MIN_DAYS_LEFT = 10

# ── Error-rate detection ───────────────────────────────────────────────────
LOG_FILES = (
    f"{DATA_ROOT}/logs/server.err",
    f"{DATA_ROOT}/logs/mcp.err",
)
# NOT server.log / mcp.log. server.py's logging.basicConfig writes to stderr,
# which supervisord maps to *.err, so all application logs (INFO through
# CRITICAL, and every traceback) land there. server.log is uvicorn's access
# log and contains zero error-shaped lines — a watchdog grepping it would find
# nothing forever.
LOG_READ_CAP_BYTES = 4 * 1024 * 1024
CHRONIC_MIN_DISTINCT_HOURS = 3
# The chronic set is learned from a bounded backward scan and CACHED. Without
# an expiry it is learned exactly once, on the first boot after the state dir
# is created, and every steady-state error that starts happening afterwards is
# "novel" forever — so the next promotion is reverted for a recurring failure
# it did not cause. Re-learn daily.
CHRONIC_REFRESH_SECONDS = 24 * 3600.0
NOVEL_SIGNATURE_THRESHOLD = 5           # one novel signature this many times
NOVEL_FATAL_DISTINCT_THRESHOLD = 3      # distinct novel tracebacks
NOVEL_IN_CHANGED_PATH_THRESHOLD = 2     # novel + names a file the promo touched

# ── Rollback requests ──────────────────────────────────────────────────────
# A process inside the blast radius (the backend, the aggregator) cannot roll
# back inline — the rollback stops it partway through. It writes a request and
# the guardian performs it. Stale requests are discarded rather than obeyed:
# the state they were reasoning about is long gone.
ROLLBACK_REQUEST_MAX_AGE_SECONDS = 900.0

# ── Data-damage tripwire ───────────────────────────────────────────────────
# The one failure class `git reset --hard` structurally cannot undo: the KG
# and the vault are gitignored, so a change that deletes rows or notes boots
# fine, logs nothing, and survives the revert.
DATA_DROP_FRACTION = 0.05

#: Only the fallback branch of `kg_db_path` below uses this, and only because that
#: branch is the one where no resolver could be loaded at all. Everything else
#: that needs this layout reads `app.data_root.KG_DB_RELATIVE`.
_KG_DB_RELPATH = "_pipeline/vault-derived/kg.sqlite"


#: Which of the two branches of `kg_db_path` answered, returned as its second half
#: and stored in `KG_DB_SOURCE`. The reason `evaluate_data_damage` builds and the
#: staging probe both print it. It exists because on the deployed box the resolver
#: and the fallback name the SAME file — the fallback root and the production data
#: root are both `/home/alansrobotlab/lloyd-data` — so no printed path can ever
#: show which branch ran, and a probe that only prints a path proves nothing about
#: the branch it is nominally testing (#1525, review of round SM_20260926_073331).
KG_SOURCE_RESOLVER = "resolver"
KG_SOURCE_FALLBACK = "fallback-literal"


def kg_db_path(repo: str = REPO,
               fallback_root: str = DATA_ROOT) -> tuple[str, str]:
    """Where the knowledge-graph store the tripwire counts lives, and who said so.

    Returns `(path, source)` with `source` one of `KG_SOURCE_RESOLVER` or
    `KG_SOURCE_FALLBACK`.

    Restating `_pipeline/vault-derived/kg.sqlite` against `DATA_ROOT` was the
    defect: the data root moved to `~/lloyd-data` on 2026-09-22, and a copy of a
    path whose root moved returns a clean-looking non-answer — here a missing file
    reads as an unreadable graph, which is what #1525 is about. The resolver is
    asked instead, so a `LLOYD_DATA` set for the watchdog is followed by both it
    and `app.paths`, and the layout is spelled in one place (`KG_DB_RELATIVE`).

    The fallback is that pre-#1525 literal, and it stays reachable on purpose: a
    watchdog that dies because its resolver is missing or refuses
    (`DataRootMissing` on a production root with no marker) is worse than one
    counting against a path it can name. `datawatch.py:133` sets the precedent
    for degrading rather than raising. The second return value is what stops that
    deliberate degradation from being invisible: the caller says out loud which
    store it read *and* which rule named it.
    """
    resolver = _data_root_module(repo)
    if resolver is not None:
        try:
            return (str(resolver.kg_store_for_tree(__import__("pathlib").Path(repo))),
                    KG_SOURCE_RESOLVER)
        except Exception:  # noqa: BLE001 - DataRootMissing and anything like it
            pass
    return (str(__import__("pathlib").Path(fallback_root) / _KG_DB_RELPATH),
            KG_SOURCE_FALLBACK)


def quarantine_dir(repo: str = REPO, data_root: str = DATA_ROOT):
    """Where inert residue found inside the code tree is MOVED to, or None.

    The guardian's `datawatch.quarantine_inert` asks this instead of spelling the
    directory, so that the answer comes from the same place `app.paths.QUARANTINE_DIR`
    builds its own: `QUARANTINE_DIR_RELATIVE` in the repo's `app/data_root.py`, read
    through `_data_root_module` by path exactly as `kg_db_path` reads the store layout
    — this file runs from a pinned snapshot under `/usr/bin/python3`, where `app.paths`
    is not importable and the venv is not there.

    None means THIS process cannot read the layout, and it is deliberately not a
    guess. `kg_db_path` degrades to a literal on purpose because counting a missing
    file is survivable; here the alternative to a real answer is moving a file nobody
    can name a reason for — the exact un-witnessed relocation #2110 exists to instrument.
    `datawatch` turns the None into a refusal that says which constant was unreadable,
    and the file keeps alerting: a watchdog that will not move a stray on an
    unverifiable layout is the loud half of the same fact.
    """
    resolver = _data_root_module(repo)
    if resolver is None:
        return None
    relative = getattr(resolver, "QUARANTINE_DIR_RELATIVE", None)
    if relative is None:
        return None
    return str(__import__("pathlib").Path(data_root) / relative)


def vault_root(repo: str = REPO) -> str:
    """The vault THIS process may write, resolved the way the rest of the tree resolves it.

    The literal this replaces named one absolute vault and no caller could move it,
    while everything the watchdog *measures* was already movable: `vaultwatch.VAULT_ROOT`
    and `vaultwatch.snapshot_repo()` read `LLOYD_VAULT_ROOT` and
    `LLOYD_VAULT_BACKUP_REPO`, and `scripts/backup/backup-vault.sh` and
    `app/data_root.py::vault_root()` resolve the same names. Two knobs with one of them
    stuck is how `memory/2026-10-21.md` came to carry three `## Self-mod guardian: Vault
    snapshots are not arriving` sections naming a fixture repository under
    `~/lloyd-work/.t/`: the automod gate's review-prefetch checkout ran the poller, and
    the live vault's daily note was the only human-facing sink that process could reach
    (#3149). Making the sink follow the same environment the measurement already follows
    is what bounds which process may write where: an alert can now only ever land in the
    vault its own caller resolved, so a throwaway checkout, a gate prefetch tree or a
    pytest tmp home writes its own `memory/` and leaves the live one alone.

    The resolver is asked first — `app/data_root.py::vault_root()` through
    `_data_root_module`, the same load-by-path `kg_db_path` and `quarantine_dir` use,
    because this file runs from the pinned snapshot under `/usr/bin/python3`, where
    `app.paths` is not importable and the venv is not there. The env-then-`HOME`
    fallback is second. Unlike `KG_DB_SOURCE` no `source` marker comes back, and that is
    deliberate rather than an oversight: the fallback restates the resolver's own body
    byte for byte, so there is no layout the two branches could name differently, which
    is the only thing a source marker has ever distinguished (#1525).
    """
    import os
    from pathlib import Path

    resolver = _data_root_module(repo)
    if resolver is not None:
        resolve = getattr(resolver, "vault_root", None)
        if resolve is not None:
            try:
                return str(resolve())
            except Exception:  # noqa: BLE001 - a watchdog that cannot start is worse
                pass
    # Both override names, at the precedence `app.data_root.vault_root()`
    # uses: this watchdog reports on the vault a trial believes it is writing,
    # so honouring one name and not the other watches the wrong tree.
    override = (os.environ.get("LLOYD_VAULT_ROOT")
                or os.environ.get("LLOYD_VAULT"))
    return str(Path(override)) if override else str(Path.home() / "obsidian")


KG_DB, KG_DB_SOURCE = kg_db_path()
VAULT_ROOT = vault_root()

# ── Vault tripwire (every tick, not only while observing) ──────────────────
# `vaultwatch.py` owns the thresholds; these name what the guardian acts on.
# Sync is stopped first because it is the one writer that turns a local wipe
# into a remote one — it did exactly that on 2026-09-10 and 2026-09-12.
OBSIDIAN_SYNC_PROGRAM = "agent-obsidian-sync"
#: The ROUTE, not a URL. The literal this replaced named an address no caller could
#: move, so a copy of the guardian running anywhere — a round worktree, a gate review
#: prefetch tree, a pytest process — halted the LIVE fleet on a tripwire it had measured
#: against its own sandbox: `pause_journal` id 21, actor `guardian-vault-trip`, held
#: dispatch for 7 h 01 m on 2026-10-21 while the deployed guardian's journal and
#: `vault-incidents/` show no such trip. The URL is built per process by
#: `workers_pause_url`, and a process that is not the watchdog is refused outright by
#: `deployed_watchdog_refusal` (#3154).
WORKERS_PAUSE_PATH = "/api/workers/pause"

# ── Paths ──────────────────────────────────────────────────────────────────
import os as _os
from pathlib import Path as _Path

AUTOMOD_STATE = _Path(
    _os.environ.get("LLOYD_AUTOMOD_STATE", _Path.home() / ".local/state/lloyd-automod")
)
GUARDIAN_STATE = _Path(
    _os.environ.get("LLOYD_GUARDIAN_STATE", _Path.home() / ".local/state/lloyd-guardian")
)
#: The one directory inside the guardian state dir that `guardian-stage.sh` promotes code
#: into — its `DST="$HOME/.local/state/lloyd-guardian/bin"`, line 31 — and the directory
#: `lloyd-guardian.service:29`'s `ExecStart` runs its `guardian.py` from.
#: `deployed_watchdog_refusal` below asks whether a module came from here.
WATCHDOG_BIN_DIR = "bin"


def workers_pause_url(backend_health_url: "str | None" = None) -> str:
    """The pause sink for THIS process, from the backend base it already resolved.

    `guardian.py:397` has held `args.backend_url` since before this existed, and the file
    already derives other backend URLs from it by the same `rsplit("/health", 1)`.
    `_pause_workers` was the one caller that skipped the value and posted to a module
    literal, so the resolution half of #3154 is this function reading a field that was
    already plumbed — not a new knob.

    With nothing set — the deployed shape, since no unit sets `LLOYD_BACKEND_URL` and the
    argparse default is `BACKEND_HEALTH_URL` — the result is byte-identical to the literal
    this replaces.
    """
    base = (backend_health_url or BACKEND_HEALTH_URL).rsplit("/health", 1)[0].rstrip("/")
    return base + WORKERS_PAUSE_PATH


def deployed_watchdog_refusal(module_file: "str | None" = None,
                              state_dir: "_Path | str | None" = None) -> "str | None":
    """None when the caller's `guardian.py` IS the promoted watchdog; else why not.

    Why a *location* check rather than a `HOME` or state-dir check, which is what the
    2026-10-21 halt defeats: `scripts/automod/worktree.py:87` symlinks every home entry
    except `HOME_LINK_SKIP = {lloyd, lloyd-data}` into the live account, so a round's
    `<home>/.local/state/lloyd-guardian` IS the deployed state dir, and the review-prefetch
    rung runs with the real `HOME` anyway. Both of those answers say "owner" for the
    process that halted the fleet for 7 h 01 m. What does separate them is which copy of
    `guardian.py` the interpreter loaded, because `lloyd-guardian.service:29` runs
    `/usr/bin/python3 %h/.local/state/lloyd-guardian/bin/guardian.py` — a promoted
    snapshot that `guardian-stage.sh` compiles and self-tests before it installs — while a
    gate worktree, a prefetch tree, a repo checkout or a pytest import loads the module
    from wherever that tree happens to be.

    Returns a refusal string rather than raising, because the trip paths record what
    `actions["workers"]` said into a human-facing marker; a raise would take the vault
    evidence and the promotion halt with it. The alert a *real* trip sends is unchanged.
    """
    here = _Path(module_file if module_file is not None else __file__).resolve()
    bin_dir = (_Path(state_dir) if state_dir is not None else GUARDIAN_STATE) \
        .expanduser() / WATCHDOG_BIN_DIR
    if here.is_relative_to(bin_dir.resolve()):
        return None
    return (f"pause refused: this process's guardian module is {here}, which is not the "
            f"watchdog under {bin_dir}; only the promoted snapshot posts to "
            f"{workers_pause_url()}")

#: The source-checkout route a published command falls back to where nothing has been
#: promoted yet: `<REPO>/agent-services/guardian/<script>`. `REPO` is the same
#: account-named literal `guardian-stage.sh:30`'s `SRC` copies from, and it is a literal
#: for the reason `deployed_watchdog_refusal` insists on a location: a round's worktree is
#: a DIFFERENT directory that also holds these files, and which copy a process happened
#: to load says nothing about which route a person can still run tomorrow.
WATCHDOG_SRC_REL = ("agent-services", "guardian")


def published_watchdog_script(module_file: "str | None" = None,
                              state_dir: "_Path | str | None" = None) -> str:
    """The script path to name in a watchdog command a HUMAN will run later.

    Never `module_file`, and that omission is the whole of #3795. `memory/2026-11-04.md`
    carries three `## Self-mod guardian: Vault snapshots are not arriving` sections whose
    "same reading, and the same bound, from a shell:" line ordered the reader to run
    `/usr/bin/python3 ~/lloyd-work/SM_20261104_123801/home/lloyd/agent-services/guardian/`
    `vaultwatch.py status`: that process had loaded `vaultwatch` out of an automod round's
    worktree, the round was cleaned, and `ls -d ~/lloyd-work/SM_20261104_123801` now exits
    2, so the restore directive in a live alarm cannot be executed at all. The line that
    tells a person under pressure what to type is not a comment; a path that exists only
    while the writer's tree exists is not an instruction.

    The route is chosen the way `deployed_watchdog_refusal` decides whether a process IS
    the watchdog, for the same reason: `scripts/automod/worktree.py:87` symlinks every
    home entry except `lloyd`/`lloyd-data` into a round, so `<GUARDIAN_STATE>/bin` is the
    promoted snapshot whichever tree loaded this module, and `bin/<script>` is what
    `lloyd-guardian.service:29` actually runs. So the same render comes back from the
    watchdog's own process and from a round's, and neither is the tree that rendered it.
    Where nothing has been promoted (`guardian-stage.sh` never ran on this box), the
    fallback is the source checkout, which is stable across a round's cleanup too.
    """
    here = _Path(module_file if module_file is not None else __file__).resolve()
    bin_dir = (_Path(state_dir) if state_dir is not None else GUARDIAN_STATE) \
        .expanduser() / WATCHDOG_BIN_DIR
    promoted = bin_dir / here.name
    if promoted.is_file():
        return str(promoted)
    return str(_Path(REPO).expanduser().joinpath(*WATCHDOG_SRC_REL) / here.name)


# Where `snapshot-data.sh` writes the hourly read-only snapshots of DATA_ROOT:
# the same resolution as the script's `${LLOYD_DATA_SNAPSHOTS:-$HOME/.lloyd-data-snapshots}`,
# because the alert that sends a person to look for a restore point has to name
# a directory that exists. The literal this replaces,
# `/home/.lloyd-data-snapshots`, has never existed on any machine (#1416).
DATA_SNAPSHOTS = _os.environ.get("LLOYD_DATA_SNAPSHOTS",
                                 str(_Path.home() / ".lloyd-data-snapshots"))
SUPERVISOR_SOCK = _os.environ.get("LLOYD_SUPERVISOR_SOCK", "/tmp/agent-supervisor.sock")
# Must exceed stopwaitsecs (15s) — a blocking stopProcess(wait=True) legitimately
# takes that long, and a shorter client timeout reports "error: timed out" for a
# stop that is actually working, so the rollback proceeds without knowing whether
# the writers are down. Observed exactly that during the 11:30 rollback.
SUPERVISOR_RPC_TIMEOUT = 45.0
SUPERVISORD_UNIT = "agent-supervisord.service"

# Suppress an identical alert title repeating inside this window.
ALERT_REPEAT_SECONDS = 900.0
# Speech repeats far more slowly than the toast. A toast you have already seen
# costs a glance; a sentence you have already heard costs the whole sentence,
# and the nag re-announces an unresolved BROKEN state every 15 minutes for as
# long as it lasts. At 900s that is four utterances an hour, indefinitely —
# which is how a useful alarm becomes one that gets muted for good.
VOICE_REPEAT_SECONDS = 3600.0

SELFTEST_INTERVAL_SECONDS = 24 * 3600.0
# A failed daily selftest is asked again this soon, not in a day. Its first run
# is the guardian's first tick, which on a cold boot is ~2 s after systemd
# starts it — before supervisord's socket exists or either service answers — so
# the three stack-dependent checks fail by construction. Every cold boot from
# 2026-09-15 to 09-23 paged "Guardian self-test failed" (needs_human, every
# channel) that way, and the heartbeat then published `selftest: false` for the
# next 24 h over a stack that had been healthy since minute one.
SELFTEST_RETRY_SECONDS = 120.0
# Inside this window after the guardian starts, a failed selftest is logged and
# retried, never alerted. Ten minutes covers a cold boot of the stack it probes
# (backend + aggregator, ~1 min) with room; a watchdog that truly cannot act is
# still reported ten minutes after boot rather than within seconds of it.
SELFTEST_BOOT_GRACE_SECONDS = 600.0
HEARTBEAT_NAME = "heartbeat.json"
