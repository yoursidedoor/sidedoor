"""Reopening a closed conversation (owner pick R1 c, 2026-12-14).

1. A genuine message from the contact after a closure made only by the inactivity policy reopens it;
   an owner closure, an opt-out, our own messages and an acceptance do not.
2. [Reopen conversation] on Networking and Approvals reopens any closed contact.
3. Every reopen is recorded with the original closure; the inactivity policy can close it again.
"""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one; E6.T2 P15)
import datetime as dt
import html
import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import engagement
import inactivity_closure
import outreach
import workflow_tasks

PROFILE = "https://www.linkedin.com/in/riley-synthetic"
INVITED = dt.datetime(2026, 11, 6, 17, 0, tzinfo=dt.timezone.utc)
CLOSED = dt.datetime(2026, 12, 3, 17, 0, tzinfo=dt.timezone.utc)
ACCEPTED = dt.datetime(2026, 12, 13, 17, 0, tzinfo=dt.timezone.utc)
REPLIED = dt.datetime(2026, 12, 14, 17, 0, tzinfo=dt.timezone.utc)


def store():
    database = sqlite3.connect(":memory:")
    database.row_factory = sqlite3.Row
    engagement.initialize(database)
    outreach.initialize_actions(database)
    database.execute("CREATE TABLE IF NOT EXISTS suppressions (identity TEXT PRIMARY KEY, reason TEXT NOT NULL)")
    database.commit()
    return database


def event(kind, when, source_id=None, **extra):
    return dict({"source": "unipile", "source_id": source_id or kind + ":" + when.isoformat(), "profile": PROFILE,
                 "kind": kind, "occurred_at": when.isoformat(), "observed_at": when.isoformat(), "verified": True,
                 "evidence": "synthetic", "raw": {}}, **extra)


class ReopenTests(unittest.TestCase):
    def setUp(self):
        self.database = store()
        self.addCleanup(self.database.close)
        self.identity = engagement.identity_keys(self.database, PROFILE)[0]
        engagement.record_event(self.database, event("initial_sent", INVITED, purpose="INVITE", invitation=True))
        with self.database:
            self.database.execute("INSERT INTO suppressions VALUES (?,?)", (self.identity, outreach.SENT_SUPPRESSION))

    def close(self, source=engagement.INACTIVITY_CLOSURE_SOURCE, reason="27 calendar days without verified recipient engagement"):
        return engagement.close_outreach(self.database, PROFILE, reason, CLOSED, source=source)

    def reopenings(self):
        return [dict(row) for row in self.database.execute("SELECT * FROM engagement_reopenings ORDER BY reopen_id")]

    def test_worked_example_a_reply_after_an_inactivity_closure_reopens_it(self):
        self.close()
        engagement.record_event(self.database, event("accepted", ACCEPTED))                     # acceptance alone: no
        engagement.record_event(self.database, event("outbound_observed", ACCEPTED + dt.timedelta(hours=1)))   # ours: no
        self.assertEqual(engagement.stop_state(self.database, PROFILE), "OUTREACH_CLOSED")
        engagement.record_event(self.database, event("inbound", REPLIED, source_id="msg-hey"))
        self.assertIsNone(engagement.closure_status(self.database, PROFILE))
        self.assertEqual(engagement.stop_state(self.database, PROFILE), "REPLY_REQUIRES_CONTEXT")
        [row] = self.reopenings()
        self.assertEqual((row["trigger"], row["closure_source"], row["closed_at"], row["reopened_at"]),
                         (engagement.REOPENED_BY_REPLY, engagement.INACTIVITY_CLOSURE_SOURCE, CLOSED.isoformat(), REPLIED.isoformat()))
        self.assertEqual(json.loads(row["detail"])["evidence"]["source_id"], "msg-hey")
        # The historical "never repeat initial contact" suppression stays exactly as it was.
        self.assertEqual(self.database.execute("SELECT reason FROM suppressions WHERE identity=?", (self.identity,)).fetchone()[0],
                         outreach.SENT_SUPPRESSION)

    def test_an_owner_closure_or_an_opt_out_stays_closed_on_a_reply(self):
        self.close(source="explicit-cli", reason="Owner closed")
        engagement.record_event(self.database, event("inbound", REPLIED))
        self.assertEqual(engagement.stop_state(self.database, PROFILE), "OUTREACH_CLOSED")
        other = store()
        self.addCleanup(other.close)
        self.database = other
        engagement.record_event(other, event("initial_sent", INVITED, purpose="INVITE", invitation=True))
        self.close()
        engagement.record_event(other, event("inbound", REPLIED, inference={"method": "model", "sentiment": "opt_out"}))
        self.assertEqual(engagement.stop_state(other, PROFILE), "OUTREACH_CLOSED")
        # R4: the owner's button refuses someone who opted out, and nothing changes.
        self.assertEqual(engagement.reopen_conversation(other, PROFILE, "Reopened from Networking", REPLIED), {"state": "OPTED_OUT"})
        self.assertEqual(engagement.stop_state(other, PROFILE), "OUTREACH_CLOSED")
        self.assertEqual(self.reopenings(), [])

    def test_a_message_from_before_the_closure_does_not_reopen(self):
        engagement.record_event(self.database, event("inbound", CLOSED - dt.timedelta(days=1)))
        self.close()
        with self.database:
            self.assertIsNone(engagement.reopen_after_inbound(self.database, PROFILE, REPLIED))
        self.assertEqual(engagement.stop_state(self.database, PROFILE), "OUTREACH_CLOSED")

    def test_owner_reopen_replaces_the_closure_suppression_and_rearms_held_replies(self):
        with self.database:
            self.database.execute("DELETE FROM suppressions")   # so the closure's own suppression is written
        engagement.record_event(self.database, event("inbound", CLOSED - dt.timedelta(days=2)))
        for action_id, purpose, state, claimed in (("reply-older", "REPLY", "PENDING", None), ("reply-held", "REPLY", "PENDING", None),
                                                   ("reply-sent", "REPLY", "CONFIRMED_SENT", "x"), ("follow-1", "FOLLOWUP", "BLOCKED", None)):
            payload = json.dumps({"action_id": action_id, "profile": PROFILE, "purpose": purpose})
            self.database.execute("INSERT INTO outreach_actions VALUES (?,?,?,?,?,?,?,?)",
                                  (action_id, self.identity, purpose + ":" + action_id, payload, "h", state, claimed, None))
        writer = workflow_tasks.enqueue(self.database, "message_writer", "fu-1", "engagement:timing", [{"source": "s", "observed_at": CLOSED.isoformat()}],
                                        CLOSED.isoformat(), CLOSED.isoformat(), contact_id=self.identity)
        self.database.commit()
        self.close(source="explicit-cli", reason="Owner closed")
        self.assertEqual(self.database.execute("SELECT state FROM outreach_actions WHERE action_id='reply-held'").fetchone()[0], "CLOSED")
        self.assertEqual(self.database.execute("SELECT status FROM workflow_tasks WHERE task_id=?", (writer,)).fetchone()[0], "CANCELLED")
        reopened = engagement.reopen_conversation(self.database, PROFILE, "Reopened from Networking", REPLIED)
        # R5: only the newest reply the closure stopped. R12: they replied, so the follow-ups stay ended
        # (the reply path answers them instead).
        self.assertEqual((reopened["rearmed"]["reply_actions"], reopened["rearmed"]["followup_actions"],
                          reopened["rearmed"]["followup_tasks"]), (["reply-held"], [], []))
        states = dict(self.database.execute("SELECT action_id,state FROM outreach_actions").fetchall())
        self.assertEqual(states, {"reply-older": "CLOSED", "reply-held": "PENDING", "reply-sent": "CONFIRMED_SENT", "follow-1": "CLOSED"})
        self.assertEqual(self.database.execute("SELECT status FROM workflow_tasks WHERE task_id=?", (writer,)).fetchone()[0], "CANCELLED")
        # R2: the reopen starts a fresh 27-day window, so nothing is due or held right away.
        planned = inactivity_closure.plan(self.database, PROFILE, REPLIED + dt.timedelta(hours=1))
        self.assertEqual((planned["state"], planned["anchor_at"]), ("ACTIVE", REPLIED.isoformat()))
        self.assertEqual(inactivity_closure.send_gates(self.database, {"outreach_inactivity_days": 27}, PROFILE,
                                                       REPLIED + dt.timedelta(hours=1)), [])
        self.assertEqual(self.database.execute("SELECT reason FROM suppressions WHERE identity=?", (self.identity,)).fetchone()[0],
                         "LinkedIn reply stops blind outreach: REPLY_REQUIRES_CONTEXT")
        [row] = self.reopenings()
        self.assertEqual((row["trigger"], row["closure_reason"], row["why"]),
                         (engagement.REOPENED_BY_OWNER, "Owner closed", "Reopened from Networking"))
        self.assertIsNone(engagement.reopen_conversation(self.database, PROFILE, "again", REPLIED))   # already open

    def test_inactivity_can_close_it_again_from_the_latest_activity(self):
        self.close()
        engagement.record_event(self.database, event("inbound", REPLIED))
        planned = inactivity_closure.plan(self.database, PROFILE, REPLIED + dt.timedelta(days=1))
        self.assertEqual((planned["state"], planned["anchor_at"]), ("ACTIVE", REPLIED.isoformat()))
        self.assertEqual(inactivity_closure.plan(self.database, PROFILE, REPLIED + dt.timedelta(days=28))["state"], "DUE")
        again = REPLIED + dt.timedelta(days=28)
        engagement.close_outreach(self.database, PROFILE, "27 days again", again, source=engagement.INACTIVITY_CLOSURE_SOURCE)
        self.assertEqual(engagement.closure_status(self.database, PROFILE)["closed_at"], again.isoformat())
        self.assertEqual(len(self.reopenings()), 1)   # the first closure and its reopening stay on record


class FollowupLimitTests(unittest.TestCase):
    """Owner R11 b and R12: a reopen never breaks the follow-up limits; inactivity closes 27 days after it."""

    def setUp(self):
        self.database = store()
        self.addCleanup(self.database.close)
        self.identity = engagement.identity_keys(self.database, PROFILE)[0]
        engagement.record_event(self.database, event("initial_sent", INVITED, purpose="INVITE", invitation=True))
        engagement.record_event(self.database, event("accepted", INVITED + dt.timedelta(days=1)))
        for action_id, ordinal in (("follow-1", 1), ("follow-2", 2)):
            payload = json.dumps({"action_id": action_id, "profile": PROFILE, "purpose": "FOLLOWUP", "ordinal": ordinal})
            self.database.execute("INSERT INTO outreach_actions VALUES (?,?,?,?,?,?,?,?)",
                                  (action_id, self.identity, "FOLLOWUP:" + str(ordinal), payload, "h", "PENDING", None, None))
        self.writer = workflow_tasks.enqueue(self.database, "message_writer", self.identity + ":FOLLOWUP:1", "engagement:timing",
                                             [{"source": "s", "observed_at": INVITED.isoformat(), "policy": {"ordinal": 1}}],
                                             INVITED.isoformat(), INVITED.isoformat(), contact_id=self.identity)
        self.database.commit()
        # The first follow-up is due 3 business days after the invitation (Nov 11) and too late 14 days on.
        engagement.close_outreach(self.database, PROFILE, "Owner closed", INVITED + dt.timedelta(days=4), source="explicit-cli")

    def states(self):
        return (dict(self.database.execute("SELECT action_id,state FROM outreach_actions").fetchall()),
                self.database.execute("SELECT status FROM workflow_tasks WHERE task_id=?", (self.writer,)).fetchone()[0])

    def test_a_manual_reopen_months_later_writes_no_follow_up(self):
        reopened = engagement.reopen_conversation(self.database, PROFILE, "Reopened from Networking", dt.datetime(2027, 3, 1, tzinfo=dt.timezone.utc))
        self.assertEqual((reopened["rearmed"]["followup_actions"], reopened["rearmed"]["followup_tasks"]), ([], []))
        self.assertEqual(self.states(), ({"follow-1": "CLOSED", "follow-2": "CLOSED"}, "CANCELLED"))
        later = engagement.next_action(self.database, PROFILE, dt.datetime(2027, 3, 2, tzinfo=dt.timezone.utc))
        self.assertEqual(later["blocker"], engagement.FOLLOWUP_TOO_LATE)   # the original window, not reset

    def test_a_manual_reopen_inside_the_window_keeps_the_original_schedule(self):
        reopened = engagement.reopen_conversation(self.database, PROFILE, "Reopened from Networking", INVITED + dt.timedelta(days=8))
        self.assertEqual((reopened["rearmed"]["followup_actions"], reopened["rearmed"]["followup_tasks"]), (["follow-1"], [self.writer]))
        self.assertEqual(self.states(), ({"follow-1": "PENDING", "follow-2": "CLOSED"}, "QUEUED"))   # not the second one early

    def test_a_reply_after_the_closure_goes_through_the_reply_path_not_follow_ups(self):
        with self.database:
            self.database.execute("UPDATE engagement_closures SET source=?", (engagement.INACTIVITY_CLOSURE_SOURCE,))
        engagement.record_event(self.database, event("inbound", dt.datetime(2027, 3, 1, tzinfo=dt.timezone.utc)))
        self.assertIsNone(engagement.closure_status(self.database, PROFILE))
        self.assertEqual(engagement.stop_state(self.database, PROFILE), "REPLY_REQUIRES_CONTEXT")
        self.assertEqual(self.states(), ({"follow-1": "CLOSED", "follow-2": "CLOSED"}, "CANCELLED"))

    def test_r11_inactivity_closes_again_27_days_after_a_reopen_with_one_read(self):
        reopened_at = INVITED + dt.timedelta(days=8)
        engagement.reopen_conversation(self.database, PROFILE, "Reopened from Networking", reopened_at)
        reads = []

        def refresh(profile, now):   # a complete clean read where acceptance cannot be observed
            reads.append(now)
            return {"state": "COMPLETE", "evidence": "synthetic", "acceptance_observable": False, "events": []}
        config = {"outreach_inactivity_days": 27}
        inactivity_closure.cycle(self.database, config, mock.Mock(), reopened_at + dt.timedelta(days=26), refresh=refresh)
        self.assertEqual((reads, engagement.closure_status(self.database, PROFILE)), ([], None))
        inactivity_closure.cycle(self.database, config, mock.Mock(), reopened_at + dt.timedelta(days=27, hours=1), refresh=refresh)
        self.assertEqual(len(reads), 1)
        self.assertEqual(engagement.closure_status(self.database, PROFILE)["source"], engagement.INACTIVITY_CLOSURE_SOURCE)


def premium_note():
    from tests import test_premium_invites as premium
    return premium.NOTE


class DeferredNoteTests(unittest.TestCase):
    """Owner R13: the note owed after a free-account invitation is accepted (sequence's deferred-note
    FIRST_MESSAGE action) goes back on reopen, and the next round keeps it queued for sending."""

    def setup(self):
        import setup_steps
        import sequence
        from tests import test_premium_invites as premium
        base = premium.NoteAfterAcceptance("test_premium_invite_is_as_today")
        base.addCleanup = self.addCleanup
        base.setUp()
        self.addCleanup(base.db.close)
        engagement.initialize(base.db)
        base.invite_and_confirm()
        base.port.accept(base.alice)
        self.now = engagement.timestamp(setup_steps.now_iso())
        sequence.queue_deferred_notes(base.db, base.port, now=self.now)
        [note] = base.notes_queued()
        return base, sequence, note["action_id"], premium.ALICE

    def state(self, base, note_id):
        return base.db.execute("SELECT state FROM outreach_actions WHERE action_id=?", (note_id,)).fetchone()[0]

    def test_the_due_deferred_note_goes_back_and_a_round_keeps_it_queued(self):
        base, sequence, note_id, profile = self.setup()
        engagement.close_outreach(base.db, profile, "Owner closed", self.now, source="explicit-cli")
        self.assertEqual(self.state(base, note_id), "CLOSED")
        # A full deferred-note round while the conversation is closed (orchestrator runs it every round).
        closed_round = sequence.queue_deferred_notes(base.db, base.port, now=self.now + dt.timedelta(hours=1))["items"][0]
        self.assertEqual((closed_round.get("settled"), self.state(base, note_id)), (None, "CLOSED"))
        reopened = engagement.reopen_conversation(base.db, profile, "Reopened from Networking", self.now + dt.timedelta(hours=2))
        later = self.now + dt.timedelta(hours=3)
        item = sequence.queue_deferred_notes(base.db, base.port, now=later)["items"][0]
        self.assertEqual((item["state"], item.get("settled"), self.state(base, note_id)), ("ALREADY_QUEUED", None, "AWAITING_APPROVAL"))
        planned = engagement.next_action(base.db, profile, later)
        self.assertEqual((planned["state"], planned["purpose"]), ("DUE", "FIRST_MESSAGE"))   # the note, not the follow-up clock
        self.assertEqual(reopened["rearmed"]["first_messages"], [note_id])

    def test_r14_automatic_mode_a_late_reopened_note_waits_on_approvals_and_the_approval_sends_it(self):
        import approvals
        base, sequence, note_id, profile = self.setup()
        self.assertEqual(approvals.mode(base.db), approvals.AUTOMATIC)
        engagement.close_outreach(base.db, profile, "Owner closed", self.now, source="explicit-cli")
        sequence.queue_deferred_notes(base.db, base.port, now=self.now + dt.timedelta(hours=1))
        reopened_at = self.now + dt.timedelta(days=9)   # more than 7 days after the note was written
        engagement.reopen_conversation(base.db, profile, "Reopened from Networking", reopened_at)
        [waiting] = [item for item in approvals.waiting(base.db) if item["action_id"] == note_id]
        self.assertEqual(waiting["message"], premium_note())
        # The sending round never takes a waiting row: nothing is read or sent on its own.
        client = mock.Mock()
        config = {"outreach_actions_enabled": True, "outreach_mode": "guarded", "outreach_allowed_purposes": ["FIRST_MESSAGE"]}
        ran = outreach.cycle(base.db, config, client, reopened_at + dt.timedelta(minutes=5), purpose="FIRST_MESSAGE")
        self.assertEqual(ran["state"], "PROCESSED")
        self.assertEqual((self.state(base, note_id), client.mock_calls), ("AWAITING_APPROVAL", []))
        action = json.loads(base.db.execute("SELECT payload FROM outreach_actions WHERE action_id=?", (note_id,)).fetchone()[0])
        later = reopened_at + dt.timedelta(hours=1)
        self.assertFalse(outreach._fresh(approvals.verified_at(base.db, action), later, 604800))   # stale on its own
        result = approvals.approve(base.db, note_id, shown_payload_hash=waiting["payload_hash"], now=later.isoformat())
        self.assertEqual((result["state"], self.state(base, note_id)), ("APPROVED", "PENDING"))
        # The approval is the fresh check, so the 7-day gate lets it through the normal sending round.
        self.assertTrue(outreach._fresh(approvals.verified_at(base.db, action), later + dt.timedelta(minutes=1), 604800))

    def test_a_note_the_owner_rejected_stays_done(self):
        base, sequence, note_id, profile = self.setup()
        with base.db:
            base.db.execute("UPDATE outreach_actions SET state='CANCELLED_BEFORE_SEND',result=? WHERE action_id=?",
                            (json.dumps({"owner_rejection": 1}), note_id))
        sequence.queue_deferred_notes(base.db, base.port, now=self.now + dt.timedelta(hours=1))
        engagement.close_outreach(base.db, profile, "Owner closed", self.now + dt.timedelta(hours=1), source="explicit-cli")
        reopened = engagement.reopen_conversation(base.db, profile, "x", self.now + dt.timedelta(hours=2))
        self.assertEqual((reopened["rearmed"]["first_messages"], self.state(base, note_id)), ([], "CANCELLED_BEFORE_SEND"))

    def test_not_for_someone_who_opted_out(self):
        base, sequence, note_id, profile = self.setup()
        engagement.record_event(base.db, dict(event("opt_out", self.now), profile=profile))
        engagement.close_outreach(base.db, profile, "Owner closed", self.now, source="explicit-cli")
        self.assertEqual(engagement.reopen_conversation(base.db, profile, "x", self.now), {"state": "OPTED_OUT"})
        self.assertEqual(self.state(base, note_id), "CLOSED")


DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))


@unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class ReopenButtonsTest(unittest.TestCase):
    """Through dashboard.create_app with home=None and SIDEDOOR_HOME set to a temporary profile."""

    def setUp(self):
        from fastapi.testclient import TestClient

        import dashboard
        from tests import test_dashboard_networking as networking
        from tests.test_dashboard_overview import CONFIG, PORT, SECRET, finished_home

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "home"
        shutil.copytree(os.environ["SIDEDOOR_HOME"], self.root)
        finished_home(self.root)
        patch = mock.patch.dict(os.environ, {"SIDEDOOR_HOME": str(self.root)})
        patch.start()
        self.addCleanup(patch.stop)
        self.records = networking.Records()
        self.records.addCleanup = self.addCleanup
        self.records.open_store(self.root)
        self.db = self.records.db
        app = dashboard.create_app(SECRET, PORT, config=CONFIG)
        self.client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        self.client.get("/", params={"t": SECRET})
        self.origin = networking.ORIGIN
        self.url = networking.url

    def page(self, path):
        import setup_steps
        with mock.patch.object(setup_steps, "chrome_path", return_value="/chrome"):
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text[:300])
        return html.unescape(response.text)

    def test_networking_button_reopens_a_closed_contact(self):
        self.records.invited("gale-g", "Hi Gale.", 0)
        engagement.close_outreach(self.db, self.url("gale-g"), "Owner closed", CLOSED, source="explicit-cli")
        self.records.invited("ines-i", "Hi Ines.", 1)
        engagement.close_outreach(self.db, self.url("ines-i"), "27 days", CLOSED, source=engagement.INACTIVITY_CLOSURE_SOURCE)
        page = self.page("/sent")
        self.assertEqual(page.count("Reopen conversation"), 2)
        self.assertIn("Yoursidedoor stopped contacting this person because you closed it. Reopen the conversation to let "
                      "Yoursidedoor manage the conversation again.", page)
        self.assertIn("Yoursidedoor stopped contacting this person due to inactivity. Reopen the conversation to let "
                      "Yoursidedoor manage the conversation again.", page)
        identity = engagement.identity_keys(self.db, self.url("gale-g"))[0]
        answer = self.client.post("/sent/reopen", data={"identity": identity, "back": "/sent"}, headers=self.origin)
        self.assertEqual((answer.status_code, answer.headers["location"]), (303, "/sent?reopened=1"))
        self.assertIsNone(engagement.closure_status(self.db, self.url("gale-g")))
        landed = self.page("/sent?reopened=1")
        self.assertIn("Conversation reopened. Yoursidedoor manages the conversation again from its next round.", landed)
        self.assertEqual(landed.count("Reopen conversation"), 1)
        self.assertEqual(self.db.execute("SELECT trigger,why FROM engagement_reopenings").fetchall()[0][:],
                         (engagement.REOPENED_BY_OWNER, "Reopened from Networking"))

    def test_no_reopen_for_someone_who_opted_out(self):
        self.records.invited("stan-s", "Hi Stan.", 0)
        self.records.event("stan-s", "opt_out", 5, source_id="optout:stan")
        engagement.close_outreach(self.db, self.url("stan-s"), "Owner closed", CLOSED, source="explicit-cli")
        self.assertNotIn("Reopen conversation", self.page("/sent"))
        identity = engagement.identity_keys(self.db, self.url("stan-s"))[0]
        answer = self.client.post("/sent/reopen", data={"identity": identity, "back": "/sent"}, headers=self.origin)
        self.assertEqual(answer.headers["location"], "/sent?reopened=opted-out")
        self.assertIn("This person asked not to be contacted, so the conversation stays closed.", self.page("/sent?reopened=opted-out"))
        self.assertIsNotNone(engagement.closure_status(self.db, self.url("stan-s")))


class FixtureRounds(unittest.TestCase):
    """The real scheduled reply path (manual_reply_execution.Fixture), with the dashboard created through
    dashboard.create_app(home=None) on the same profile; the buttons stamp real time, the rounds run frozen."""

    def setUp(self):
        import contextlib
        import reply_execution
        import synthetic_resume  # noqa: F401 (synthetic designated resume)
        import manual_reply_execution as manual
        self.manual = manual
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(reply_execution, "BACKLOG_CUTOFF", dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc)))
        stack.enter_context(manual.isolated_boundaries())
        self.fixture = stack.enter_context(manual.Fixture())
        self.closed_at = dt.datetime(2026, 9, 17, 15, 0, tzinfo=dt.timezone.utc)   # before the fixture's reply

    def dashboard(self):
        from fastapi.testclient import TestClient
        import dashboard
        from tests.test_dashboard_networking import ORIGIN
        from tests.test_dashboard_overview import CONFIG, PORT, SECRET, finished_home
        shutil.copytree(os.environ["SIDEDOOR_HOME"], self.fixture.root, dirs_exist_ok=True)
        finished_home(self.fixture.root)
        patch = mock.patch.dict(os.environ, {"SIDEDOOR_HOME": str(self.fixture.root)})
        patch.start()
        self.addCleanup(patch.stop)
        client = TestClient(dashboard.create_app(SECRET, PORT, config=CONFIG), base_url=f"http://127.0.0.1:{PORT}",
                            follow_redirects=False)
        client.get("/", params={"t": SECRET})
        self.headers = dict(ORIGIN, **{"hx-request": "true"})
        return client

    def page(self, client):
        import setup_steps
        with mock.patch.object(setup_steps, "chrome_path", return_value="/chrome"):
            response = client.get("/approvals")
        self.assertEqual(response.status_code, 200, response.text[:300])
        return html.unescape(response.text)

    def run_case(self, source, close_after_seed=False, reopen_by_owner=False):
        fixture, profile = self.fixture, self.manual.PROFILE
        if not close_after_seed:
            engagement.close_outreach(fixture.database, profile, "Closed", self.closed_at, source=source)
        fixture.seed()
        if close_after_seed:   # a reply already on record when the closure was read (held before this change)
            engagement.close_outreach(fixture.database, profile, "Closed", self.closed_at, source=source)
        fixture.cycle()
        first = list(fixture.requests)
        if reopen_by_owner:
            engagement.reopen_conversation(fixture.database, profile, "Reopened from Networking", fixture.now)
            fixture.cycle(seconds=1)
        return first, list(fixture.requests)

    def test_inactivity_closure_then_reply_is_answered(self):
        requests, unused = self.run_case(engagement.INACTIVITY_CLOSURE_SOURCE)
        self.assertEqual(len(requests), 1)

    def test_a_reply_held_before_this_change_is_released_by_the_next_round(self):
        requests, unused = self.run_case(engagement.INACTIVITY_CLOSURE_SOURCE, close_after_seed=True)
        self.assertEqual(len(requests), 1)

    def test_owner_closure_holds_until_the_owner_reopens(self):
        before, after = self.run_case("explicit-cli", reopen_by_owner=True)
        self.assertEqual((len(before), len(after)), (0, 1))

    def held_reply_reopened(self, review):
        import approvals
        fixture = self.fixture
        if review:
            with fixture.database:
                approvals.store_mode(fixture.database, approvals.REVIEW, fixture.now.isoformat())
        engagement.close_outreach(fixture.database, self.manual.PROFILE, "Closed", self.closed_at, source="explicit-cli")
        fixture.seed()
        fixture.cycle()
        self.assertEqual((fixture.requests, fixture.actions()), ([], []))
        client = self.dashboard()
        page = self.page(client)
        self.assertIn("Replies waiting on a closed conversation", page)
        self.assertIn(self.manual.TEXT, page)
        self.assertIn("Yoursidedoor stopped contacting this person because you closed it.", page)
        [held] = approvals.closed_replies(fixture.database)
        answer = client.post("/approvals/held-replies/reopen", data={"task_id": held["task_id"]}, headers=self.headers)
        self.assertEqual(answer.status_code, 200)
        self.assertIn(approvals.REOPENED_TEXT, html.unescape(answer.text))
        fixture.cycle(seconds=1)
        return fixture

    def test_r7_a_reply_held_by_an_owner_closure_shows_on_approvals_and_goes_after_reopen(self):
        fixture = self.held_reply_reopened(review=False)
        self.assertEqual(len(fixture.requests), 1)

    def test_r6_review_mode_reaches_approvals_after_a_real_time_reopen(self):
        fixture = self.held_reply_reopened(review=True)
        self.assertEqual([action["state"] for action in fixture.actions()], ["AWAITING_APPROVAL"])

    def test_r9_refused_card_reopen_then_a_round_sends_the_approved_reply(self):
        import approvals
        fixture = self.fixture
        with fixture.database:
            approvals.store_mode(fixture.database, approvals.REVIEW, fixture.now.isoformat())
        fixture.seed()
        fixture.cycle()
        [action] = fixture.actions()
        self.assertEqual(action["state"], "AWAITING_APPROVAL")
        approvals.approve(fixture.database, action["action_id"], shown_payload_hash=action["payload_hash"], now=fixture.now.isoformat())
        engagement.close_outreach(fixture.database, self.manual.PROFILE, "Closed", fixture.now, source="explicit-cli")
        with fixture.database:   # the send gate's refusal, as outreach.cycle records it on an approved message
            fixture.database.execute("UPDATE outreach_actions SET state='BLOCKED',result=? WHERE action_id=?",
                                     (json.dumps(["OUTREACH_CLOSED"]), action["action_id"]))
        client = self.dashboard()
        page = self.page(client)
        self.assertIn("Outreach to this person is closed.", page)
        self.assertIn("Reopen conversation", page)
        answer = client.post("/approvals/refused/reopen", data={"action_id": action["action_id"], "payload_hash": action["payload_hash"]},
                             headers=self.headers)
        self.assertIn(approvals.REOPENED_TEXT, html.unescape(answer.text))
        fixture.cycle(seconds=1)
        self.assertEqual(len(fixture.requests), 1)

    def test_r6_networking_reopen_then_a_review_round_reaches_approvals(self):
        """The confirming review's flow: Networking's button (real time), then a later round. Its BLOCKED
        INSPECTION_INVALID_PROOF came from a profile home without profile.json (REPLY_RESUME_UNAVAILABLE)."""
        import approvals
        fixture = self.fixture
        with fixture.database:
            approvals.store_mode(fixture.database, approvals.REVIEW, fixture.now.isoformat())
        engagement.close_outreach(fixture.database, self.manual.PROFILE, "Closed", self.closed_at, source="explicit")
        fixture.seed()
        fixture.cycle()
        client = self.dashboard()
        identity = engagement.identity_keys(fixture.database, self.manual.PROFILE)[0]
        answer = client.post("/sent/reopen", data={"identity": identity, "back": "/sent"}, headers=self.headers)
        self.assertEqual((answer.status_code, answer.headers["location"]), (303, "/sent?reopened=1"))
        fixture.cycle(seconds=600)
        self.assertEqual([action["state"] for action in fixture.actions()], ["AWAITING_APPROVAL"])

    def test_busy_reopen_says_yoursidedoor(self):
        import approvals
        import dashboard
        client = self.dashboard()
        with mock.patch.object(dashboard, "write_connection", side_effect=sqlite3.OperationalError("database is locked")):
            held = client.post("/approvals/held-replies/reopen", data={"task_id": "x"}, headers=self.headers)
            refused = client.post("/approvals/refused/reopen", data={"action_id": "x", "payload_hash": "y"}, headers=self.headers)
            networking = client.post("/sent/reopen", data={"identity": "x", "back": "/sent"}, headers=self.headers)
        for answer in (held, refused, networking):
            self.assertIn(approvals.REOPEN_BUSY_TEXT, html.unescape(answer.text))

    def test_r8_a_failing_reopen_check_never_stops_the_round(self):
        import sqlite3 as sqlite
        self.fixture.seed()
        with mock.patch.object(engagement, "reopen_after_inbound", side_effect=sqlite.OperationalError("database is locked")):
            self.fixture.cycle()
        self.assertEqual(len(self.fixture.requests), 1)


if __name__ == "__main__":
    unittest.main()
