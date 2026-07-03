"""Path shim for running this suite against a live protoAgent checkout.

The host's ``graph.sdk`` imports its own top-level ``events`` package; this repo ALSO
has an ``events.py`` (the plugin's bus wire), and pytest puts the repo root FIRST on
``sys.path`` — so any test that reaches ``graph.sdk`` (testkit register smoke → knobs)
would bind the WRONG ``events`` and die with ImportError. Import ``graph.sdk`` here
ONCE with the repo root pushed behind the host's roots (module cache makes every later
import hit the good copy), then release the ``events`` name so the host-free suites
still get THIS repo's module. No-op when protoAgent isn't on the path — the host-only
files already ``importorskip`` the testkit."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent


def _preload_host_sdk() -> None:
    saved = list(sys.path)
    sys.path = [p for p in sys.path if Path(p or ".").resolve() != _REPO]
    try:
        import graph.sdk  # noqa: F401 — cache it before the repo root can shadow `events`
    except Exception:  # noqa: BLE001 — no host on the path: nothing to shim
        pass
    finally:
        sys.path = saved
        sys.modules.pop("events", None)  # host-free tests import the repo's events.py


_preload_host_sdk()
