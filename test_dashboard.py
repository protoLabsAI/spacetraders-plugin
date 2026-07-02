"""Dashboard page contract — the #1640 bridge-replay adoption markers, host-free.

``dashboard.py`` is a relative-import module (it needs the plugin package around
it), so this suite asserts on the SOURCE of the inline page instead of importing
it: the page must subscribe with a ``since`` high-water mark, persist each event's
``seq`` under the sessionStorage key, and disarm the 60s poll once a seq'd event
proves the host replays (protoAgent #1640 — replay-on-subscribe). Textual, but
load-bearing: losing any marker silently regresses the dashboard to poll-only
freshness, and keeping the boot-time poll is what preserves pre-#1640 hosts.
"""

from __future__ import annotations

from pathlib import Path

PAGE_SRC = (Path(__file__).resolve().parent / "dashboard.py").read_text(encoding="utf-8")


def test_subscribes_with_since_high_water_mark():
    # The subscribe must carry `since` (0 on first boot = "replay what you have"),
    # sourced from the persisted mark — not a bare pre-#1640 subscribe.
    assert '"protoagent:subscribe", patterns:["spacetraders.#"], since: since' in PAGE_SRC
    assert 'sessionStorage.getItem(SEQ_KEY)' in PAGE_SRC


def test_tracks_seq_per_event_in_session_storage():
    # Every seq'd protoagent:event advances the stored high-water mark, so a
    # remounted page resumes from where it left off (sessionStorage is same-origin
    # with the console — it survives the hide→unmount→reopen cycle).
    assert 'typeof m.seq === "number"' in PAGE_SRC
    assert "sessionStorage.setItem(SEQ_KEY, String(m.seq))" in PAGE_SRC


def test_disarms_poll_on_first_seq_but_keeps_it_for_old_hosts():
    # The first seq'd event proves the host replays (#1640) → the 60s poll dies.
    assert "clearInterval(pollTimer)" in PAGE_SRC
    # …but it must still ARM at boot: hosts that predate #1640 never send seq,
    # and the standalone page has no bridge at all — the poll is their freshness.
    assert "pollTimer = setInterval(poll, 60000)" in PAGE_SRC
