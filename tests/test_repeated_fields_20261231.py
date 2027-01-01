"""Repeated rows of one label get their own keys (owner, 2026-12-31, N2 a).

Nvidia's Workday form showed two required "URL*" rows in its Websites section; both collapsed to one
key, so row 2 (pre-filled by the site from the resume) was never recorded or answered and every
submit stopped on it. The read now reports `repeat_index` per row and `prefilled_value`.
"""
import json
from pathlib import Path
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
        self.assertEqual("inspect-contract-2027-01-01-row-semantic", applications.READ_CONTRACT_REVISION)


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


class NullSemanticEcho(unittest.TestCase):
    """N6 (2027-01-01, kit case 24): rows a submit session found were recorded with semantic null; the model
    named them "website_url" and every answer was dropped as SEMANTIC_MISMATCH, so the job never got answers."""

    def verdict(self, question_semantic, echoed):
        import answering_agent
        entry = {"question_key": "k", "question_semantic": echoed, "question_class": "IDENTITY_OR_CONTACT",
                 "status": "ANSWERED", "answer_type": "text", "value": "https://example.org/a", "derivation": "d",
                 "attribution": []}
        question = {"question_key": "k", "label": "URL*", "semantic": question_semantic, "answer_type": "text",
                    "control": "text", "choices": [], "required": True}
        try:
            _record, verdict = answering_agent.evaluate(entry, question, "k", {}, {"questions": [question]}, "a", "2027-01-01T00:00:00+00:00")
        except Exception as error:   # later checks need more of a real packet; the echo check runs first
            return "raised:" + type(error).__name__
        return verdict.get("reason")

    def test_a_question_with_no_semantic_takes_any_echo(self):
        self.assertNotEqual(self.verdict(None, "website_url"), "SEMANTIC_MISMATCH")

    def test_a_question_with_a_semantic_still_needs_the_same_echo(self):
        self.assertEqual(self.verdict("website_url", "linkedin_url"), "SEMANTIC_MISMATCH")



class SiblingRows(unittest.TestCase):
    """N3/N4 (owner, 2027-01-01): Nvidia's row 2 was asked alone, its AI could not see that row 1 already
    held the GitHub URL, gave it again, and Workday refused "Both supplied answers are identical". The
    packet now shows each repeated row the other rows' current values; Python compares nothing."""

    def fixture(self):
        from test_answering_agent import AnsweringFixture
        case = type("Case", (AnsweringFixture,), {"runTest": lambda self: None})()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def packets(self, case, questions, policy):
        from test_answering_agent import FakeModel, us_review
        model = FakeModel()
        answering_agent.answer(case.database, case.job, questions, policy, "2027-01-01T03:34:00Z", model,
                               root=case.root, config=case.config, review=us_review())
        return model

    def test_row_two_sees_row_one_answered_in_an_earlier_attempt(self):
        case = self.fixture()
        policy = json.loads(json.dumps(case.policy))
        # Row 1 answered and approved earlier: in the job's answers (scoped policy), not asked again.
        policy["answers"][NVIDIA_ROW_ONE] = {"semantic": "website_url", "value": "https://github.com/example-user",
                                             "source": "owner-approved-application:abc"}
        row_two = dict(URL, id="e450", repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        model = self.packets(case, [dict(URL, id="e405"), row_two], policy)
        packet = model.packets[0]
        asked = [question for question in packet["questions"] if question["semantic"] == "website_url"]
        self.assertEqual([applications.question_field(row_two)], [question["question_key"] for question in asked])
        self.assertEqual([{"repeat_index": 1, "question_key": NVIDIA_ROW_ONE, "answered_in_this_packet": False,
                           "current_answer": "https://github.com/example-user",
                           "current_answer_source": "owner-approved-application:abc"}], asked[0]["sibling_rows"])
        self.assertEqual("https://www.example-portfolio.com", asked[0]["prefilled_value"])
        self.assertEqual("application-answering-v2", packet["packet_version"])
        # The provenance wording reaches the answering AI and, through its rules, the judge.
        prompt = model.prompts[0]
        self.assertIn("usually read from the candidate's uploaded resume", prompt)
        self.assertIn("evidence from the candidate's\nown document", prompt)
        self.assertIn("`sibling_rows`", prompt)
        self.assertIn("sibling_rows", model.judge_prompts[0])

    def test_a_row_two_found_at_submit_with_no_semantic_still_sees_row_one(self):
        # B1: the submit session records the rows it finds with semantic null; the read gave row 1 one.
        case = self.fixture()
        policy = json.loads(json.dumps(case.policy))
        policy["answers"][NVIDIA_ROW_ONE] = {"semantic": "website_url", "value": "https://github.com/example-user",
                                             "source": "owner-approved-application:abc"}
        row_two = dict(URL, id=None, semantic=None, repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        model = self.packets(case, [dict(URL, id="e405"), row_two], policy)
        asked = [question for question in model.packets[0]["questions"]
                 if question["question_key"] == applications.question_field(row_two)]
        self.assertEqual([(1, NVIDIA_ROW_ONE, "https://github.com/example-user")],
                         [(row["repeat_index"], row["question_key"], row["current_answer"]) for row in asked[0]["sibling_rows"]])

    def test_same_row_numbers_are_never_siblings_and_each_row_shows_once(self):
        # C1: two generic "Comments" questions are not rows of one set. C2: row 1 recorded twice (the read's
        # key with a semantic, the submit session's with none) is not its own sibling, and row 2 recorded
        # twice shows once. C3: a long value is cut in the list.
        case = self.fixture()
        policy = json.loads(json.dumps(case.policy))
        comments = [dict(URL, id=None, label="Comments", semantic=semantic, repeat_index=None)
                    for semantic in ("relocation_comments", "accommodation_comments")]
        row_one_submit = dict(URL, id=None, semantic=None, repeat_index=1)
        row_two_read = dict(URL, id="e450", repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        row_two_submit = dict(URL, id=None, semantic=None, repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        policy["answers"][applications.question_field(row_two_read)] = {
            "semantic": "website_url", "value": "x" * 900, "source": "owner-approved-application:abc"}
        model = self.packets(case, comments + [dict(URL, id="e405"), row_one_submit, row_two_submit, row_two_read], policy)
        by_key = {question["question_key"]: question for question in model.packets[0]["questions"]}
        for question in comments:
            self.assertNotIn("sibling_rows", by_key[applications.question_field(question)])
        rows = by_key[applications.question_field(row_one_submit)]["sibling_rows"]
        self.assertEqual([2], [row["repeat_index"] for row in rows])
        self.assertTrue(rows[0]["current_answer"].endswith("(cut; the row holds more)"))
        self.assertLess(len(rows[0]["current_answer"]), 400)

    def test_row_one_sees_a_row_two_that_the_page_already_filled(self):
        case = self.fixture()
        row_two = dict(URL, id="e450", repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        row_two_key = applications.question_field(row_two)
        policy = json.loads(json.dumps(case.policy))
        policy["answers"][row_two_key] = {"semantic": "website_url", "value": "https://www.example-portfolio.com",
                                          "source": "ai-answer:earlier"}
        model = self.packets(case, [dict(URL, id="e405"), row_two], policy)
        asked = [question for question in model.packets[0]["questions"] if question["semantic"] == "website_url"]
        self.assertEqual([NVIDIA_ROW_ONE], [question["question_key"] for question in asked])
        self.assertEqual([{"repeat_index": 2, "question_key": row_two_key, "answered_in_this_packet": False,
                           "current_answer": "https://www.example-portfolio.com",
                           "current_answer_source": "ai-answer:earlier",
                           "prefilled_value": "https://www.example-portfolio.com"}], asked[0]["sibling_rows"])

    def test_rows_asked_together_point_at_each_other_and_plain_questions_carry_nothing(self):
        case = self.fixture()
        row_two = dict(URL, id="e450", repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        other = {"label": "Phone*", "semantic": "phone", "required": True, "answer_type": "text"}
        model = self.packets(case, [dict(URL, id="e405"), row_two, other], json.loads(json.dumps(case.policy)))
        by_key = {question["question_key"]: question for question in model.packets[0]["questions"]}
        self.assertEqual([(2, True, "https://www.example-portfolio.com")],
                         [(row["repeat_index"], row["answered_in_this_packet"], row.get("prefilled_value"))
                          for row in by_key[NVIDIA_ROW_ONE]["sibling_rows"]])
        self.assertEqual([(1, True)], [(row["repeat_index"], row["answered_in_this_packet"])
                                       for row in by_key[applications.question_field(row_two)]["sibling_rows"]])
        self.assertNotIn("sibling_rows", by_key[applications.question_field(other)])

    def test_a_repair_round_shows_the_sibling_accepted_earlier_in_this_attempt(self):
        from test_answering_agent import FakeModel, entry, us_review
        case = self.fixture()
        row_two = dict(URL, id="e450", repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        row_two_key = applications.question_field(row_two)
        answered = lambda question, packet: entry(question, status="ANSWERED", question_class="IDENTITY_OR_CONTACT",
                                                  value="https://github.com/example-user", unknown_reason=None)
        judge = lambda item, packet: ("REVISE", "same as row 1", "use another URL", False) \
            if item["question"]["question_key"] == row_two_key and packet["round"] == 1 else "ACCEPT"
        model = FakeModel(respond=answered, judge=judge)
        answering_agent.answer(case.database, case.job, [dict(URL, id="e405"), row_two],
                               json.loads(json.dumps(case.policy)), "2027-01-01T03:34:00Z", model,
                               root=case.root, config=case.config, review=us_review())
        repair = model.packets[1]
        self.assertEqual([row_two_key], [question["question_key"] for question in repair["questions"]])
        self.assertEqual([(NVIDIA_ROW_ONE, "https://github.com/example-user", False)],
                         [(row["question_key"], row["current_answer"], row["answered_in_this_packet"])
                          for row in repair["questions"][0]["sibling_rows"]])

    def test_a_row_the_form_recorded_but_this_call_did_not_pass_is_still_a_sibling(self):
        case = self.fixture()
        case.database.execute(
            "INSERT INTO application_requisition_records(job_key,employer,requisition,identity_sha256,contract_revision,"
            "questions,conditional_questions,review,complete,missing_fields,input_sha256,observed_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,0,'[]','x',?,?)",
            (case.job["job_key"], case.job["employer"], case.job["requisition"], "x", "r", "[]",
             json.dumps([dict(URL, id="e405", prefilled_value="https://github.com/example-user")]), "{}",
             "2027-01-01T00:00:00Z", "2027-01-01T00:00:00Z"))
        case.database.commit()
        row_two = dict(URL, id="e450", repeat_index=2)
        model = self.packets(case, [row_two], json.loads(json.dumps(case.policy)))
        self.assertEqual([(1, NVIDIA_ROW_ONE, "https://github.com/example-user")],
                         [(row["repeat_index"], row["question_key"], row["prefilled_value"])
                          for row in model.packets[0]["questions"][0]["sibling_rows"]])

    def test_a_recorded_row_one_filled_from_a_setup_fact_shows_its_value(self):
        # E1: row 1 is only in the requisition record and its value comes from a recorded fact by semantic.
        case = self.fixture()
        case.database.execute(
            "INSERT INTO application_requisition_records(job_key,employer,requisition,identity_sha256,contract_revision,"
            "questions,conditional_questions,review,complete,missing_fields,input_sha256,observed_at,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,0,'[]','x',?,?)",
            (case.job["job_key"], case.job["employer"], case.job["requisition"], "x", "r",
             json.dumps([dict(URL, id="e405")]), "[]", "{}", "2027-01-01T00:00:00Z", "2027-01-01T00:00:00Z"))
        case.database.commit()
        policy = json.loads(json.dumps(case.policy))
        policy["answers"]["website_url"] = {"semantic": "website_url", "value": "https://github.com/example-user",
                                            "source": "setup"}
        row_two = dict(URL, id=None, semantic=None, repeat_index=2, prefilled_value="https://www.example-portfolio.com")
        model = self.packets(case, [row_two], policy)
        rows = model.packets[0]["questions"][0]["sibling_rows"]
        self.assertEqual([(1, "https://github.com/example-user")], [(row["repeat_index"], row.get("current_answer")) for row in rows])

    def test_a_same_label_question_of_another_section_is_not_a_row_of_the_set(self):
        # E2: Education "From*" is not a row of Experience "From*"; a row with no semantic still joins (B1).
        education = {"label": "From*", "semantic": "education_start_date", "required": True}
        job_two = {"label": "From*", "semantic": "employment_start_date", "required": True, "repeat_index": 2}
        job_two_found = dict(job_two, semantic=None)
        key = applications.question_field(education)
        self.assertEqual({}, answering_agent.sibling_rows([education, job_two], [(key, education)], {"answers": {}}, {}))
        self.assertEqual([2], [row["repeat_index"] for row in answering_agent.sibling_rows(
            [education, job_two_found], [(key, education)], {"answers": {}}, {})[key]])

    def test_the_rules_let_details_repeat_and_keep_entries_apart(self):
        # E3: only the field naming the entry must differ; a matching detail is never a reason for UNKNOWN.
        prompt = (Path(__file__).resolve().parent.parent / "answering-prompt.md").read_text(encoding="utf-8")
        self.assertIn("two languages both \"Fluent\"", prompt)
        self.assertIn("a matching value is never by itself a reason for\n`UNKNOWN`", prompt)
        self.assertNotIn("normally need\ndistinct values", prompt)

    def test_the_reader_gives_every_row_of_a_set_the_same_semantic(self):
        # G1: rows read as github_url and personal_website_url would never meet as siblings.
        import application_browser
        text = " ".join(str(value) for value in application_browser.OPERATION_PROMPTS.values()).replace("\n", " ")
        self.assertIn("Every row of one set carries the same semantic", text)

if __name__ == "__main__":
    unittest.main()
