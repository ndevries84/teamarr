"""Tests for event_end window synthesis in the suspect-duplicate reconciliation hook.

Context: ``managed_channels`` only stores a single ``event_date`` (start
time), so before this fix ``ChannelReconciler._detect_suspect_duplicates``
always passed ``event_end=None`` into ``find_suspect_duplicates``. Per that
function's contract, a missing window on EITHER side of a pair bypasses the
overlap check entirely (there's nothing to disprove overlap with) -- which
meant the window gate was a no-op for every single pair, since every
candidate always had ``event_end=None``.

Validated against production data (first reconciliation cycle): 148 of 317
false-positive suspect-duplicate pairs were the SAME teams on DIFFERENT
days, some scoring 100.0 similarity -- caught only because the window gate
that should have ruled them out never actually ran.

The fix synthesizes ``event_end = event_date + timedelta(hours=6)`` when
only a start is known, so the overlap gate can do real work: same teams a
day apart no longer overlap and are not flagged, while same teams a few
hours apart on the same day (a genuine suspect duplicate) still overlap and
are still flagged.

Deliberately NOT changed: ``duplicate_detector.py``'s general contract for
missing windows (a window is "unavailable", and the check bypassed, when
EITHER timestamp is None) -- that stays exactly as-is. This fix lives
entirely on the caller's side, because the caller's data limitation (no
stored event_end) is what's actually being worked around, not a flaw in
the detector's own contract.
"""

import sqlite3

import pytest

from teamarr.consumers.reconciliation import ChannelReconciler

_MANAGED_CHANNELS_DDL = """
    CREATE TABLE managed_channels (
        id INTEGER PRIMARY KEY,
        event_id TEXT NOT NULL,
        event_provider TEXT NOT NULL,
        tvg_id TEXT NOT NULL,
        channel_name TEXT NOT NULL,
        channel_number TEXT,
        sport TEXT,
        league TEXT,
        event_date TEXT,
        deleted_at TEXT
    )
"""


@pytest.fixture
def conn():
    """Minimal in-memory SQLite with just the columns this hook reads."""
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(_MANAGED_CHANNELS_DDL)
    db.commit()
    yield db
    db.close()


def _insert_channel(
    conn: sqlite3.Connection,
    id: int,
    event_id: str,
    name: str,
    sport: str,
    league: str,
    event_date: str,
) -> None:
    conn.execute(
        "INSERT INTO managed_channels "
        "(id, event_id, event_provider, tvg_id, channel_name, sport, league, event_date) "
        "VALUES (?, ?, 'espn', ?, ?, ?, ?, ?)",
        (id, event_id, f"teamarr-{id}", name, sport, league, event_date),
    )


class TestSuspectDuplicateWindowSynthesis:
    """_detect_suspect_duplicates synthesizes a 6-hour event_end from
    event_date so the window-overlap gate actually narrows candidates."""

    def test_same_names_consecutive_days_not_flagged(self, conn):
        """Same teams, exactly 24 hours apart -- two different games, not
        one mis-split duplicate. Before the fix, the always-None event_end
        bypassed the window check entirely and this pair WAS flagged
        (matching the production false-positive class: same teams,
        different days)."""
        _insert_channel(
            conn, 1, "evt-1", "Lakers vs Celtics", "Basketball", "NBA", "2026-03-01 19:00:00"
        )
        _insert_channel(
            conn, 2, "evt-2", "Lakers vs Celtics", "Basketball", "NBA", "2026-03-02 19:00:00"
        )
        conn.commit()

        reconciler = ChannelReconciler(db_factory=lambda: conn)
        issues = reconciler._detect_suspect_duplicates(conn)

        assert issues == []

    def test_same_names_same_day_overlapping_flagged(self, conn):
        """Same teams, two hours apart on the SAME day -- well within the
        synthesized 6-hour window, so this remains a genuine, detectable
        suspect duplicate. Confirms the fix doesn't over-correct into
        missing real same-day duplicates."""
        _insert_channel(
            conn, 1, "evt-1", "Lakers vs Celtics", "Basketball", "NBA", "2026-03-01 19:00:00"
        )
        _insert_channel(
            conn, 2, "evt-2", "Lakers vs Celtics", "Basketball", "NBA", "2026-03-01 21:00:00"
        )
        conn.commit()

        reconciler = ChannelReconciler(db_factory=lambda: conn)
        issues = reconciler._detect_suspect_duplicates(conn)

        assert len(issues) == 1
        assert issues[0].issue_type == "suspect_duplicate"

    def test_missing_event_date_does_not_crash_and_stays_bypassed(self, conn):
        """A channel with no event_date at all must not crash the
        synthesis step -- its window stays unavailable (None/None), which
        bypasses the overlap check for that pair per
        find_suspect_duplicates' existing contract (unchanged here)."""
        _insert_channel(conn, 1, "evt-1", "Lakers vs Celtics", "Basketball", "NBA", None)
        _insert_channel(
            conn, 2, "evt-2", "Lakers vs Celtics", "Basketball", "NBA", "2026-03-01 19:00:00"
        )
        conn.commit()

        reconciler = ChannelReconciler(db_factory=lambda: conn)
        issues = reconciler._detect_suspect_duplicates(conn)

        assert len(issues) == 1
