import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import json
import sqlite3
import unittest

import reporting


class DailyInvitationCountTests(unittest.TestCase):
    """The daily summary counts invitations the way Overview does (owner, 2026-12-14: the Approvals
    notice "invitations sent" was always 0 because it read outreach_attempts, which nothing writes)."""

    def test_counts_confirmed_invitations_only_inside_the_window(self):
        database = sqlite3.connect(":memory:")
        database.execute("""CREATE TABLE engagement_events (source TEXT, source_id TEXT, identity TEXT, kind TEXT,
                            occurred_at TEXT, observed_at TEXT, raw TEXT, inference TEXT, payload TEXT)""")
        def event(identity, kind, at, payload, observed=None):
            database.execute("INSERT INTO engagement_events VALUES ('unipile',?,?,?,?,?,NULL,NULL,?)",
                             (identity + kind + at, identity, kind, at, observed or at, json.dumps(payload)))
        event("a", "initial_sent", "2026-12-01T10:00:00+00:00", {"purpose": "INVITE"})
        event("b", "initial_sent", "2026-12-01T11:00:00+00:00", {"purpose": "INITIAL", "campaign_id": "c1"})
        event("c", "initial_sent", "2026-12-01T12:00:00+00:00", {"purpose": "FIRST_MESSAGE"})   # a message, not an invitation
        event("d", "initial_sent", "2026-11-29T12:00:00+00:00", {"purpose": "INVITE"})          # before the window
        event("e", "followup_sent", "2026-12-01T13:00:00+00:00", {"purpose": "INVITE"})
        # Started before the window, confirmed inside it: counted (C1 a).
        event("f", "initial_sent", "2026-12-01T07:55:00+00:00", {"purpose": "INVITE"}, observed="2026-12-01T08:10:00+00:00")
        # Started inside the window, confirmed after it: left for the next report.
        event("g", "initial_sent", "2026-12-02T07:55:00+00:00", {"purpose": "INVITE"}, observed="2026-12-02T08:10:00+00:00")
        result = reporting.outcomes(database, "2026-12-01T08:00:00+00:00", "2026-12-02T08:00:00+00:00")
        self.assertEqual(sorted(item["identity"] for item in result["invitations"]), ["a", "b", "f"])

    def test_no_engagement_table_counts_zero(self):
        result = reporting.outcomes(sqlite3.connect(":memory:"), "2026-12-01T08:00:00+00:00", "2026-12-02T08:00:00+00:00")
        self.assertEqual(result["invitations"], [])


if __name__ == "__main__":
    unittest.main()
