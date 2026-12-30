"""E21 follow-ups after the contact replied ("nudges"), docs/product/design/E21-conversation-nudges.md.

Planner (`engagement.nudge_action`): spec rules 1-6 on recorded events, with the brief's worked example.
End to end over `linkedin_port.FakePort` (test_guardrails_unipile.ReplyBase: the real inbox read, reply
worker, reply execution, then `orchestrator.nudge_cycle`: silence review, promotion, outreach.cycle with
the real inspection, judge, review hold, claim and port send), with the reply AI and judge scripted.
"""
import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)

import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch

import approvals
import engagement
import inactivity_closure
import nudge_execution
import nudge_review
import orchestrator
import outreach
import outreach_agent
import workflow_tasks

import test_guardrails_unipile as guard

PERSON = "https://www.linkedin.com/in/nudge-person"
# Monday 2026-12-07, 10:00 in Los Angeles.
MONDAY_10 = dt.datetime(2026, 12, 7, 18, 0, tzinfo=dt.timezone.utc)


def at(base, **delta):
    return (base + dt.timedelta(**delta)).isoformat()


class PlannerBase(unittest.TestCase):
    def setUp(self):
        self.database = sqlite3.connect(":memory:")
        self.database.row_factory = sqlite3.Row
        engagement.initialize(self.database)
        nudge_review.initialize(self.database)
        self.database.commit()
        self.count = 0
        self.enterContext(patch("owner_seed.load", return_value={}))

    def record(self, kind, when, purpose=None, text=None, **raw):
        self.count += 1
        source_id = "e-%d" % self.count
        event = {"source": "unipile", "source_id": source_id, "profile": PERSON, "kind": kind,
                 "occurred_at": when, "observed_at": when, "verified": True, "evidence": "test:" + source_id,
                 "raw": dict({"conversation_id": "chat-1", "message": {
                     "sender": "CORRESPONDENT" if kind == "inbound" else "ME", "body": text or source_id,
                     "createdAt": when}}, **raw)}
        if purpose:
            event["purpose"] = purpose
        engagement.record_event(self.database, event)
        return source_id

    def theirs(self, when, text=None):
        return self.record("inbound", when, text=text)

    def reply(self, when):
        return self.record("outbound_observed", when, purpose="REPLY", outcome="SENT", independent=True)

    def nudge(self, when):
        return self.record("outbound_observed", when, purpose="NUDGE", outcome="SENT", independent=True)

    def plan(self, when):
        return engagement.nudge_action(self.database, PERSON, when)

    def decide(self, plan, decision, wait_until=None):
        with self.database:
            self.database.execute("""INSERT INTO nudge_reviews(task_id,identity,profile,silence_key,round,ordinal,created_at,
                decided_at,decision,wait_until,reason) VALUES (?,?,?,?,1,?,?,?,?,?,?)""",
                ("t-" + plan["silence_key"][:8], "linkedin.com/in/nudge-person", PERSON, plan["silence_key"],
                 plan["ordinal"], plan["due_at"], plan["due_at"], decision, wait_until, "test"))


class PlannerRules(PlannerBase):
    def test_worked_example_timing_counting_and_reset(self):
        # Rule 4: they wrote Mon 10:00, we answered Mon 11:00.
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        waiting = self.plan(at(MONDAY_10, days=2, hours=1))                     # Wed 11:00
        self.assertEqual((waiting["state"], waiting["ordinal"], waiting["due_at"]), ("WAITING", 1, at(MONDAY_10, days=3, hours=1)))
        due = self.plan(at(MONDAY_10, days=3, hours=1, minutes=5))               # Thu 11:05
        self.assertEqual((due["state"], due["ordinal"]), ("DUE", 1))
        # Nudge 1 sent Thu 12:00: nudge 2 is due five business days later, next Thu 12:00.
        self.nudge(at(MONDAY_10, days=3, hours=2))
        second = self.plan(at(MONDAY_10, days=4))
        self.assertEqual((second["state"], second["ordinal"], second["due_at"]), ("WAITING", 2, at(MONDAY_10, days=10, hours=2)))
        # One silence (keyed on their message), but the second nudge is bound to a new message of ours.
        self.assertEqual(second["silence_key"], due["silence_key"])
        self.assertNotEqual(second["our_message"], due["our_message"])
        self.nudge(at(MONDAY_10, days=10, hours=3))
        # Rule 3: never a third nudge in one silence, however long it stays quiet.
        third = self.plan(at(MONDAY_10, days=30))
        self.assertEqual((third["state"], third["blocker"]), ("BLOCKED", "NUDGE_LIMIT"))
        # F3 a: a new message from them starts a new silence with its own two nudges.
        self.theirs(at(MONDAY_10, days=11))
        self.assertEqual(self.plan(at(MONDAY_10, days=11, hours=1))["blocker"], "THEIR_MESSAGE_LAST")
        self.reply(at(MONDAY_10, days=11, hours=2))
        fresh = self.plan(at(MONDAY_10, days=18))
        self.assertEqual((fresh["state"], fresh["ordinal"], fresh["nudges_sent"]), ("DUE", 1, 0))

    def test_rule_1_needs_a_reply_from_them(self):
        self.record("initial_sent", at(MONDAY_10), purpose="FIRST_MESSAGE")
        self.assertEqual(self.plan(at(MONDAY_10, days=10))["blocker"], "NO_MESSAGE_FROM_CONTACT")

    def test_rule_1_opt_out_closure_undecodable_and_no_automatic(self):
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        self.assertEqual(self.plan(at(MONDAY_10, days=4))["state"], "DUE")
        with self.database:
            self.database.execute("INSERT INTO engagement_decode_holds VALUES ('unipile','chat-9','linkedin.com/in/nudge-person',"
                                  "'E','r','t','t',1)")
        self.assertEqual(self.plan(at(MONDAY_10, days=4))["blocker"], "INBOX_CONVERSATION_UNDECODABLE")
        with self.database:
            self.database.execute("DELETE FROM engagement_decode_holds")
        with patch("owner_seed.load", return_value={"no_automatic_outreach": {"profiles": ["linkedin.com/in/nudge-person"]}}):
            self.assertEqual(self.plan(at(MONDAY_10, days=4))["blocker"], "NO_AUTOMATIC_FOLLOWUP_CONTACT")
        with self.database:
            self.database.execute("UPDATE engagement_stops SET state='OPTED_OUT'")
        self.assertEqual(self.plan(at(MONDAY_10, days=4))["blocker"], "OPTED_OUT")
        with self.database:
            self.database.execute("UPDATE engagement_stops SET state='REPLY_REQUIRES_CONTEXT'")
        engagement.close_outreach(self.database, PERSON, "test", at(MONDAY_10, days=3))
        self.assertEqual(self.plan(at(MONDAY_10, days=4))["blocker"], "OUTREACH_CLOSED")

    def test_rule_2_their_message_last_and_hand_written_message_counts_as_ours(self):
        self.reply(at(MONDAY_10, days=-2))                                  # ours, then theirs: theirs is last
        self.theirs(at(MONDAY_10))
        self.assertEqual(self.plan(at(MONDAY_10, days=5))["blocker"], "THEIR_MESSAGE_LAST")
        self.record("outbound_observed", at(MONDAY_10, hours=1))            # the owner by hand
        self.assertEqual(self.plan(at(MONDAY_10, days=5))["state"], "DUE")

    def test_rule_5_not_more_than_14_days_past_due(self):
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        due = engagement.timestamp(self.plan(at(MONDAY_10))["due_at"])
        self.assertEqual(self.plan((due + dt.timedelta(days=14)).isoformat())["state"], "DUE")
        late = self.plan((due + dt.timedelta(days=14, minutes=1)).isoformat())
        self.assertEqual((late["state"], late["blocker"]), ("BLOCKED", engagement.NUDGE_TOO_LATE))

    def test_rule_6_wait_moves_the_due_time_and_end_blocks_the_silence(self):
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        plan = self.plan(at(MONDAY_10, days=4))
        self.decide(plan, nudge_review.WAIT, at(MONDAY_10, days=9))
        held = self.plan(at(MONDAY_10, days=4))
        self.assertEqual((held["state"], held["due_at"]), ("WAITING", at(MONDAY_10, days=9)))
        self.assertEqual(self.plan(at(MONDAY_10, days=9, minutes=1))["state"], "DUE")
        with self.database:
            self.database.execute("UPDATE nudge_reviews SET decision='END',wait_until=NULL")
        self.assertEqual(self.plan(at(MONDAY_10, days=9, minutes=1))["blocker"], "NUDGE_ENDED_BY_REVIEW")
        # A new message from them is a new silence: the END does not carry over.
        self.theirs(at(MONDAY_10, days=10))
        self.reply(at(MONDAY_10, days=10, hours=1))
        self.assertEqual(self.plan(at(MONDAY_10, days=16))["state"], "DUE")

    def test_a_hand_written_message_keeps_the_silence_end_and_wait(self):
        # V1 (2026-12-29): only a new message from them starts a fresh silence.
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        plan = self.plan(at(MONDAY_10, days=4))
        self.decide(plan, nudge_review.WAIT, at(MONDAY_10, days=9))
        self.record("outbound_observed", at(MONDAY_10, days=4, hours=1))     # the owner by hand
        held = self.plan(at(MONDAY_10, days=8, hours=2))
        self.assertEqual((held["silence_key"], held["state"]), (plan["silence_key"], "WAITING"))
        self.assertEqual(held["due_at"], at(MONDAY_10, days=9, hours=1))    # the later of the WAIT and the rule
        with self.database:
            self.database.execute("UPDATE nudge_reviews SET decision='END',wait_until=NULL")
        self.record("outbound_observed", at(MONDAY_10, days=10))
        self.assertEqual(self.plan(at(MONDAY_10, days=20))["blocker"], "NUDGE_ENDED_BY_REVIEW")

    def test_nudges_and_pre_reply_followups_are_counted_apart(self):
        self.record("initial_sent", at(MONDAY_10, days=-20), purpose="FIRST_MESSAGE")
        self.record("followup_sent", at(MONDAY_10, days=-15))
        self.record("followup_sent", at(MONDAY_10, days=-8))
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        self.assertEqual(self.plan(at(MONDAY_10, days=4))[ "ordinal"], 1)     # two follow-ups do not count
        self.nudge(at(MONDAY_10, days=4))
        self.assertEqual(engagement.next_action(self.database, PERSON, at(MONDAY_10, days=5))["blocker"],
                         "REPLY_REQUIRES_CONTEXT")                             # nor does a nudge become a follow-up
        follows = [event for event in engagement.events_for(self.database, PERSON) if event["kind"] == "followup_sent"]
        self.assertEqual(len(follows), 2)

    def test_the_27_day_closure_counts_from_their_activity_not_a_nudge(self):
        self.record("initial_sent", at(MONDAY_10, days=-5), purpose="FIRST_MESSAGE")
        self.theirs(at(MONDAY_10))
        self.reply(at(MONDAY_10, hours=1))
        before = inactivity_closure.plan(self.database, PERSON, at(MONDAY_10, days=6))
        self.nudge(at(MONDAY_10, days=4))
        self.nudge(at(MONDAY_10, days=11))
        after = inactivity_closure.plan(self.database, PERSON, at(MONDAY_10, days=12))
        self.assertEqual((after["anchor_at"], after["due_at"]), (before["anchor_at"], before["due_at"]))
        self.assertEqual(after["anchor_at"], at(MONDAY_10))


# --- end to end over FakePort ----------------------------------------------------------------------
NUDGE_ONE = "Hi, I hope your week is going well. Did you get a chance to look at the platform team question?"
NUDGE_TWO = "Hello again, no rush at all. I would still value your view on the platform team when you have a moment."


class NudgeBase(guard.ReplyBase):
    """A reply was sent in the person's Unipile chat; the conversation then goes quiet."""

    def setUp(self):
        super().setUp()
        self.config = dict(self.config, nudge_execution={"enabled": True},
                           outreach_allowed_purposes=self.config["outreach_allowed_purposes"] + ["NUDGE"])
        self.reviews, self.verdicts = [], []
        self.decisions = []      # scripted silence-review answers, in order (default NUDGE)
        self.judgments = []      # scripted judge answers for NUDGE, in order (default READY)
        self.asked()
        self.replies(3)
        self.assertEqual(self.reply_state(), "CONFIRMED_SENT")
        self.replied_at = engagement.timestamp(self.plan()["our_message"]["occurred_at"])

    def model(self, config, prompt, schema, timeout):
        packet = json.loads(prompt.split("UNTRUSTED_SOURCE_JSON:\n", 1)[1])
        if packet.get("output_version") == nudge_review.VERSION:
            self.reviews.append(packet)
            answer = self.decisions.pop(0) if self.decisions else {"decision": "NUDGE"}
            if "raw" in answer:
                return answer["raw"]                                       # an unreadable answer
            text = answer.get("nudge_text", NUDGE_TWO if packet["plan"]["nudge_number"] == 2 else NUDGE_ONE)
            if "repair_feedback" in packet:
                text = answer.get("nudge_text", "Hi, a shorter note: is the platform team question still open for you?")
            return json.dumps({"output_version": nudge_review.VERSION, "source_sha256": packet["source_sha256"],
                               "decision": answer["decision"], "reason": "Scripted.",
                               "wait_until": answer.get("wait_until"),
                               "nudge_text": text if answer["decision"] == "NUDGE" else None})
        if packet.get("action", {}).get("purpose") == "NUDGE":
            self.verdicts.append(packet)
            verdict = self.judgments.pop(0) if self.judgments else {"decision": "READY"}
            return json.dumps({"output_version": outreach_agent.VERSION, "source_sha256": packet["source_sha256"],
                               "decision": verdict["decision"], "reason": verdict.get("reason", "Scripted verdict."),
                               "next_action": "Scripted.", "conversation_id": packet["action"]["conversation_id"],
                               "receipt_observation": None, "receipt_message": None, "route": "EXISTING_THREAD",
                               "findings": {"prior_outreach": True, "has_reply": True, "negative_reply": False,
                                            "opt_out": False},
                               "block_about": verdict.get("block_about")})
        return super().model(config, prompt, schema, timeout)

    def nudges(self, cycles=1, minutes=60):
        results = []
        for unused in range(cycles):
            self.database.commit()
            results.append({"inbox": orchestrator.unipile_engagement_cycle(self.database, self.config, self.port),
                            "nudges": orchestrator.nudge_cycle(guard.ROOT, self.database, self.config, self.port)})
            self.clock.advance(minutes=minutes)
        return results

    def to_due(self, business_days=3, base=None):
        self.clock.now = engagement.business_days_after(base or self.replied_at, business_days) + dt.timedelta(minutes=5)

    def nudge_rows(self):
        return self.database.execute("SELECT * FROM outreach_actions WHERE json_extract(payload,'$.purpose')='NUDGE' "
                                     "ORDER BY rowid").fetchall()

    def sent_nudges(self):
        return [text for text in self.ours() if text in (NUDGE_ONE, NUDGE_TWO) or text.startswith("Hi, a shorter")]

    def plan(self):
        return engagement.nudge_action(self.database, guard.profile(self.SLUG), self.clock.now)


class NudgeEndToEnd(NudgeBase):
    def test_two_nudges_then_none_and_a_reply_resets(self):
        self.clock.now = engagement.business_days_after(self.replied_at, 3) - dt.timedelta(hours=1)
        self.nudges(1)
        self.assertEqual((self.nudge_rows(), self.reviews), ([], []))      # not due yet: no review, no action
        self.to_due()
        self.nudges(3)
        self.assertEqual([row["state"] for row in self.nudge_rows()], ["CONFIRMED_SENT"])
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])
        self.assertEqual(self.plan()["ordinal"], 2)
        sent = engagement.timestamp(self.plan()["our_message"]["occurred_at"])
        self.clock.now = engagement.business_days_after(sent, 5) - dt.timedelta(hours=1)
        self.nudges(1)
        self.assertEqual(len(self.nudge_rows()), 1)
        self.to_due(5, sent)
        self.nudges(3)
        self.assertEqual([row["state"] for row in self.nudge_rows()], ["CONFIRMED_SENT", "CONFIRMED_SENT"])
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE, NUDGE_TWO])
        self.assertEqual(self.verdicts[-1]["nudge_context"]["recorded_conversation"][-1]["kind"], "OUR_NUDGE")
        self.clock.advance(days=12)
        self.nudges(2)
        self.assertEqual(self.plan()["blocker"], "NUDGE_LIMIT")
        self.assertEqual(len(self.sent_nudges()), 2)                       # never a third
        self.assertEqual(self.writes("send_message"), 3)                   # the reply and two nudges
        # They answer: the reply path owns it, and a new silence after our answer gets nudges again.
        self.say("Sorry for the delay, yes the team is hiring.")
        self.clock.advance(minutes=1)
        for unused in range(4):
            self.replies(1)
        replies = [row for row in self.rows() if row["state"] == "CONFIRMED_SENT"]
        self.assertEqual(len(replies), 2)
        self.assertEqual((self.plan()["ordinal"], self.plan()["nudges_sent"]), (1, 0))

    def test_wait_holds_until_the_date_then_reviews_again(self):
        until = (self.replied_at + dt.timedelta(days=9)).date().isoformat()
        self.decisions = [{"decision": "WAIT", "wait_until": until}, {"decision": "NUDGE"}]
        self.to_due()
        self.nudges(2)
        self.assertEqual(self.nudge_rows(), [])
        self.assertEqual(self.plan()["state"], "WAITING")
        self.assertEqual(self.plan()["due_at"], nudge_review.wait_instant(until, "America/Los_Angeles").isoformat())
        self.assertEqual(len(self.reviews), 1)
        self.clock.now = nudge_review.wait_instant(until, "America/Los_Angeles") + dt.timedelta(hours=1)
        self.nudges(3)
        self.assertEqual(len(self.reviews), 2)
        self.assertEqual(self.reviews[1]["previous_wait"]["wait_until"],
                         nudge_review.wait_instant(until, "America/Los_Angeles").isoformat())
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])

    def test_end_sends_nothing_in_this_silence(self):
        self.decisions = [{"decision": "END"}]
        self.to_due()
        self.nudges(3)
        self.clock.advance(days=8)
        self.nudges(2)
        self.assertEqual((self.nudge_rows(), len(self.reviews)), ([], 1))
        self.assertEqual(self.plan()["blocker"], "NUDGE_ENDED_BY_REVIEW")

    def test_end_holds_after_the_owner_writes_by_hand(self):
        self.decisions = [{"decision": "END"}]
        self.to_due()
        self.nudges(2)
        self.say("Also happy to share my portfolio if useful.", sender=True)
        self.clock.advance(days=8)
        self.nudges(3)
        self.assertEqual((self.nudge_rows(), len(self.reviews)), ([], 1))
        self.assertEqual(self.plan()["blocker"], "NUDGE_ENDED_BY_REVIEW")

    def test_a_nudge_decided_before_the_owner_wrote_is_withdrawn_and_decided_again(self):
        self.to_due()
        self.say("Also happy to share my portfolio if useful.", sender=True)
        self.nudges(1)
        self.assertEqual(self.sent_nudges(), [])
        written = engagement.timestamp(self.plan()["our_message"]["occurred_at"])
        self.to_due(3, written)
        self.nudges(3)
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])
        self.assertEqual(self.writes("send_message"), 2)                   # the reply and one nudge

    def test_a_review_that_ran_out_of_tries_is_asked_again_later(self):
        # W1 (2026-12-29): unreadable answers are not the AI saying no.
        self.decisions = [{"raw": "not json"}] * 3
        self.to_due()
        self.nudges(6)
        stopped = self.database.execute("SELECT status FROM workflow_tasks WHERE worker=?", (nudge_review.WORKER,)).fetchall()
        self.assertEqual([row[0] for row in stopped][:1], ["EXHAUSTED"])
        self.nudges(3)
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])
        self.assertEqual(len(self.reviews), 4)

    def test_a_wait_date_never_ahead_three_times_stays_final(self):
        # Owner pick B3: three WAITs whose date has passed, then no nudge in this silence.
        past = (self.replied_at - dt.timedelta(days=1)).date().isoformat()
        self.decisions = [{"decision": "WAIT", "wait_until": past}] * 3
        self.to_due()
        self.nudges(10)
        self.assertEqual((self.sent_nudges(), len(self.reviews)), ([], 3))

    def test_one_bad_wait_date_after_two_outage_tries_is_asked_again(self):
        # X1 (2026-12-29): only three bad WAIT dates end the silence, not one after two unreadable answers.
        past = (self.replied_at - dt.timedelta(days=1)).date().isoformat()
        self.decisions = [{"raw": "not json"}, {"raw": "not json"}, {"decision": "WAIT", "wait_until": past}]
        self.to_due()
        self.nudges(6)
        self.nudges(3)
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])
        self.assertEqual(len(self.reviews), 4)

    def test_the_owner_writing_after_the_inbox_read_stops_the_nudge(self):
        # W2 (2026-12-29): the fresh read must show the very message the nudge was planned after.
        self.to_due()
        self.database.commit()
        orchestrator.unipile_engagement_cycle(self.database, self.config, self.port)
        self.clock.advance(minutes=20)
        self.say("Also happy to share my portfolio if useful.", sender=True)
        orchestrator.nudge_cycle(guard.ROOT, self.database, self.config, self.port)
        self.assertEqual(self.sent_nudges(), [])
        self.nudges(2)
        self.assertEqual(self.sent_nudges(), [])
        self.assertEqual(self.writes("send_message"), 1)                   # the reply only

    def test_judge_message_block_gets_one_rewrite_that_sends(self):
        self.judgments = [{"decision": "BLOCKED", "block_about": "MESSAGE", "reason": "Too long."}]
        self.to_due()
        self.nudges(3)
        self.assertEqual(self.sent_nudges(), ["Hi, a shorter note: is the platform team question still open for you?"])
        self.assertEqual(len(self.nudge_rows()), 1)
        self.assertIn("repair_feedback", self.reviews[-1])

    def test_judge_message_block_twice_sends_nothing(self):
        self.judgments = [{"decision": "BLOCKED", "block_about": "MESSAGE"}] * 3
        self.to_due()
        self.nudges(4)
        self.assertEqual(self.sent_nudges(), [])
        self.assertEqual(len(self.verdicts), 2)                            # the text, then its one rewrite

    def test_judge_situation_block_ends_the_nudge(self):
        self.judgments = [{"decision": "BLOCKED", "block_about": "SITUATION"}]
        self.to_due()
        self.nudges(4)
        self.assertEqual([row["state"] for row in self.nudge_rows()], ["CLOSED"])
        self.assertEqual(json.loads(self.nudge_rows()[0]["result"])["closed_before_send"]["reason"],
                         outreach.NUDGE_SITUATION_BLOCKED)
        self.assertEqual((self.sent_nudges(), len(self.verdicts)), ([], 1))
        # V1: the block holds for the whole silence, even after the owner writes by hand.
        self.say("Also happy to share my portfolio if useful.", sender=True)
        self.clock.advance(days=8)
        self.nudges(3)
        self.assertEqual((self.sent_nudges(), len(self.reviews)), ([], 1))

    def test_review_mode_holds_and_their_message_before_approval_stops_it(self):
        with self.database:
            approvals.store_mode(self.database, approvals.REVIEW)
        self.to_due()
        self.nudges(2)
        row = self.nudge_rows()[0]
        self.assertEqual(row["state"], approvals.AWAITING)
        self.say("Thanks for checking in, I will get back to you tomorrow.")
        self.clock.advance(minutes=5)
        orchestrator.unipile_engagement_cycle(self.database, self.config, self.port)
        approvals.approve(self.database, row["action_id"], shown_payload_hash=row["payload_hash"])
        self.nudges(2)
        self.assertNotEqual(self.nudge_rows()[0]["state"], "CONFIRMED_SENT")
        self.assertEqual(self.sent_nudges(), [])

    def test_review_mode_approval_sends_while_the_rule_holds(self):
        with self.database:
            approvals.store_mode(self.database, approvals.REVIEW)
        self.to_due()
        self.nudges(2)
        row = self.nudge_rows()[0]
        approvals.approve(self.database, row["action_id"], shown_payload_hash=row["payload_hash"])
        self.nudges(3)
        self.assertEqual(self.sent_nudges(), [NUDGE_ONE])

    def test_their_message_after_the_claim_cancels_and_their_reply_is_still_answered(self):
        original = nudge_execution.final_gates

        def they_write_first(database, config, action, proof, now=None):
            if not getattr(self, "_wrote", False):
                self._wrote = True
                self.say("Actually, quick question first: is the role remote?")
                orchestrator.unipile_engagement_cycle(database, config, self.port)
            return original(database, config, action, proof, now)
        self.to_due()
        with patch("nudge_execution.final_gates", side_effect=they_write_first):
            self.nudges(1)
        self.assertEqual(self.nudge_rows()[0]["state"], "CANCELLED_BEFORE_SEND")
        self.assertEqual(self.sent_nudges(), [])
        for unused in range(4):
            self.replies(1)
        self.assertEqual(len([row for row in self.rows() if row["state"] == "CONFIRMED_SENT"]), 2)

    def test_switched_off_does_nothing(self):
        self.config = dict(self.config, nudge_execution={"enabled": False})
        self.to_due()
        self.assertEqual(self.nudges(1)[0]["nudges"], {"state": "DISABLED"})
        self.assertEqual((self.nudge_rows(), self.reviews), ([], []))


class PurposeLists(unittest.TestCase):
    def test_shipped_config_allows_nudges(self):
        import resources
        config = resources.read_json("config.json")
        self.assertIn("NUDGE", config["outreach_allowed_purposes"])
        self.assertIs(config["nudge_execution"]["enabled"], True)

    def test_judge_schema_is_the_shared_one_plus_block_about(self):
        import resources
        shared = json.loads(resources.read_text("outreach-agent-schema.json"))
        built = json.loads(nudge_execution.judge_schema())
        self.assertEqual(set(built["required"]) - set(shared["required"]), {"block_about"})
        self.assertNotIn("block_about", shared["properties"])


if __name__ == "__main__":
    unittest.main()
