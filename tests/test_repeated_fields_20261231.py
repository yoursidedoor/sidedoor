"""Repeated rows of one label get their own keys (owner, 2026-12-31, N2 a).

Nvidia's Workday form showed two required "URL*" rows in its Websites section; both collapsed to one
key, so row 2 (pre-filled by the site from the resume) was never recorded or answered and every
submit stopped on it. The read now reports `repeat_index` per row and `prefilled_value`.
"""
import json
import unittest

import answering_agent
import application_browser
import applications
import browser_guard
import desktop_adapter
import manual_application_receipts as manual
import profile_home  # noqa: F401  (every test module keeps the real home out of reach)

URL = {"label": "URL*", "semantic": "website_url", "required": True, "answer_type": "text", "control": "text"}
NVIDIA_ROW_ONE = "unidentified-question:website_url:d983c3f07035"

# Workday's other repeated sections (owner addition, 2026-12-31): one row-2 question of each control.
ROW_TWO = [
    ({"label": "Job Title*", "semantic": "job_title", "control": "text", "answer_type": "text"}, "Job Title* (2)"),
    ({"label": "From*", "semantic": "employment_start", "control": "text", "answer_type": "date"}, "From* (2)"),
    ({"label": "I currently work here", "semantic": "currently_work_here", "control": "checkbox",
      "answer_type": "boolean"}, "I currently work here (2)"),
    ({"label": "Degree*", "semantic": "degree", "control": "select", "answer_type": "choice",
      "choices": ["Bachelor's Degree", "Master's Degree"]}, "Degree* (2)"),
    ({"label": "Field of Study*", "semantic": "field_of_study", "control": "checkbox", "answer_type": "multi_choice",
      "choices": ["Computer Science", "Mathematics"]}, "Field of Study* (2)"),
    ({"label": "Proficiency*", "semantic": "language_proficiency", "control": "radio", "answer_type": "choice",
      "choices": ["Native", "Fluent", "Basic"]}, "Proficiency* (2)"),
]


class Keys(unittest.TestCase):
    def test_row_one_and_no_row_keep_the_key_byte_for_byte(self):
        self.assertEqual(NVIDIA_ROW_ONE, applications.question_field({"semantic": "website_url", "label": "URL*"}))
        self.assertEqual(NVIDIA_ROW_ONE, applications.question_field(dict(URL, repeat_index=1)))
        self.assertEqual(NVIDIA_ROW_ONE, applications.question_field(dict(URL, repeat_index=None, prefilled_value="x")))
        self.assertEqual(NVIDIA_ROW_ONE, applications.question_field(dict(URL, repeat_index=True)))

    def test_row_two_gets_its_own_key(self):
        row_two = applications.question_field(dict(URL, repeat_index=2))
        self.assertTrue(row_two.startswith("unidentified-question:website_url_2:"))
        self.assertNotEqual(NVIDIA_ROW_ONE, row_two)
        self.assertNotEqual(row_two, applications.question_field(dict(URL, repeat_index=3)))
        for question, _ in ROW_TWO:
            self.assertNotEqual(applications.question_field(question),
                                applications.question_field(dict(question, repeat_index=2)))

    def test_the_same_row_enumerated_twice_is_one_key(self):
        first, again = dict(URL, id="field-8", repeat_index=1), dict(URL, id="field-12", repeat_index=1)
        self.assertEqual(applications.question_field(first), applications.question_field(again))
        self.assertEqual(applications.question_field(dict(URL, id="a", repeat_index=2)),
                         applications.question_field(dict(URL, id="b", repeat_index=2, prefilled_value="y")))


class Contracts(unittest.TestCase):
    def test_reads_ask_for_the_row_and_the_prefilled_value(self):
        inspect = application_browser.result_contract("inspect")["questions"][0]
        submit = application_browser.result_contract("submit")["observed_questions"][0]
        for item in (inspect, submit):
            self.assertIn("repeat_index", item)
            self.assertIn("prefilled_value", item)
        self.assertIn("repeat_index", browser_guard.arm_tool()["inputSchema"]["properties"]["observed_questions"]["items"]["properties"])

    def test_the_answering_packet_carries_them_only_when_present(self):
        key = applications.question_field(dict(URL, repeat_index=2))
        packet = answering_agent.packet_question(dict(URL, repeat_index=2, prefilled_value="https://www.peekvibes.com"), key)
        self.assertEqual((2, "https://www.peekvibes.com"), (packet["repeat_index"], packet["prefilled_value"]))
        plain = answering_agent.packet_question(URL, NVIDIA_ROW_ONE)
        self.assertNotIn("repeat_index", plain)
        self.assertNotIn("prefilled_value", plain)

    def test_a_recorded_fact_is_not_copied_onto_row_two(self):
        fact = {"semantic": "website_url", "value": "https://github.com/x", "source": "setup"}
        self.assertFalse(applications.recorded_answer_for_ai(fact, URL))
        self.assertTrue(applications.recorded_answer_for_ai(fact, dict(URL, repeat_index=2)))


class Labels(unittest.TestCase):
    def test_approvals_show_the_row_number(self):
        questions = [dict(URL, repeat_index=1), dict(URL, repeat_index=2)] + [dict(q, required=True, repeat_index=2)
                                                                            for q, _ in ROW_TWO]
        answers = {applications.question_field(question): "x" for question in questions}
        job = {"job_key": "k", "employer": "e", "requisition": "r", "payload": json.dumps({"url": "https://example.com/job"})}
        review = {"official_url": "https://example.com/apply"}
        snapshot = applications.approval_snapshot(job, review, questions, answers, None, {}, {})
        self.assertEqual(["URL*", "URL* (2)"] + [label for _, label in ROW_TWO],
                         [item["label"] for item in snapshot["questions"]])
        self.assertEqual("URL* (2)", applications.owner_question("f", dict(URL, repeat_index=2))["label"])
        self.assertEqual("URL*", applications.owner_question("f", dict(URL, repeat_index=1))["label"])


class SubmitStop(unittest.TestCase):
    """The real failure: the read collapsed the rows, so the submit request carried row 1 alone."""

    def setUp(self):
        self.fixture = manual.Fixture()
        self.addCleanup(self.fixture.close)

    def test_an_unanswered_row_two_is_refused_at_arm_and_recorded_from_the_stop(self):
        fixture = self.fixture
        fixture.review["questions"].append(dict(URL, id="e443"))
        fixture.policy["answers"][NVIDIA_ROW_ONE] = {"semantic": "website_url", "value": "https://github.com/x",
                                                    "source": "ai-answer:test"}
        submit = fixture.prepare(armed=False)
        payload = submit["payload"]
        self.assertIn(NVIDIA_ROW_ONE, payload["answers"])
        row_one = next(item for item in payload["questions"] if item["field"] == NVIDIA_ROW_ONE)
        # Row 2 echoing row 1's field is still row 2, so it is caught as unanswered.
        observed = [dict(item) for item in payload["questions"]] + [
            dict(URL, id="e459", field=NVIDIA_ROW_ONE, repeat_index=2, prefilled_value="https://www.peekvibes.com")]
        with self.assertRaises(ValueError) as refusal:
            desktop_adapter.arm(fixture.database, fixture.root, dict(submit, observed_questions=observed), fixture.now)
        row_two = applications.question_field(dict(URL, repeat_index=2))
        self.assertEqual([row_two], refusal.exception.unanswered)
        self.assertNotIn("repeat_index", row_one)

        desktop_adapter.block(fixture.database, dict(submit, result={
            "blocked": {"code": "CONDITIONAL_QUESTION_UNANSWERED", "next_action": "Answer website row 2"},
            "observed_questions": observed}), fixture.now)
        applications.process(fixture.database, fixture.job(), fixture.adapter, fixture.policy, fixture.root, fixture.now)
        recorded = json.loads(fixture.database.execute(
            "SELECT detail FROM application_events WHERE job_key=? AND event='CONDITIONAL_QUESTIONS_RECORDED'",
            (fixture.key,)).fetchone()[0])["questions"]
        self.assertEqual([(2, "https://www.peekvibes.com")],
                         [(item["repeat_index"], item["prefilled_value"]) for item in recorded])
        # The next round's review carries row 2 as its own question, for answering and Approvals.
        review = applications.complete_review(fixture.database, fixture.job(), json.loads(json.dumps(fixture.review)),
                                              fixture.now)
        self.assertEqual(1, sum(applications.question_field(item) == row_two for item in review["questions"]))
        self.assertEqual(1, sum(applications.question_field(item) == NVIDIA_ROW_ONE for item in review["questions"]))

    def test_each_row_is_sent_with_its_row_number_and_arms_when_both_are_answered(self):
        fixture = self.fixture
        degree, current = dict(ROW_TWO[3][0], required=True), dict(ROW_TWO[2][0], required=True)
        rows = [dict(URL, id="e443", repeat_index=1), dict(URL, id="e459", repeat_index=2, prefilled_value="https://www.peekvibes.com"),
                dict(degree, repeat_index=1, prefilled_value="Bachelor's Degree"), dict(degree, repeat_index=2),
                dict(current, repeat_index=1), dict(current, repeat_index=2, prefilled_value="checked")]
        fixture.review["questions"].extend(rows)
        values = ("https://github.com/x", "https://www.peekvibes.com", "Bachelor's Degree", "Master's Degree", False, True)
        self.assertEqual(len(rows), len({applications.question_field(row) for row in rows}))
        for row, value in zip(rows, values):
            fixture.policy["answers"][applications.question_field(row)] = {"semantic": row["semantic"], "value": value,
                                                                            "source": "ai-answer:test"}
        submit = fixture.prepare(armed=False)
        payload = submit["payload"]
        sent = {item["field"]: item.get("repeat_index") for item in payload["questions"]}
        self.assertEqual(1, sent[NVIDIA_ROW_ONE])
        self.assertEqual(2, sent[applications.question_field(rows[1])])
        self.assertEqual("https://www.peekvibes.com", payload["answers"][applications.question_field(rows[1])])
        self.assertEqual([1, 2, 1, 2], [sent[applications.question_field(row)] for row in rows[2:]])
        self.assertEqual("Master's Degree", payload["answers"][applications.question_field(rows[3])])
        # Q1 (owner): a row-2 field echoed WITHOUT its repeat_index is kept; the field names its row.
        echoed = [{key: value for key, value in item.items() if key != "repeat_index"} for item in payload["questions"]]
        armed = desktop_adapter.arm(fixture.database, fixture.root, dict(submit, observed_questions=echoed), fixture.now)
        self.assertTrue(armed["may_submit_once"])

    def test_the_read_contract_revision_was_bumped_so_collapsed_reads_are_not_reused(self):
        self.assertEqual("inspect-contract-2026-12-31-repeated-rows", applications.READ_CONTRACT_REVISION)


LANGUAGE = {"label": "Language*", "semantic": "language", "required": True, "answer_type": "choice", "control": "select",
            "choices": ["English", "Spanish", "French", "German"]}


class ThreeAndFourRows(unittest.TestCase):
    """More than two rows (owner, 2026-12-31): rows 3 and 4 behave as row 2."""

    def setUp(self):
        self.fixture = manual.Fixture()
        self.addCleanup(self.fixture.close)

    def test_keys_and_labels_for_rows_three_and_four(self):
        urls = [dict(URL, repeat_index=row) for row in (1, 2, 3)]
        languages = [dict(LANGUAGE, repeat_index=row) for row in (1, 2, 3, 4)]
        keys = [applications.question_field(item) for item in urls + languages]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(NVIDIA_ROW_ONE, keys[0])
        self.assertTrue(keys[2].startswith("unidentified-question:website_url_3:"))
        self.assertTrue(keys[6].startswith("unidentified-question:language_4:"))
        answers = {key: "x" for key in keys}
        job = {"job_key": "k", "employer": "e", "requisition": "r", "payload": json.dumps({"url": "https://example.com/job"})}
        snapshot = applications.approval_snapshot(job, {"official_url": "https://example.com/apply"}, urls + languages,
                                                  answers, None, {}, {})
        self.assertEqual(["URL*", "URL* (2)", "URL* (3)", "Language*", "Language* (2)", "Language* (3)", "Language* (4)"],
                         [item["label"] for item in snapshot["questions"]])

    def answered_rows(self):
        fixture = self.fixture
        rows = [dict(LANGUAGE, id="l%d" % row, repeat_index=row) for row in (1, 2, 3, 4)]
        fixture.review["questions"].extend(rows)
        for row, value in zip(rows, LANGUAGE["choices"]):
            fixture.policy["answers"][applications.question_field(row)] = {"semantic": "language", "value": value,
                                                                            "source": "ai-answer:test"}
        return rows, fixture.prepare(armed=False)

    def test_the_request_carries_rows_three_and_four_and_arm_accepts_their_echoes(self):
        rows, submit = self.answered_rows()
        payload = submit["payload"]
        sent = {item["field"]: item.get("repeat_index") for item in payload["questions"]}
        self.assertEqual([1, 2, 3, 4], [sent[applications.question_field(row)] for row in rows])
        self.assertEqual("German", payload["answers"][applications.question_field(rows[3])])
        armed = desktop_adapter.arm(self.fixture.database, self.fixture.root,
                                    dict(submit, observed_questions=[dict(item) for item in payload["questions"]]), self.fixture.now)
        self.assertTrue(armed["may_submit_once"])

    def test_row_four_echoing_row_threes_field_is_refused_when_row_four_is_unanswered(self):
        fixture = self.fixture
        rows = [dict(LANGUAGE, id="l%d" % row, repeat_index=row) for row in (1, 2, 3)]
        fixture.review["questions"].extend(rows)
        for row, value in zip(rows, LANGUAGE["choices"]):
            fixture.policy["answers"][applications.question_field(row)] = {"semantic": "language", "value": value,
                                                                            "source": "ai-answer:test"}
        submit = fixture.prepare(armed=False)
        payload = submit["payload"]
        row_three = applications.question_field(rows[2])
        observed = [dict(item) for item in payload["questions"]] + [dict(LANGUAGE, id="l4", field=row_three, repeat_index=4)]
        with self.assertRaises(ValueError) as refusal:
            desktop_adapter.arm(fixture.database, fixture.root, dict(submit, observed_questions=observed), fixture.now)
        self.assertEqual([applications.question_field(dict(LANGUAGE, repeat_index=4))], refusal.exception.unanswered)

    def test_a_stop_reporting_an_unanswered_row_three_records_it(self):
        fixture = self.fixture
        rows = [dict(URL, id="u1", repeat_index=1), dict(URL, id="u2", repeat_index=2, prefilled_value="https://www.peekvibes.com")]
        fixture.review["questions"].extend(rows)
        for row, value in zip(rows, ("https://github.com/x", "https://www.peekvibes.com")):
            fixture.policy["answers"][applications.question_field(row)] = {"semantic": "website_url", "value": value,
                                                                            "source": "ai-answer:test"}
        submit = fixture.prepare(armed=False)
        observed = [dict(item) for item in submit["payload"]["questions"]] + [dict(URL, id="u3", repeat_index=3)]
        desktop_adapter.block(fixture.database, dict(submit, result={
            "blocked": {"code": "CONDITIONAL_QUESTION_UNANSWERED", "next_action": "Answer website row 3"},
            "observed_questions": observed}), fixture.now)
        applications.process(fixture.database, fixture.job(), fixture.adapter, fixture.policy, fixture.root, fixture.now)
        recorded = json.loads(fixture.database.execute(
            "SELECT detail FROM application_events WHERE job_key=? AND event='CONDITIONAL_QUESTIONS_RECORDED'",
            (fixture.key,)).fetchone()[0])["questions"]
        self.assertEqual([3], [item["repeat_index"] for item in recorded])
        review = applications.complete_review(fixture.database, fixture.job(), json.loads(json.dumps(fixture.review)), fixture.now)
        row_three = applications.question_field(dict(URL, repeat_index=3))
        self.assertEqual(1, sum(applications.question_field(item) == row_three for item in review["questions"]))


import datetime as dt
import html
import importlib.util
from unittest import mock

DASHBOARD = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))

if DASHBOARD:
    import dashboard
    import decision_transport
    import setup_steps
    import test_applications_e2e as fixtures
    import user_profile
    from fastapi.testclient import TestClient

    PORT, SECRET = 47823, "test-token-value"
    ORIGIN = {"origin": f"http://127.0.0.1:{PORT}"}

    class RowAnswersOnQuestionCards(unittest.TestCase):
        """X1/X2 (owner, 2026-12-31): a card answer for row 2 onwards is for this application only."""

        fixture_setup = fixtures.ApplicationEndToEndTests.setUp
        discover = fixtures.ApplicationEndToEndTests.discover
        job = fixtures.ApplicationEndToEndTests.job

        def setUp(self):
            self.fixture_setup()
            self.discover()
            job = self.job()
            rows = [dict(LANGUAGE, id="l%d" % row, repeat_index=row) for row in (1, 2, 3, 4)]
            with self.database:
                self.database.execute("""INSERT OR REPLACE INTO application_requisition_records
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (job["job_key"], job["employer"], job["requisition"], "x", "x",
                    json.dumps(rows), None, "[]", "{}", 1, None, "[]", "x", fixtures.NOW, fixtures.NOW))
                applications.hold(self.database, job, "REQUIRED_ELIGIBILITY_ANSWER", "Answer the questions",
                                  fixtures.NOW, "BLOCKED", "2026-09-25T16:00:00+00:00")
            self.cards = {}
            for row in rows:
                field = applications.question_field(row)
                with self.database:
                    identifier = decision_transport.request_fact(self.database, self.job(job["job_key"]),
                                                                 applications.owner_question(field, row), self.policy, fixtures.NOW)
                    self.database.execute("UPDATE user_decisions SET expires_at=? WHERE id=?",
                                          (int(dt.datetime.now(dt.timezone.utc).timestamp() * 1000) + 7 * 86400000, identifier))
                self.cards[row["repeat_index"]] = identifier
            self.home = user_profile.home()
            app = dashboard.create_app(SECRET, PORT, home=self.home, root=self.root, config={},
                                       browser=mock.Mock(is_open=lambda: False), relay_url="https://relay.test")
            self.client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
            self.client.get("/", params={"t": SECRET})

        def state(self, row):
            return self.database.execute("SELECT state FROM user_decisions WHERE id=?", (self.cards[row],)).fetchone()[0]

        def answer(self, row, value):
            shown = self.database.execute("SELECT payload_hash FROM user_decisions WHERE id=?", (self.cards[row],)).fetchone()[0]
            return html.unescape(self.client.post("/approvals/questions/answer", headers=ORIGIN, data={
                "decision_id": self.cards[row], "payload_hash": shown, "answer": value}).text)

        def test_a_row_three_answer_is_not_kept_and_leaves_the_other_rows_asked(self):
            page = self.answer(3, "French")
            self.assertIn("Answer saved.", page)
            self.assertIn("It is used for this application only.", page)
            self.assertNotIn("Your saved answers", page)
            self.assertEqual("ANSWERED", self.state(3))
            self.assertEqual(["PENDING", "PENDING", "PENDING"], [self.state(row) for row in (1, 2, 4)])
            self.assertEqual([], setup_steps.owner_answers(self.home))
            saved = self.database.execute("SELECT value,source FROM application_answers WHERE job_key=? AND field=?",
                                          (self.job()["job_key"], applications.question_field(dict(LANGUAGE, repeat_index=3)))).fetchone()
            self.assertEqual(("French", "authenticated-owner-decision:" + self.cards[3]), (json.loads(saved[0]), saved[1]))
            self.assertIsNone(self.job()["next_at"])   # the job goes on

        def test_the_card_keeps_its_own_row_when_a_re_read_drops_it(self):
            # Y1: a later read renumbers the rows (row 2 gone) while the cards are open.
            with self.database:
                self.database.execute("UPDATE application_requisition_records SET questions=? WHERE job_key=?",
                                      (json.dumps([dict(LANGUAGE, id="l1", repeat_index=1)]), self.job()["job_key"]))
            self.assertIsNone(applications.field_repeat_index(self.database, self.job()["job_key"],
                                                              applications.question_field(dict(LANGUAGE, repeat_index=2))))
            self.answer(1, "English")                                    # a kept answer: the policy changes
            decision_transport.refresh_stale(self.database, user_profile.load(), fixtures.NOW)
            self.assertEqual(["PENDING", "PENDING", "PENDING"], [self.state(row) for row in (2, 3, 4)])
            self.assertIn("It is used for this application only.", self.answer(2, "Spanish"))
            self.assertEqual(["language"], [record["semantic"] for _, record in setup_steps.owner_answers(self.home)])
            self.assertEqual("English", setup_steps.owner_answers(self.home)[0][1]["value"])

        def test_a_row_one_answer_is_still_kept_for_later_applications(self):
            page = self.answer(1, "English")
            self.assertIn("It is also kept in Settings > Your saved answers", page)
            [(key, record)] = setup_steps.owner_answers(self.home)
            self.assertEqual(("language", "English"), (record["semantic"], record["value"]))
            # The kept answer changes the policy; rows 2 to 4 never take a saved answer, so their cards stay open
            # and can still be answered (owner, X1).
            self.assertEqual(["PENDING", "PENDING", "PENDING"], [self.state(row) for row in (2, 3, 4)])
            decision_transport.refresh_stale(self.database, user_profile.load(), fixtures.NOW)
            self.assertEqual(["PENDING", "PENDING", "PENDING"], [self.state(row) for row in (2, 3, 4)])
            self.assertIn("It is used for this application only.", self.answer(2, "Spanish"))
            self.assertEqual("ANSWERED", self.state(2))


if __name__ == "__main__":
    unittest.main()
