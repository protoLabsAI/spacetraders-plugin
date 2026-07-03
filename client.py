"""Thin async client for the SpaceTraders v2 API (https://spacetraders.io).

protoTrader-in-space's link to a *live* galactic economy — real ships, real
markets, real contracts on a shared persistent universe that resets every few
weeks. This module is just transport: token loading, the HTTP call, rate-limit
backoff, and turning the API's error envelope into a readable string. The agent
tools in ``tools.py`` build on it.

Auth: a per-agent **agent token** (bearer). Get one by registering an agent
(`st_register`, needs an **account token** from your spacetraders.io account),
or paste an existing one. Resolution order: ``SPACETRADERS_TOKEN`` env → in-process
config (seeded by ``register()``) → this agent's **scoped** ``secrets.yaml`` → the
legacy ``config/spacetraders.token`` (gitignored). Persistence is per-agent scoped
so fleet/workspace agents keep their token across reloads (not just the host).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import deque
from pathlib import Path

import httpx

BASE_URL = "https://api.spacetraders.io/v2"
_TOKEN_FILE = Path(__file__).resolve().parents[2] / "config" / "spacetraders.token"

# SpaceTraders rate limit: ~2 requests/second (token bucket, short bursts allowed).
# We self-pace to a min interval so autonomous loops never trip the 429 path; the
# 429 handler below is the safety net for bursts and other clients on the token.
_MIN_INTERVAL = 0.55
_rl_lock = asyncio.Lock()
_last_call_at = 0.0


async def _pace() -> None:
    """Block until at least _MIN_INTERVAL has passed since the last request."""
    global _last_call_at
    async with _rl_lock:
        loop = asyncio.get_event_loop()
        wait = _MIN_INTERVAL - (loop.time() - _last_call_at)
        if wait > 0:
            await asyncio.sleep(wait)
        _last_call_at = asyncio.get_event_loop().time()


# ── client-side error tally ─────────────────────────────────────────────────────────
# A malformed request shape can fail forever, politely, one call at a time — live
# precedent: 157×422 on ?traits=FUEL_STATION (a waypoint TYPE sent as a trait) over
# weeks, every error swallowed by a caller's fallback. This tally is the ground truth
# the st-api-errors tripwire reads: bounded, in-process, one boolean check on the
# success path. 429s are excluded — rate-limit pushback is normal operation here.
_API_ERRORS: deque = deque(maxlen=512)

# Collapse the concrete id after a collection segment so retries of the same broken
# request SHAPE aggregate under one key, not one key per ship/waypoint.
_ID_SEGMENT = re.compile(r"/(ships|contracts|systems|waypoints|agents|factions)/[^/]+")
_SINGULAR = {"ships": "ship", "contracts": "contract", "systems": "system",
             "waypoints": "waypoint", "agents": "agent", "factions": "faction"}


def path_template(path: str) -> str:
    """/my/ships/PROTO-1/navigate → /my/ships/{ship}/navigate (bare collections keep)."""
    return _ID_SEGMENT.sub(lambda m: f"/{m.group(1)}/{{{_SINGULAR[m.group(1)]}}}", path)


def record_api_error(method: str, path: str, status: int, ts: float | None = None,
                     params: dict | None = None) -> None:
    """Tally one error response. Drops 429s (backoff pressure, not a defect signal)
    and never raises — a broken tally must not break the call path.

    Each entry also keeps the CONCRETE request (path + query) as a sample: the template
    is the aggregation key, but the smoking gun of the precedent incident was a query
    param (``?traits=FUEL_STATION``) — invisible in the template, so without the sample
    the tripwire could say *which* endpoint fails but never *how* it was called."""
    if status == 429:
        return
    try:
        q = "&".join(f"{k}={params[k]}" for k in sorted(params)) if params else ""
        sample = f"{method.upper()} {path}{'?' + q if q else ''}"[:140]
        _API_ERRORS.append((ts if ts is not None else time.time(),
                            f"{method.upper()} {path_template(path)}", int(status), sample))
    except Exception:  # noqa: BLE001
        pass


def api_error_stats(window_s: float = 1800.0, now: float | None = None) -> dict[tuple[str, int], int]:
    """Aggregated error counts by (endpoint template, status) inside the window —
    what the st-api-errors verifier reads. ``now`` is injectable for tests."""
    cutoff = (now if now is not None else time.time()) - window_s
    stats: dict[tuple[str, int], int] = {}
    for ts, endpoint, status, _sample in list(_API_ERRORS):   # snapshot: appends never race the scan
        if ts >= cutoff:
            stats[(endpoint, status)] = stats.get((endpoint, status), 0) + 1
    return stats


def api_error_samples(window_s: float = 1800.0, now: float | None = None) -> dict[tuple[str, int], str]:
    """Latest concrete failing request per (endpoint template, status) inside the window.
    Pairs with :func:`api_error_stats`: the counts say an endpoint keeps failing, the
    sample says exactly how it was called — what the trip prompt means by 'capture the
    exact request'."""
    cutoff = (now if now is not None else time.time()) - window_s
    samples: dict[tuple[str, int], str] = {}
    for ts, endpoint, status, sample in list(_API_ERRORS):
        if ts >= cutoff and sample:
            samples[(endpoint, status)] = sample   # deque is append-ordered: last write wins
    return samples


def clear_api_errors() -> None:
    """Drop the tally — called on universe-reset recovery: the dead token's 401 wall is
    the OLD epoch's story, and letting it ride would trip st-api-errors for up to a full
    window AFTER the fresh token already fixed it."""
    _API_ERRORS.clear()


class SpaceTradersError(Exception):
    """An API error envelope, already formatted for the agent to read.

    ``code`` carries the SpaceTraders error code when the failure came from an API
    envelope — e.g. 4111 (call sign already claimed), 4113 (token is from a
    previous universe reset). ``None`` for client-side errors (no token, network
    give-up). Callers branch on it (see ``is_reset_error``)."""

    def __init__(self, message: str, *, code: int | None = None):
        super().__init__(message)
        self.code = code


# Token set from the plugin config (console: System → Settings → SpaceTraders),
# seeded by the plugin's register() from secrets.yaml at graph build.
_CONFIG_TOKEN: str | None = None
_CONFIG_ACCOUNT_TOKEN: str | None = None
_CONFIG_CALL_SIGN: str | None = None
_CONFIG_FACTION: str | None = None


def set_config_token(
    token: str | None,
    account_token: str | None = None,
    call_sign: str | None = None,
    faction: str | None = None,
) -> None:
    global _CONFIG_TOKEN, _CONFIG_ACCOUNT_TOKEN, _CONFIG_CALL_SIGN, _CONFIG_FACTION
    _CONFIG_TOKEN = (token or "").strip() or None
    if account_token is not None:
        _CONFIG_ACCOUNT_TOKEN = (account_token or "").strip() or None
    if call_sign is not None:
        _CONFIG_CALL_SIGN = (call_sign or "").strip() or None
    if faction is not None:
        _CONFIG_FACTION = (faction or "").strip() or None


def set_call_sign(symbol: str) -> None:
    """Remember the active call sign in-process so reset-recovery can re-register
    the same agent without the operator re-typing it."""
    global _CONFIG_CALL_SIGN
    _CONFIG_CALL_SIGN = (symbol or "").strip() or _CONFIG_CALL_SIGN


def call_sign() -> str | None:
    """The agent call sign to (re-)register (config or env)."""
    return _CONFIG_CALL_SIGN or (os.environ.get("SPACETRADERS_CALL_SIGN", "").strip() or None)


def faction() -> str:
    """The starting faction for a (re-)register (config or COSMIC default)."""
    return _CONFIG_FACTION or (os.environ.get("SPACETRADERS_FACTION", "").strip() or "COSMIC")


def is_reset_error(exc: Exception) -> bool:
    """True when a failure means the agent token is from a previous SpaceTraders
    universe reset (code 4113) — i.e. re-registering is the fix, not retrying."""
    return getattr(exc, "code", None) == 4113 or "reset_date" in str(exc)


def account_token() -> str | None:
    """The account token used to register a new agent (config or env)."""
    return _CONFIG_ACCOUNT_TOKEN or (os.environ.get("SPACETRADERS_ACCOUNT_TOKEN", "").strip() or None)


def _secrets_yaml_path() -> Path:
    """The THIS-AGENT-scoped ``secrets.yaml`` — the exact file the server seeds the
    token from at graph build (``register()`` → plugin config). Resolving it is what
    makes a save survive a reload AND be visible to this agent's own views: a
    cwd-relative ``config/secrets.yaml`` only happens to be right for the HOST (cwd =
    repo root); a fleet/workspace agent's scoped secrets live at ``<workspace>/secrets.yaml``,
    so the old write stranded the token in the host's config and the agent re-seeded
    from its own (empty) secrets on reload → "no token set"."""
    try:
        # The host's resolved, instance-scoped path (graph/config_io). This is the
        # one the plugin-config layer reads `spacetraders.token` back from.
        from graph.config_io import SECRETS_YAML_PATH  # type: ignore

        return Path(SECRETS_YAML_PATH)
    except Exception:  # noqa: BLE001 — running outside the host (tests / fresh_start)
        cfg = os.environ.get("PROTOAGENT_CONFIG_DIR")
        return (Path(cfg) if cfg else Path("config")) / "secrets.yaml"


def _read_secrets_token() -> str | None:
    """Read ``spacetraders.token`` straight from the scoped secrets.yaml — the
    same file ``save_token`` writes, so reads resolve even if the in-memory seed
    (``register()``) hasn't run in this process."""
    try:
        import yaml

        path = _secrets_yaml_path()
        data = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
        tok = ((data.get("spacetraders") or {}).get("token") or "").strip()
        return tok or None
    except Exception:  # noqa: BLE001
        return None


def load_token() -> str | None:
    """Resolve the agent token: env → in-process config → scoped secrets.yaml → legacy file."""
    tok = os.environ.get("SPACETRADERS_TOKEN", "").strip()
    if tok:
        return tok
    if _CONFIG_TOKEN:
        return _CONFIG_TOKEN
    tok = _read_secrets_token()
    if tok:
        return tok
    try:
        tok = _TOKEN_FILE.read_text().strip()
        return tok or None
    except OSError:
        return None


def save_token(token: str) -> None:
    """Persist the active agent token to THIS AGENT's scoped ``secrets.yaml`` (the exact
    file the server seeds from on reload) AND apply it live in this process
    (``_CONFIG_TOKEN``) — so a fresh-start or agent swap takes effect immediately, with
    one consistent store that's also visible to this agent's fleet/dashboard views.
    Falls back to the legacy token file only if secrets.yaml can't be written."""
    global _CONFIG_TOKEN
    token = token.strip()
    _CONFIG_TOKEN = token  # live: this process switches agent right away
    try:
        import yaml

        path = _secrets_yaml_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (yaml.safe_load(path.read_text()) if path.exists() else {}) or {}
        data.setdefault("spacetraders", {})["token"] = token
        path.write_text(yaml.safe_dump(data, default_flow_style=False, sort_keys=False))
        try:
            path.chmod(0o600)  # secrets file — owner-only (matches the host's writer)
        except OSError:
            pass
    except Exception:  # noqa: BLE001 — never lose the token
        _TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
        _TOKEN_FILE.write_text(token + "\n")


async def call(
    method: str,
    path: str,
    *,
    token: str | None = None,
    json: dict | None = None,
    params: dict | None = None,
    auth: bool = True,
) -> dict:
    """Make one API call and return the parsed ``data`` payload (dict or list).

    Retries on 429 (rate limit) honoring ``Retry-After``. Raises
    ``SpaceTradersError`` with a readable message on any 4xx/5xx error envelope.
    """
    if auth:
        token = token or load_token()
        if not token:
            raise SpaceTradersError(
                "no SpaceTraders token — set SPACETRADERS_TOKEN or write "
                "config/spacetraders.token. Register an agent first (needs an "
                "account token from your spacetraders.io account)."
            )
    headers = {"Authorization": f"Bearer {token}"} if (auth and token) else {}
    if json is not None:
        headers["Content-Type"] = "application/json"
    url = f"{BASE_URL}{path}"

    async with httpx.AsyncClient(timeout=30.0) as http:
        for attempt in range(4):
            await _pace()
            try:
                resp = await http.request(method, url, headers=headers, json=json, params=params)
            except (httpx.TransportError, httpx.TimeoutException) as e:
                # Transient network blip (ConnectError / ReadTimeout / etc.) — back off and
                # retry instead of letting it bubble up and drop the engine's ops loop (the
                # 'Autopilot errored (ConnectTimeout)' failures). Engine hardening, pt 2.
                if attempt < 3:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                raise SpaceTradersError(f"network error after retries: {type(e).__name__}") from e
            if resp.status_code == 429 and attempt < 3:
                await asyncio.sleep(float(resp.headers.get("Retry-After", "1")) + 0.2)
                continue
            if not resp.is_success:
                record_api_error(method, path, resp.status_code, params=params)
            try:
                body = resp.json()
            except ValueError:
                raise SpaceTradersError(f"HTTP {resp.status_code}: {resp.text[:200]}")
            if resp.is_success:
                return body.get("data", body)
            err = body.get("error", {})
            code = err.get("code", resp.status_code)
            msg = err.get("message", "unknown error")
            code_int = code if isinstance(code, int) else None
            if code_int == 4113:
                # Universe reset: the token is from the previous cycle. Make the
                # fix unmistakable so the agent (or the watchdog) re-registers
                # instead of hammering a dead token.
                raise SpaceTradersError(
                    "[4113] SpaceTraders ran its periodic universe reset — this agent "
                    "token is from the previous cycle and is now dead. Re-register the "
                    "agent to mint a fresh token (it saves automatically): reuse your "
                    "call sign if it's free, else pick a new one. "
                    f"(server: {msg})",
                    code=4113,
                )
            raise SpaceTradersError(f"[{code}] {msg}", code=code_int)
    raise SpaceTradersError("rate limited — gave up after retries")


async def register_agent(symbol: str, faction_: str, account_tok: str) -> dict:
    """Register an agent and persist the returned **agent token** (and call sign)
    live + to secrets — the SINGLE place both ``st_register`` and reset-recovery go
    through, so a successful (re-)registration always updates the token everywhere.
    Raises ``SpaceTradersError`` (e.g. 4111 if the call sign is already claimed)."""
    data = await call("POST", "/register", token=account_tok,
                      json={"symbol": symbol, "faction": faction_})
    tok = data.get("token", "")
    if tok:
        save_token(tok)        # live _CONFIG_TOKEN + secrets.yaml — used by every later call
    set_call_sign(symbol)      # so a later reset can re-register the same agent
    return data


async def recover_from_reset() -> str:
    """Auto-recover after a universe reset: re-register the configured call sign
    with the stored account token and save the fresh agent token. Returns a status
    line. No-ops with guidance when the account token / call sign isn't configured,
    or the call sign is now claimed (so the operator picks a new one)."""
    acct = account_token()
    sym = call_sign()
    if not acct:
        return ("can't auto-recover — no account token configured (System → Settings "
                "→ SpaceTraders), so a fresh agent token can't be minted.")
    if not sym:
        return ("can't auto-recover — no call sign configured; re-register with "
                "st_register(symbol=…).")
    try:
        data = await register_agent(sym, faction(), acct)
    except SpaceTradersError as e:
        if getattr(e, "code", None) == 4111:
            return (f"call sign {sym} is already claimed this cycle — re-register with "
                    f"a new call sign (st_register).")
        return f"re-register failed: {e}"
    ag = data.get("agent", {})
    return f"re-registered {sym} after the reset — fresh token saved (credits {ag.get('credits', '?')})."
