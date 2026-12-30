"""E21 (owner K2 a): a follow-up after the contact replied shows as "Follow-up" on Approvals and Networking,
and its Approvals card shows the conversation as a reply card does. Rendered through dashboard.create_app."""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import json
import unittest

import approvals
import engagement
import outreach

import test_approvals_page_e6t4 as approvals_base
import test_dashboard_networking as networking_base

NUDGE_TEXT = "Hi Ines, I hope your week is going well. Did the team get a chance to look at my question?"


def nudge_action(action_id, person, text):
    return {"action_id": action_id, "profile": "https://www.linkedin.com/in/" + person, "recipient": person.title() + " Example",
            "company": "Acme", "purpose": "NUDGE", "channel": "linkedin", "provider": "unipile", "sender_id": 4242,
            "conversation_id": "chat-" + person, "ordinal": 1, "message": text, "subject": "",
            "nudge_silence_key": "silence-" + person, "nudge_review_task_id": "task-" + person,
            "nudge_our_message": {"source": "unipile", "source_id": "ours-" + person, "occurred_at": approvals_base.NOW.isoformat()},
            "verification": {"content_sources": ["nudge_reviews:task-" + person], "identity_source": "mock",
                             "verified_at": approvals_base.NOW.isoformat()}}


@unittest.skipUnless(approvals_base.DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class ApprovalsCard(approvals_base.PageBase):
    def test_a_held_nudge_is_a_follow_up_card_with_the_conversation(self):
        self.review()
        engagement.initialize(self.db)
        for kind, text, hours in (("inbound", "Happy to look into the platform team for you.", 0),
                                  ("outbound_observed", "Thank you, Ines, that would be great.", 1)):
            at = (approvals_base.NOW.replace(hour=10) if hours == 0 else approvals_base.NOW.replace(hour=11)).isoformat()
            engagement.record_event(self.db, {"source": "unipile", "source_id": kind, "profile": "https://www.linkedin.com/in/ines",
                                              "kind": kind, "occurred_at": at, "observed_at": at, "verified": True,
                                              "evidence": "test", "raw": {"text": text}})
        self.db.commit()
        outreach.enqueue_action(self.db, nudge_action("nudge-1", "ines", NUDGE_TEXT))
        self.db.commit()
        row = dict(self.db.execute("SELECT * FROM outreach_actions WHERE action_id='nudge-1'").fetchone())
        with self.db:
            self.assertTrue(approvals.mark_held(self.db, row, {"evidence": None, "agent_decision": "READY"}, approvals_base.NOW))
        page = self.page()
        card = self.card(page, "nudge-1")
        self.assertIsNotNone(card)
        self.assertIn("Follow-up", card)
        self.assertNotIn(">Reply<", card)
        self.assertIn(NUDGE_TEXT, card)
        for text in ("Happy to look into the platform team for you.", "Thank you, Ines, that would be great."):
            self.assertIn(text, card)
        # Under the Follow-ups label, not Replies.
        self.assertIsNotNone(self.card(self.page("/approvals?label=follow-ups"), "nudge-1"))
        self.assertIsNone(self.card(self.page("/approvals?label=replies"), "nudge-1"))


@unittest.skipUnless(networking_base.DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class NetworkingTimeline(networking_base.Page, unittest.TestCase):
    def test_a_sent_nudge_and_one_in_flight_are_follow_ups_in_the_conversation(self):
        self.open_store(self.root)
        self.invited("jane-doe", "Hi Jane, I would value your view of the platform team.", 0)
        self.event("jane-doe", "accepted", 20, source_id="acceptance:jane")
        self.message("jane-doe", "CORRESPONDENT", "Happy to refer you", 100)
        self.action("reply-1", "jane-doe", "REPLY", "CONFIRMED_SENT", "Thank you, Jane.", claimed=at_hours(101))
        self.event("jane-doe", "outbound_observed", 101, source_id="receipt-reply-1",
                   raw={"action_id": "reply-1", "outcome": "SENT", "independent": True}, purpose="REPLY")
        self.action("nudge-1", "jane-doe", "NUDGE", "CONFIRMED_SENT", "Hi Jane, did the referral go through?",
                    claimed=at_hours(180))
        self.event("jane-doe", "outbound_observed", 180, source_id="receipt-nudge-1",
                   raw={"action_id": "nudge-1", "outcome": "SENT", "independent": True}, purpose="NUDGE")
        self.action("nudge-2", "jane-doe", "NUDGE", "ACKNOWLEDGED_UNCONFIRMED", "Hi Jane, one more short note.",
                    claimed=at_hours(300), result={"provider_request": {"route": "unipile"}})
        jane = self.entries()[0]
        labels = [(item["label"], item["text"]) for item in jane["conversation"]]
        self.assertIn(("Your reply", "Thank you, Jane."), labels)
        self.assertIn(("Follow-up", "Hi Jane, did the referral go through?"), labels)
        self.assertIn(("Follow-up", "Hi Jane, one more short note."), labels)
        page = self.get()
        self.assertIn("Hi Jane, did the referral go through?", page)
        self.assertNotIn("Seen in your LinkedIn inbox", json.dumps(labels))


def at_hours(hours):
    return networking_base.at(hours)


if __name__ == "__main__":
    unittest.main()
