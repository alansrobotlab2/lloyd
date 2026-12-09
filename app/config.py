"""Config loading and model resolution helpers.

Loads `config.yaml` once at import, then merges `data/tool_overrides.yaml`
on top. config.yaml is read-at-boot and hand-edited / git-tracked; the
overrides file holds the UI-mutable state (server enabled, disabled_tools,
tool_search settings) and is the ONLY file the toggle routes write — a UI
click can no longer rewrite (and de-comment) the whole config, nor race a
hand-edit. `CONFIG` and `MODEL_CONFIGS` are mutable dicts; importers should
access `CONFIG` via attribute lookup on this module rather than copying
references.

The repo's `.env` (if present) is loaded into `os.environ` first, and
any `${VAR}` placeholders in config.yaml are then expanded against the
combined environment. Secrets (LiveKit API keys, Discord token, etc.)
live in `.env` — gitignored — and are referenced by name from the
committed `config.yaml`.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import logging

import yaml

from app.atomic_io import atomic_write_text
from app.paths import DATA_ROOT, LLOYD_HOME, TOOL_OVERRIDES_PATH

logger = logging.getLogger("lloyd-config")


_ENV_VAR_RE = re.compile(r"\$\{([A-Z_][A-Z0-9_]*)\}")


def _load_env_file(path: Path) -> None:
    """Parse a simple `.env` file (KEY=VALUE per line) into os.environ.

    Only sets variables that aren't already in the environment, so values
    set by supervisord / shell still win over the file. Lines beginning
    with '#' are comments; blank lines are ignored.
    """
    if not path.exists():
        return
    try:
        for raw in path.read_text().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            # Strip optional surrounding quotes
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            os.environ.setdefault(k, v)
    except OSError:
        pass


def _expand(value: Any) -> Any:
    """Recursively expand `${VAR}` placeholders in any string within a config tree.

    Unknown vars expand to empty string (matches shell behaviour). Other
    types pass through unchanged. `${LLOYD_DATA}` is the data root this process
    resolved (`app.paths.DATA_ROOT`), whether or not the variable is exported —
    production never exports it, so a Bash child running a worktree's code
    cannot inherit the live root.
    """
    if isinstance(value, str):
        return _ENV_VAR_RE.sub(
            lambda m: str(DATA_ROOT) if m.group(1) == "LLOYD_DATA"
            else os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


def _merge_tool_overrides(config: dict) -> dict:
    """Overlay data/tool_overrides.yaml onto the boot config.

    Only the UI-mutable keys are honored: per-server `enabled` /
    `disabled_tools`, the `harness.tool_search` block, and `workers.enabled`.
    Anything else in the overrides file is ignored, so a stray write can't
    shadow hand-edited config. Missing or unparseable file → config unchanged.
    """
    if not TOOL_OVERRIDES_PATH.exists():
        return config
    try:
        overrides = yaml.safe_load(TOOL_OVERRIDES_PATH.read_text()) or {}
    except Exception as e:
        logger.warning("tool_overrides.yaml unreadable, ignoring: %s", e)
        return config
    for server, o in (overrides.get("mcp_servers") or {}).items():
        if server not in (config.get("mcp_servers") or {}):
            continue  # overrides can't introduce servers, only adjust them
        cfg = config["mcp_servers"][server]
        if "enabled" in o:
            # Same shape as the `workers.enabled` warning below: the override
            # wins, and a disagreement is logged only where config.yaml takes a
            # position. A key the tracked file never mentions is not a
            # disagreement — it is an override adding a default, which is legal.
            want_enabled = bool(o["enabled"])
            if "enabled" in cfg and bool(cfg["enabled"]) != want_enabled:
                logger.warning(
                    "tool_overrides.yaml sets mcp_servers.%r.enabled: %r where "
                    "config.yaml says %r. The override wins. Reconcile the two "
                    "files, or the tracked config keeps describing a server that "
                    "is not being served.",
                    server, want_enabled, bool(cfg["enabled"]),
                )
            cfg["enabled"] = want_enabled
        if "disabled_tools" in o:
            # Override wins, deliberately: the Tools page is the live
            # authority and must be able to re-enable a tool. But a silent
            # win hides a real disagreement — browser_screenshot sat in
            # config.yaml's disabled_tools for months while the override
            # kept it advertised, so anyone reading the tracked config got
            # the wrong answer about what was switched off (2026-09-04).
            was = set(cfg.get("disabled_tools") or [])
            now = set(o["disabled_tools"] or [])
            resurrected = sorted(was - now)
            if resurrected:
                logger.warning(
                    "tool_overrides.yaml re-enables %s, which config.yaml lists as "
                    "disabled for server %r. The override wins. Reconcile the two "
                    "files, or the tracked config keeps describing a state that is "
                    "not being served.",
                    ", ".join(resurrected), server,
                )
            # The opposite direction, which is the one this box has been living
            # in: the override disables a batch of mail mutators config.yaml
            # never lists, so the tracked file implies a wider served surface
            # than the machine actually offers, and a rebuild boots tools the
            # operator switched off (#3128, `architecture/tools.md` §8). Only
            # `was - now` was ever computed, so the boot log said nothing about
            # it and the disagreement was invisible unless someone diffed the two
            # files by hand.
            extra_disables = sorted(now - was)
            if extra_disables:
                logger.warning(
                    "tool_overrides.yaml disables %s for server %r, which "
                    "config.yaml does not list as disabled for that server. The "
                    "override wins. Add them to config.yaml's disabled_tools, or "
                    "the tracked config keeps describing a state that is not being "
                    "served, and a fresh clone boots tools this box switched off.",
                    ", ".join(extra_disables), server,
                )
            cfg["disabled_tools"] = list(o["disabled_tools"] or [])
    ts = (overrides.get("harness") or {}).get("tool_search")
    if isinstance(ts, dict):
        live = config.setdefault("harness", {}).setdefault("tool_search", {})
        # Same reasoning as the disabled_tools warning above, and this half
        # went without one for longer. `tool_search.enabled` decides whether
        # the model is handed all 131 tools or a baseline plus ToolSearch —
        # about as load-bearing as a flag gets — and a bare `.update()` let
        # config.yaml claim `enabled: true` while the override served
        # `false`, with nothing logged either way. Anyone reading the tracked
        # file to find out how tools are advertised got the wrong answer, and
        # the only way to discover it was to evaluate the merge by hand
        # (2026-09-07).
        shadowed = [
            f"{k}: {live[k]!r} -> {ts[k]!r}"
            for k in sorted(ts)
            if k in live and live[k] != ts[k]
        ]
        if shadowed:
            logger.warning(
                "tool_overrides.yaml shadows harness.tool_search (%s). The "
                "override wins. Reconcile the two files, or the tracked "
                "config keeps describing a state that is not being served.",
                "; ".join(shadowed),
            )
        live.update(ts)

    # `workers.enabled` — the master switch for the whole worker pool, moved
    # here when `POST /api/workers/enable` stopped rewriting config.yaml.
    # Same shape and same warning as the two above: the override wins, and a
    # disagreement is logged rather than allowed to make the tracked file lie
    # about whether the pool runs on a fresh clone.
    wk = overrides.get("workers")
    if isinstance(wk, dict) and "enabled" in wk:
        live_wk = config.setdefault("workers", {})
        want = bool(wk["enabled"])
        if "enabled" in live_wk and bool(live_wk["enabled"]) != want:
            logger.warning(
                "tool_overrides.yaml sets workers.enabled: %r where config.yaml "
                "says %r. The override wins. Reconcile the two files, or the "
                "tracked config keeps describing a state that is not being "
                "served.", want, bool(live_wk["enabled"]),
            )
        live_wk["enabled"] = want

    # `workers.sources.<name>.inner_voice` — whether the Inner Voice observer
    # watches that source's turns. UI-mutable for the same reason
    # `workers.enabled` is: it is a thing an operator turns on to look at
    # something and off again afterwards, and config.yaml is tracked, so a
    # click that rewrote it would leave the live tree dirty and stop the
    # self-modification loop. Only this one key per source is honoured — an
    # override may not introduce a source, change its budget, or enable it.
    for name, o in ((overrides.get("workers") or {}).get("sources") or {}).items():
        if not isinstance(o, dict) or "inner_voice" not in o:
            continue
        live_src = ((config.get("workers") or {}).get("sources") or {}).get(name)
        if not isinstance(live_src, dict):
            continue  # overrides can't introduce sources, only adjust them
        if "inner_voice" not in live_src:
            # Nor can they introduce the KEY (#1464). A tracked block with no
            # `inner_voice` is a source that has no turn to observe
            # (backlog-cluster, #1015), and /api/workers/health renders it
            # null; an override `false` there turns "not observable" into
            # "switched off" — a knob that does nothing. Refused, so the next
            # save_tool_overrides() drops the stale key from the file too.
            logger.warning(
                "tool_overrides.yaml sets workers.sources.%s.inner_voice, but "
                "config.yaml's block for that source carries no inner_voice "
                "key (it is not observable). Ignored; delete the key from the "
                "override file.", name,
            )
            continue
        want_iv = bool(o["inner_voice"])
        if "inner_voice" in live_src and bool(live_src["inner_voice"]) != want_iv:
            logger.warning(
                "tool_overrides.yaml sets workers.sources.%s.inner_voice: %r "
                "where config.yaml says %r. The override wins. Reconcile the "
                "two files, or the tracked config keeps describing a state "
                "that is not being served.",
                name, want_iv, bool(live_src["inner_voice"]),
            )
        live_src["inner_voice"] = want_iv
    return config


def save_tool_overrides() -> None:
    """Persist the UI-mutable slice of CONFIG to data/tool_overrides.yaml.

    Replaces the old behavior of yaml.dump-ing the entire CONFIG back over
    config.yaml on every toggle. `workers.enabled` rides along because
    `POST /api/workers/enable` had kept that old behavior — expanded secrets,
    stripped comments, dirty tree and all — right up until it was moved here.

    One writer for the whole file: every caller rebuilds it from CONFIG, so
    two endpoints writing different slices cannot clobber each other's.
    """
    out: dict = {"mcp_servers": {}}
    for name, cfg in (CONFIG.get("mcp_servers") or {}).items():
        entry: dict = {"disabled_tools": list(cfg.get("disabled_tools") or [])}
        if "enabled" in cfg:
            entry["enabled"] = bool(cfg["enabled"])
        out["mcp_servers"][name] = entry
    ts = (CONFIG.get("harness") or {}).get("tool_search")
    if isinstance(ts, dict):
        out["harness"] = {"tool_search": ts}
    workers = CONFIG.get("workers")
    if isinstance(workers, dict):
        block: dict = {}
        if "enabled" in workers:
            block["enabled"] = bool(workers["enabled"])
        # Only sources that actually carry the key. Writing `false` for every
        # source would turn an absent value — "this source is not observable"
        # — into a decision the file now asserts.
        srcs = {
            name: {"inner_voice": bool(cfg["inner_voice"])}
            for name, cfg in (workers.get("sources") or {}).items()
            if isinstance(cfg, dict) and "inner_voice" in cfg
        }
        if srcs:
            block["sources"] = srcs
        if block:
            out["workers"] = block
    TOOL_OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        TOOL_OVERRIDES_PATH,
        yaml.dump(out, default_flow_style=False, allow_unicode=True, sort_keys=False),
    )


def _deep_merge(base: dict, over: dict) -> dict:
    """Recursively merge `over` into `base`. Dicts merge; everything else replaces."""
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _apply_config_overlay(raw: dict) -> dict:
    """Deep-merge the YAML named by $LLOYD_CONFIG_OVERLAY over `raw`.

    This is how a canary gets its own ports and its `workers.enabled: false`
    without editing the tracked `config.yaml` in its worktree (which would
    dirty the tree and risk the canary's config being committed).

    Deliberately an env var rather than a `config.local.yaml` convention: a
    stray file in the live tree would silently change production, whereas a
    stray env var cannot appear without editing a supervisor conf. An
    unreadable overlay is fatal, not ignored — a canary that silently ran on
    live config would be worse than one that refuses to boot.
    """
    path = os.environ.get("LLOYD_CONFIG_OVERLAY")
    if not path:
        return raw
    p = Path(path)
    if not p.exists():
        raise RuntimeError(f"LLOYD_CONFIG_OVERLAY points at a missing file: {p}")
    with open(p, "r") as f:
        overlay = yaml.safe_load(f) or {}
    if not isinstance(overlay, dict):
        raise RuntimeError(f"LLOYD_CONFIG_OVERLAY is not a YAML mapping: {p}")
    logger.info("config overlay applied from %s", p)
    return _deep_merge(raw, overlay)


# ------------------------------------------------------------- guard modes --
#
#: Every `mode` key a guard on this box reads out of the config, with the values
#: that key accepts. Both readers used to resolve their key with
#: `mode if mode in MODES else DEFAULT_MODE`, which made a typo indistinguishable
#: from the setting it replaced: `harness.action_review.mode: shodow` booted, and
#: the only surface that could show the miss was a corpus with no rows in it —
#: which reads exactly like a window in which nothing was flagged (#1948).
#:
#: The set is the union of the values the two readers have ever documented, and
#: `warn` is in it for BOTH keys even though `app/harness/action_review.py`
#: dropped `warn` from its `MODES` on the #1944 measurement. Accepting a value at
#: boot is not the same as honouring it: `action_review` maps `warn` onto the mode
#: `warn` always ran as (`shadow`), so a deployment written before that ruling
#: boots instead of dying over a value that changed nothing — and the recorder is
#: still not a gate, which `tests/test_action_review.py` pins two ways.
#:
#: A reader module's own `MODES` has to stay a subset of the set named here, or
#: boot would refuse a value the guard implements. `tests/test_config_guard_modes.py`
#: pins the subset relation against both modules, so the two cannot drift apart.
GUARD_MODE_KEYS: dict[str, tuple[str, ...]] = {
    "harness.action_review.mode": ("off", "shadow", "warn"),
    "harness.injection_probe.mode": ("off", "shadow", "warn"),
    "harness.vault_write_scan.mode": ("off", "shadow", "refuse"),
}


def _dig_config(cfg: dict, dotted: str):
    """(found, value) for a dotted config path. `found` is False when any part is
    absent or a non-mapping stood where a mapping was needed."""
    node = cfg
    for part in dotted.split(".")[:-1]:
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    leaf = dotted.rsplit(".", 1)[1]
    if not isinstance(node, dict) or leaf not in node:
        return False, None
    return True, node[leaf]


def read_guard_mode(cfg: dict, key: str, default: str = "") -> str:
    """The value at a `GUARD_MODE_KEYS` key as the reader sees it, or `default`.

    One resolution of the dotted path for every guard, so a reader and the boot
    check below can never disagree about what the config says — the two-sided
    failure this whole check is about (#1948).
    """
    found, value = _dig_config(cfg or {}, key)
    if not found or value is None:
        return default
    return str(value).strip().lower()


def validate_guard_modes(cfg: dict) -> None:
    """Refuse to boot on a guard-mode value this build cannot honour (#1948).

    The property is OpenAPPA's: a policy the deployment cannot honour is a
    startup failure, not a runtime hole. An absent key is the documented state
    and is not invalid — the reader defaults to `shadow`, and an empty value is
    the same absent case for `read_guard_mode`, so the two sides agree. A value
    that no branch of the reader implements has no honest behaviour left, and it
    raises here, at the import of `app.config`, beside the two `RuntimeError`s in
    `_apply_config_overlay` that already refuse a missing or non-mapping
    `$LLOYD_CONFIG_OVERLAY`.

    Deliberately *not* applied per turn. By the time a turn is running, refusing
    is not available: the guard's install path catches the exception and returns
    `None`, so raising there would un-install the very recorder whose silence
    this check exists to make impossible. The per-turn read path coerces to the
    default and says so in the log; only boot stops.
    """
    for key, valid in GUARD_MODE_KEYS.items():
        found, raw = _dig_config(cfg, key)
        if not found or raw is None:
            continue
        if str(raw).strip().lower() not in valid:
            raise RuntimeError(
                f"config key {key} = {raw!r} is not a value this build can honour. "
                f"Valid values for {key}: {', '.join(valid)} — omit the key to take "
                f"the default. Refusing to start rather than run a guard on a mode "
                f"nobody implements (#1948)."
            )


def _load_config() -> dict:
    _load_env_file(LLOYD_HOME / ".env")
    config_path = LLOYD_HOME / "config.yaml"
    if not config_path.exists():
        return {}
    with open(config_path, "r") as f:
        raw = yaml.safe_load(f) or {}
    return _merge_tool_overrides(_expand(_apply_config_overlay(raw)))


CONFIG = _load_config()
#: Before anything that reads a guard's mode can import this module: a
#: misconfiguration is a startup failure, not a runtime hole (#1948).
validate_guard_modes(CONFIG)
MODEL_CONFIGS = CONFIG.get("models", {})

def _get_model_cfg(model_name: str) -> dict:
    """Resolve the full model config dict for a model name or alias."""
    if model_name in MODEL_CONFIGS:
        return MODEL_CONFIGS[model_name]
    for _name, c in MODEL_CONFIGS.items():
        if c.get("alias") == model_name:
            return c
    # An unknown name silently resolving to {} means the caller proceeds
    # with no env overrides — i.e. against the wrong endpoint. Make the
    # misroute greppable.
    logger.warning("unknown model %r — no config/env overrides applied", model_name)
    return {}


def _get_model_env(model_name: str) -> dict:
    """Return environment variable overrides for a model."""
    cfg = _get_model_cfg(model_name)
    return dict(cfg.get("env", {}))


def _model_base_url(model_name: str) -> str:
    """Return the ANTHROPIC_BASE_URL for a model, or '' for real Anthropic models."""
    cfg: dict = MODEL_CONFIGS.get(model_name, {})
    if not cfg:
        for name, c in MODEL_CONFIGS.items():
            if c.get("alias") == model_name:
                cfg = c
                break
    return cfg.get("env", {}).get("ANTHROPIC_BASE_URL", "")


def _resolve_model_name(model_input: str) -> str:
    """Resolve alias to full model name."""
    for name, cfg in MODEL_CONFIGS.items():
        if cfg.get("alias") == model_input:
            return name
    return model_input


def service_url(name: str, default: str = "") -> str:
    """Resolve an internal service endpoint from config.yaml `services:`.

    One registry for non-model service URLs (backend, lloyd-mcp aggregator,
    QMD daemon) so swapping a port is a config edit, not a multi-file grep.
    Model endpoints stay under `models:` — that remains their single source
    of truth.
    """
    services = CONFIG.get("services") or {}
    url = services.get(name)
    return str(url) if url else default


#: The endpoint a caller falls back to when config has nothing to say about the
#: default model. A last resort, not a source of truth: `models.<default>` owns
#: this value (#1684 — surfaces that carried their own copy of the literal kept
#: probing the old port after a config port move).
DEFAULT_MODEL_BASE_URL_FALLBACK = "http://127.0.0.1:8096"
#: Named, for the same reason the URL is returned with its key: a surface that
#: probed this endpoint has to be able to say it came from the fallback and not
#: from config.
DEFAULT_MODEL_BASE_URL_FALLBACK_KEY = "app.config fallback literal (config has no models.<default> endpoint)"


def default_model_base_url_source() -> tuple[str, str]:
    """Base URL of the default model, plus the config key the answer came from.

    `default_model_base_url` is the value; this is the value with its provenance.
    A surface that PROBES the endpoint needs both, because a failure it reports
    has to name where it looked: the dispatch gate used to interpolate its own
    hardcoded :8096 into the outage alert, so a port move under `models:` paused
    the fleet while the alert pointed at a URL the primary never served (#1684).
    """
    default = (CONFIG.get("model") or {}).get("default", "primary")
    cfg = _get_model_cfg(default)
    base = cfg.get("base_url")
    if base:
        return str(base), f"models.{default}.base_url"
    env_base = (cfg.get("env") or {}).get("ANTHROPIC_BASE_URL")
    if env_base:
        return str(env_base), f"models.{default}.env.ANTHROPIC_BASE_URL"
    return DEFAULT_MODEL_BASE_URL_FALLBACK, DEFAULT_MODEL_BASE_URL_FALLBACK_KEY


def default_model_base_url() -> str:
    """Base URL of the default model — the fallback when a caller has no
    explicit ANTHROPIC_BASE_URL in its resolved model env."""
    return default_model_base_url_source()[0]


# Alias rewrites already logged. CONFIG is loaded once at import, so the
# rewrite decision is fixed for the life of the process; log it once per name
# rather than on every call from the observer's hot path.
_ALIAS_REWRITES_LOGGED: set[str] = set()


def resolve_model_alias(name: str) -> str:
    """Route 'secondary' → 'primary' when secondary_enabled is false.

    Single switch for primary-only deployments. Callers that previously
    hardcoded 'secondary' (or its port) should pass through this helper
    before resolving base_url / model name.

    The rewrite is logged once per name because it is invisible otherwise:
    Inner Voice's config said `model: secondary` from 2026-05-07 onward and
    ran on primary the whole time, because `secondary_enabled` was false.
    When de893d7 flipped that flag on for the autonomy scheduler the observer
    silently moved to a 4B model, and nothing in any log said so.
    """
    if name == "secondary" and not CONFIG.get("secondary_enabled", False):
        if name not in _ALIAS_REWRITES_LOGGED:
            _ALIAS_REWRITES_LOGGED.add(name)
            logger.info(
                "model alias 'secondary' -> 'primary' (secondary_enabled is false); "
                "every caller asking for the secondary slot gets the primary model",
            )
        return "primary"
    return name
