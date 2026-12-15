"""Outreach follows the application step (owner, 2026-12-14, picks G1 a, G2, G3 a, G4 b; application_gate).

A note drafted before the application step checked its role is not shown on Approvals and never sent,
in either approval mode, until the step has checked the job. Once the step says INELIGIBLE, posting
closed or duplicate, the role's unsent notes are cancelled with the reason and no new note is drafted.
Every other outcome (an access wall abandonment, the user's reject, a submission) keeps outreach. Fakes
only: no provider, no model, no browser.
"""
import profile_home
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import urllib.parse
from unittest.mock import Mock, patch

import application_gate as gate
import applications
import approvals
import engagement
import workflow_tasks
import linkedin_contacts
import outreach
import outreach_agent
import outreach_promotion as promotion
import research_workflow as research
import test_pick_changes as base
import user_profile

DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))
NOW, LATER = base.NOW, base.LATER
PORT, SECRET = 47831, "test-token-value"
ON = {"applications_enabled": True}


class GateFixture(unittest.TestCase):
    """Research finds a role with one contact, drafts a note and queues its job; promotion queues the note."""

    database_path = None

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "resume.txt").write_text("Alex Example\nBuilt reliable APIs\n", encoding="utf-8")
        policy = user_profile.load()
        policy["resume_raw"] = dict(policy["resume_raw"], text_path=str(self.root / "resume.txt"))
        self.home = profile_home.use(self, policy)
        path = self.home / "state" / "orchestrator.sqlite3"   # where the installed app keeps it
        path.parent.mkdir(parents=True, exist_ok=True)
        self.database = sqlite3.connect(path)
        self.addCleanup(self.database.close)
        self.database.row_factory = sqlite3.Row
        research.initialize(self.database)
        applications.initialize(self.database)
        approvals.initialize(self.database)
        outreach.initialize(self.database)
        outreach.initialize_actions(self.database)
        research.seed_history(self.database, {"companies": []}, history_complete=True)
        research.register_claims(self.database, [{"text": "Built reliable APIs", "tags": ["backend"]}],
                                 designated_source_text="Built reliable APIs", source_sha256="a" * 64,
                                 designated_sha256="a" * 64)
        self.keys = {}
        self.database.commit()

    # The helpers of the pick-change tests, on this database.
    find = base.PickChangeTests.find
    queue_notes = base.PickChangeTests.queue_notes
    action = base.PickChangeTests.action
    finder_skips = base.PickChangeTests.finder_skips

    def job(self, company):
        return self.database.execute("SELECT * FROM application_jobs WHERE job_key=?", (self.keys[company],)).fetchone()

    def outcome(self, company, state, code, action="Mock outcome"):
        with self.database:
            self.assertTrue(applications.hold(self.database, self.job(company), code, action, LATER, state))

    def checked(self, company, decision="ELIGIBLE"):
        with self.database:
            applications.event(self.database, self.keys[company], gate.CHECKED_EVENT, {"decision": decision}, LATER)

    def verdict(self, company, config=ON):
        return gate.for_action(self.database, self.action(company)["payload"], config)

    def hold_for_review(self, company):
        """The note was held for Approvals (as an earlier version, or before the gate, held it)."""
        with self.database:
            self.database.execute("UPDATE outreach_actions SET state='AWAITING_APPROVAL' WHERE action_id=?",
                                  (self.action(company)["action_id"],))

    def listed(self):
        return sorted(item["company"] for item in approvals.waiting(self.database))

    def send_cycle(self):
        """The send path; its client fails the test if any note reaches a read, a judge or a send."""
        config = dict(self.outreach_config, **ON)
        self.database.commit()
        return outreach.cycle(self.database, config, Mock(spec=[]), LATER, purpose="INITIAL")


class Decisions(GateFixture):
    """`decide` for each outcome of the application step."""

    def setUp(self):
        super().setUp()
        self.find(["Acme Company"])
        self.queue_notes(["Acme Company"])

    def test_not_yet_checked_waits_and_every_checked_outcome_but_the_three_allows(self):
        self.assertEqual(self.verdict("Acme Company"), (gate.WAIT, gate.WAIT_CODE))
        # With the application step off, no job is ever read: nothing waits (as before).
        self.assertEqual(self.verdict("Acme Company", {"applications_enabled": False}), (gate.ALLOW, None))
        self.assertEqual(self.verdict("Acme Company", dict(ON, scope="monitor_existing_pipeline")), (gate.ALLOW, None))
        self.checked("Acme Company")
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))
        # Held after its check on an unknown submission outcome: checked, outreach goes on (G2/G3 list).
        self.outcome("Acme Company", "BLOCKED", "SUBMISSION_OUTCOME_UNKNOWN")
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))

    def test_final_outcomes(self):
        cases = [("SUBMITTED", "VERIFIED", gate.ALLOW), ("EXHAUSTED", "INSPECTION_INCOMPLETE", gate.ALLOW),
                 ("ABANDONED", applications.APPLICATION_REJECTED, gate.ALLOW),          # G2
                 ("ABANDONED", applications.ACCESS_GIVE_UP_CODE, gate.ALLOW),           # G3 a
                 ("ABANDONED", "ACCESS_WAITED_7_DAYS", gate.ALLOW),                      # G3 a
                 ("ABANDONED", "ABANDONED_BY_YOU", gate.ALLOW),
                 ("INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE", gate.STOP),
                 ("DUPLICATE", "EXISTING_APPLICATION", gate.STOP),
                 ("ABANDONED", "POSTING_CLOSED", gate.STOP),
                 ("ABANDONED", "ACCESS_POSTING_CLOSED", gate.STOP)]
        key = self.keys["Acme Company"]
        for state, code, expected in cases:
            with self.subTest(state=state, code=code):
                with self.database:
                    self.database.execute("UPDATE application_jobs SET state=?,blocker=? WHERE job_key=?", (state, code, key))
                self.assertEqual(self.verdict("Acme Company")[0], expected)
        self.assertEqual(self.verdict("Acme Company"), (gate.STOP, gate.POSTING_CLOSED_CODE))

    def test_a_role_with_no_job_is_not_held_and_a_moved_job_is_followed(self):
        payload = json.loads(self.action("Acme Company")["payload"])
        draft = json.loads(self.database.execute("SELECT payload FROM rw_drafts WHERE identity=?",
                                                 (payload["source"]["identity"],)).fetchone()[0])
        # Not a role the application step received: as before this change.
        self.assertEqual(gate.for_draft(self.database, dict(draft, job_key="other:role", source_url="https://x.test/j/9"), ON),
                         (gate.ALLOW, None))
        # A note that is not from a research draft (a follow-up, a reply) is not about a role.
        self.assertEqual(gate.for_action(self.database, {"purpose": "FOLLOWUP"}, ON), (gate.ALLOW, None))
        # The job was re-recorded under another key: the alias leads to it.
        with self.database:
            self.database.execute("UPDATE application_jobs SET job_key='moved:key',state='INELIGIBLE'")
            self.database.execute("INSERT INTO application_aliases VALUES (?,?,?)",
                                  (self.keys["Acme Company"], "moved:key", "mock re-record"))
        self.assertEqual(self.verdict("Acme Company"), (gate.STOP, gate.INELIGIBLE_CODE))


class ReviewPicks(GateFixture):
    """The owner's picks on the first review (G5 to G9, G13)."""

    def setUp(self):
        super().setUp()
        self.find(["Acme Company", "Carrier Company"])
        self.queue_notes(["Acme Company"])

    def copy_of(self, target, target_state, target_blocker=None):
        """Acme's job is a same-posting copy of Carrier's (G5)."""
        with self.database:
            self.database.execute("UPDATE application_jobs SET state=?,blocker=? WHERE job_key=?",
                                  (target_state, target_blocker, self.keys["Carrier Company"]))
            self.database.execute("UPDATE application_jobs SET state='DUPLICATE',blocker=? WHERE job_key=?",
                                  (gate.SAME_POSTING_BLOCKER, self.keys["Acme Company"]))
            applications.event(self.database, self.keys["Acme Company"], gate.SAME_POSTING_EVENT,
                               {"same_as": self.keys[target]}, LATER)

    def test_g5_a_same_posting_copy_follows_the_job_that_carries_it(self):
        self.copy_of("Carrier Company", "SUBMITTED", "VERIFIED")
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))
        self.copy_of("Carrier Company", "INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE")
        self.assertEqual(self.verdict("Acme Company"), (gate.STOP, gate.INELIGIBLE_CODE))
        self.copy_of("Carrier Company", "QUEUED")
        self.assertEqual(self.verdict("Acme Company"), (gate.WAIT, gate.WAIT_CODE))
        # Two copies naming each other: the cycle guard ends it, as a checked job.
        self.copy_of("Carrier Company", "DUPLICATE", gate.SAME_POSTING_BLOCKER)
        with self.database:
            applications.event(self.database, self.keys["Carrier Company"], gate.SAME_POSTING_EVENT,
                               {"same_as": self.keys["Acme Company"]}, LATER)
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))
        # A duplicate of an application on record before Sidedoor still stops.
        with self.database:
            self.database.execute("UPDATE application_jobs SET blocker='EXISTING_APPLICATION' WHERE job_key=?",
                                  (self.keys["Acme Company"],))
        self.assertEqual(self.verdict("Acme Company"), (gate.STOP, gate.DUPLICATE_CODE))

    def test_g6_a_first_message_after_the_invitation_is_never_stopped(self):
        action = json.loads(self.action("Acme Company")["payload"])
        with self.database:
            engagement._record(self.database, {
                "source": "unipile", "source_id": "mock-invite", "evidence": "mock:sent", "kind": "initial_sent",
                "raw": {}, "profile": action["profile"], "occurred_at": NOW, "observed_at": NOW, "verified": True})
            payload = json.dumps(dict(action, purpose="FIRST_MESSAGE"), sort_keys=True)
            self.database.execute("UPDATE outreach_actions SET payload=?,payload_hash=? WHERE action_id=?",
                                  (payload, outreach_hash(payload), action["action_id"]))
        self.outcome("Acme Company", "INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE")
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))
        self.assertEqual(gate.cancel_stopped(self.database, LATER), [])
        self.assertEqual(self.action("Acme Company")["state"], "PENDING")
        # Promotion's own check lets it through too.
        self.database.commit()
        result = promotion.cycle(self.database, self.outreach_config, LATER)
        self.database.commit()
        self.assertNotIn([gate.INELIGIBLE_CODE], [item["gates"] for item in result["items"]])

    def test_g7_a_job_held_on_an_unresolved_prior_application_counts_as_checked(self):
        self.outcome("Acme Company", "BLOCKED", gate.PRIOR_IDENTITY_BLOCKER)
        self.assertEqual(self.verdict("Acme Company"), (gate.ALLOW, None))

    def test_g8_the_wait_does_not_count_toward_the_content_age(self):
        action = json.loads(self.action("Acme Company")["payload"])
        stated = action["verification"]["verified_at"]
        checked = "2026-09-27T16:00:00+00:00"
        self.assertEqual(gate.content_clock(self.database, action, stated), stated)   # not checked yet
        with self.database:
            applications.event(self.database, self.keys["Acme Company"], gate.CHECKED_EVENT, {"decision": "ELIGIBLE"}, checked)
        self.assertEqual(gate.content_clock(self.database, action, stated), checked)
        later = engagement.timestamp("2026-09-29T16:00:00+00:00")
        self.assertFalse(outreach._fresh(stated, later, 604800))
        self.assertTrue(outreach._fresh(gate.content_clock(self.database, action, stated), later, 604800))

    def test_g14_g15_the_clock_moves_only_for_a_note_that_waited(self):
        action = json.loads(self.action("Acme Company")["payload"])
        stated = action["verification"]["verified_at"]           # day 0
        day6, day7 = "2026-09-23T16:00:00+00:00", engagement.timestamp("2026-09-24T17:00:00+00:00")
        # The review's example: checked on day 0 with no job yet; the job is recorded and checked on day 6.
        with self.database:
            self.database.execute("DELETE FROM application_events WHERE job_key=?", (self.keys["Acme Company"],))
            applications.event(self.database, self.keys["Acme Company"], "DISCOVERED", {}, day6)
            applications.event(self.database, self.keys["Acme Company"], gate.CHECKED_EVENT, {"decision": "ELIGIBLE"}, day6)
        self.assertEqual(gate.content_clock(self.database, action, stated, ON), stated)
        self.assertFalse(outreach._fresh(gate.content_clock(self.database, action, stated, ON), day7, 604800))
        # G15: a job with no outcome event and no saved review does not move the clock.
        with self.database:
            self.database.execute("DELETE FROM application_events WHERE job_key=?", (self.keys["Acme Company"],))
            applications.event(self.database, self.keys["Acme Company"], "DISCOVERED", {}, NOW)
            self.database.execute("UPDATE application_jobs SET state='SUBMITTED',updated_at=? WHERE job_key=?",
                                  (day6, self.keys["Acme Company"]))
        self.assertEqual(gate.content_clock(self.database, action, stated, ON), stated)
        # A note that waited, with applications off: not moved either.
        with self.database:
            applications.event(self.database, self.keys["Acme Company"], gate.CHECKED_EVENT, {"decision": "ELIGIBLE"}, day6)
        self.assertEqual(gate.content_clock(self.database, action, stated, ON), day6)
        self.assertEqual(gate.content_clock(self.database, action, stated, {"applications_enabled": False}), stated)

    def test_g9_a_stop_that_turns_into_allow_lets_writing_go_on(self):
        config = {"outreach_agent": {"enabled": True, "max_items": 7, "compose": True}}

        def prepare():
            with patch.object(outreach_agent, "compose_draft", side_effect=ValueError("MOCK_NOT_WRITTEN")), \
                    patch.object(outreach_agent.Adapter, "inspect", side_effect=AssertionError("no check")):
                return outreach_agent.prepare_drafts(self.root, self.database, config, Mock(spec=["call", "_request"]),
                                                     now=engagement.timestamp(LATER))

        def compose_task():
            return self.database.execute("SELECT status,blocker FROM workflow_tasks WHERE worker=? AND company_id=?",
                                         (outreach_agent.COMPOSE_WORKER, "Acme Company")).fetchall()

        with self.database:
            self.database.execute("DELETE FROM application_jobs WHERE job_key=?", (self.keys["Carrier Company"],))
            self.database.execute("UPDATE outreach_actions SET state='CANCELLED'")
        prepare()
        self.assertEqual(len(compose_task()), 1)
        self.outcome("Acme Company", "ABANDONED", "POSTING_CLOSED", "The posting has closed.")
        prepare()
        self.assertEqual([tuple(row) for row in compose_task()], [("CANCELLED", gate.POSTING_CLOSED_CODE)])
        # Try again reopens the job and its read passes: the writing goes on again.
        with self.database:
            self.database.execute("UPDATE application_jobs SET state='QUEUED',blocker=NULL WHERE job_key=?",
                                  (self.keys["Acme Company"],))
        self.checked("Acme Company")
        prepare()
        self.assertNotEqual(compose_task()[0]["status"], "CANCELLED")
        self.assertIn("REOPENED_AFTER_APPLICATION_STOP", [row[0] for row in self.database.execute(
            "SELECT event FROM workflow_task_events")])

    def test_g13_unipile_invite_pass_and_heyreach_launch_wait_too(self):
        action = json.loads(self.action("Acme Company")["payload"])
        with self.database:
            payload = json.dumps(dict(action, purpose="INVITE", provider="unipile", note=action["message"],
                                      provider_id="mock-provider"), sort_keys=True)
            self.database.execute("UPDATE outreach_actions SET payload=?,payload_hash=? WHERE action_id=?",
                                  (payload, outreach_hash(payload), action["action_id"]))
        config = dict(self.outreach_config, outreach_allowed_purposes=["INVITE"], linkedin_provider="unipile", **ON)
        self.database.commit()
        result = outreach.cycle(self.database, config, Mock(spec=["port"]), LATER, purpose="INVITE")
        self.assertEqual(result["waiting_for_application"], [action["action_id"]])
        self.assertIsNone(self.action("Acme Company")["claimed_at"])
        with self.database:
            self.database.execute("CREATE TABLE IF NOT EXISTS suppressions (identity TEXT PRIMARY KEY, reason TEXT)")
        candidate = {"profile": action["profile"], "recipient": action["recipient"], "campaign_id": "mock-campaign",
                     "preparation_action_id": action["action_id"], "verification": {}}
        launch = lambda: outreach.local_gates(self.database, config, {}, candidate, engagement.timestamp(LATER))
        self.assertIn(gate.WAIT_CODE, launch())
        self.outcome("Acme Company", "INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE")
        self.assertIn(gate.INELIGIBLE_CODE, launch())
        self.checked("Acme Company")


def outreach_hash(payload):
    import hashlib
    return hashlib.sha256(payload.encode()).hexdigest()


class WorkedExamples(GateFixture):
    def test_netbird_drafted_early_waits_then_is_cancelled_when_ruled_ineligible(self):
        self.find(["NetBird Company", "Other Company"])
        self.queue_notes(["NetBird Company", "Other Company"])
        self.hold_for_review("Other Company")
        self.checked("Other Company")
        sent_id = self.action("Other Company")["action_id"]
        # Drafted before the application step read the posting: not on Approvals, not sent, in either mode.
        self.assertEqual(self.verdict("NetBird Company"), (gate.WAIT, gate.WAIT_CODE))
        self.assertEqual(self.listed(), ["Other Company"])
        for mode in (approvals.AUTOMATIC, approvals.REVIEW):
            with self.database:
                approvals.store_mode(self.database, mode)
            result = self.send_cycle()
            self.assertEqual(result["waiting_for_application"], [self.action("NetBird Company")["action_id"]])
            self.assertEqual(self.action("NetBird Company")["state"], "PENDING", mode)
            self.assertIsNone(self.action("NetBird Company")["claimed_at"])
        self.hold_for_review("NetBird Company")     # held by an earlier version: still not listed
        self.assertEqual(self.listed(), ["Other Company"])
        # The application read judges it INELIGIBLE (hybrid in Berlin).
        self.outcome("NetBird Company", "INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE", "Hybrid in Berlin")
        self.assertEqual(self.listed(), ["Other Company"])
        self.send_cycle()
        action = self.action("NetBird Company")
        self.assertEqual(action["state"], "CANCELLED")
        record = json.loads(action["result"])
        self.assertEqual((record["promotion_hold"], record["application_step"]["reason"],
                          record["application_step"]["job_state"], record["application_step"]["previous_state"]),
                         ([gate.INELIGIBLE_CODE], gate.INELIGIBLE_CODE, "INELIGIBLE", "AWAITING_APPROVAL"))
        event = self.database.execute("SELECT detail FROM application_events WHERE job_key=? AND event=?",
                                      (self.keys["NetBird Company"], gate.STOPPED_EVENT)).fetchone()
        self.assertEqual(json.loads(event[0]), {"outcome_code": gate.INELIGIBLE_CODE,
                                                "cancelled_actions": [action["action_id"]]})
        self.assertEqual(self.action("Other Company")["action_id"], sent_id)
        self.assertEqual(self.action("Other Company")["state"], "AWAITING_APPROVAL")
        # Promotion does not queue it again; the contact finder and later research draft nobody for it.
        self.database.commit()
        result = promotion.cycle(self.database, self.outreach_config, LATER)
        self.database.commit()
        gates = {item["identity"]: item["gates"] for item in result["items"]}
        self.assertEqual(gates[research.canonical(self.database, "contact", base.profile_url("NetBird Company"))],
                         [gate.INELIGIBLE_CODE])
        self.assertEqual(self.action("NetBird Company")["state"], "CANCELLED")
        self.assertEqual(self.finder_skips()["NetBird Company"], "NO_DRAFT_CAPABLE_OPPORTUNITY")
        self.assertEqual(self.finder_skips()["Other Company"], "RESEARCH_DRAFTED_A_CONTACT")
        next_day = "2026-09-18T16:00:00+00:00"
        research.plan_research(self.database, "plan-2", ["NetBird Company"], now=next_day)
        output = research.process_research(self.database, {
            "research_status": "COMPLETE", "summary": "Mock again", "blockers": [], "drafts": [],
            "opportunities": [base.found_role("NetBird Company")]}, plan_id="plan-2", now=next_day)
        self.assertEqual(output["drafts"], [])
        self.assertEqual(output["action_blockers"], ["NetBird Company / Mock NetBird: " + gate.INELIGIBLE_CODE])

    def test_no_note_is_written_or_checked_for_a_stopped_role(self):
        self.find(["NetBird Company", "Other Company"])
        self.outcome("NetBird Company", "ABANDONED", "POSTING_CLOSED", "The posting has closed.")
        composed = []

        def compose_step(root, database, config, row, execute, now):
            composed.append(json.loads(row["payload"])["company"])
            return {"attempted": True, "state": "RETRY_WAIT"}

        config = {"outreach_agent": {"enabled": True, "max_items": 7, "compose": True}}
        with patch.object(outreach_agent, "_compose_step", compose_step), \
                patch.object(outreach_agent.Adapter, "inspect", side_effect=AssertionError("no check")):
            result = outreach_agent.prepare_drafts(self.root, self.database, config, Mock(spec=["call", "_request"]),
                                                   now=LATER)
        # A role not checked yet is still written early (G1 a); the stopped one is not.
        self.assertEqual(composed, ["Other Company"])
        stopped = [item for item in result["items"] if item["state"] == "APPLICATION_STOPPED"]
        self.assertEqual([item["reason"] for item in stopped], [gate.POSTING_CLOSED_CODE])

    def test_porter_access_wall_abandonment_and_owner_reject_keep_outreach(self):
        self.find(["Porter Company", "Rejected Company", "Duplicate Company"])
        self.queue_notes(["Porter Company", "Rejected Company", "Duplicate Company"])
        for company in ("Porter Company", "Rejected Company", "Duplicate Company"):
            self.hold_for_review(company)
        self.assertEqual(self.listed(), [])
        self.outcome("Porter Company", "ABANDONED", applications.ACCESS_GIVE_UP_CODE)        # G3 a
        self.outcome("Rejected Company", "ABANDONED", applications.APPLICATION_REJECTED)     # G2
        self.outcome("Duplicate Company", "DUPLICATE", "EXISTING_APPLICATION")
        self.assertEqual(self.listed(), ["Porter Company", "Rejected Company"])
        self.send_cycle()
        self.assertEqual(self.action("Porter Company")["state"], "AWAITING_APPROVAL")
        self.assertEqual(self.action("Rejected Company")["state"], "AWAITING_APPROVAL")
        self.assertEqual(self.action("Duplicate Company")["state"], "CANCELLED")

    def test_a_note_already_sent_is_never_touched(self):
        self.find(["Sent Company"])
        self.queue_notes(["Sent Company"])
        with self.database:
            self.database.execute("UPDATE outreach_actions SET state='SENT',claimed_at=?", (NOW,))
        before = tuple(self.action("Sent Company"))
        self.outcome("Sent Company", "INELIGIBLE", "OUTSIDE_CONFIRMED_SCOPE")
        self.assertEqual(gate.cancel_stopped(self.database, LATER), [])
        self.assertEqual(tuple(self.action("Sent Company")), before)


@unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class ApprovalsPageInTheApp(GateFixture):
    """The Approvals page as the installed app serves it: create_app with its defaults (home=None, the
    config it loads itself) and SIDEDOOR_HOME pointing at this profile."""

    def page(self, path="/approvals"):
        from fastapi.testclient import TestClient
        import dashboard
        self.assertEqual(Path(os.environ[user_profile.HOME_VARIABLE]), self.home)
        app = dashboard.create_app(SECRET, PORT, browser=Mock(is_open=lambda: False), relay_url="https://relay.test")
        client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        client.get("/", params={"t": SECRET})
        response = client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.text

    def test_a_note_shows_only_once_the_application_step_checked_its_role(self):
        self.find(["Waiting Company"])
        self.queue_notes(["Waiting Company"])
        self.hold_for_review("Waiting Company")
        self.database.commit()
        action_id = self.action("Waiting Company")["action_id"]
        self.assertNotIn(action_id, self.page())
        self.checked("Waiting Company")
        self.assertIn(action_id, self.page())

    def test_the_applications_timeline_says_why_outreach_stopped(self):
        self.find(["Closed Company"])
        self.queue_notes(["Closed Company"])
        self.outcome("Closed Company", "ABANDONED", "POSTING_CLOSED", "The posting has closed.")
        self.assertEqual(len(gate.cancel_stopped(self.database, LATER)), 1)
        self.database.commit()
        self.assertIn("Outreach for this role stopped: posting closed",
                      self.page("/applications?job=" + urllib.parse.quote(self.keys["Closed Company"])))


if __name__ == "__main__":
    unittest.main()
