"""2027-01-01, real Nvidia run in the test copy: the read captured the first 15 of Workday's country phone codes,
the AI answered "United States of America (+1)" (not among them), the card's select had no such option and showed
its first, and Approve saved "Afghanistan (+93)". The card now offers the answer on record, chosen."""
import unittest

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME)
import approvals

CODES = ["Afghanistan (+93)", "Åland Islands (+358)", "Albania (+355)"]


def item(value):
    return {"field": "unidentified-question:phone_country_code:51de45b76472", "label": "Country Phone Code*",
            "semantic": "phone_country_code", "answer_type": "choice", "control": "select", "choices": list(CODES),
            "value": value}


class CardKeepsTheAnswer(unittest.TestCase):
    def test_an_answer_missing_from_a_short_list_is_offered(self):
        control, options = approvals.application_control(item("United States of America (+1)"))
        self.assertEqual("select", control)
        self.assertEqual(CODES + ["United States of America (+1)"], options)

    def test_approving_the_card_as_shown_keeps_the_answer(self):
        self.assertEqual("United States of America (+1)",
                         approvals._fitted(item("United States of America (+1)"), ["United States of America (+1)"]))

    def test_an_answer_in_the_list_adds_nothing(self):
        self.assertEqual(CODES, approvals.application_control(item("Albania (+355)"))[1])



class CheckboxCardKeepsTheAnswer(unittest.TestCase):
    """P5: a multi-select read cut short keeps the options on record, ticked, so approval never drops them."""

    def test_checked_options_missing_from_a_short_list_are_offered_and_kept(self):
        languages = ["Language %d" % number for number in range(10)]
        entry = {"field": "unidentified-question:languages:abcdefabcdef", "label": "Languages", "semantic": "languages",
                 "answer_type": "multi_choice", "control": "checkbox", "choices": list(languages),
                 "value": ["Spanish", "Language 2"]}
        control, options = approvals.application_control(entry)
        self.assertEqual(("checkbox", languages + ["Spanish"]), (control, options))
        self.assertEqual(["Language 2", "Spanish"], approvals._fitted(entry, ["Spanish", "Language 2"]))

class LongListAnswerIsKept(unittest.TestCase):
    """The same run: the answer was then dropped as VALUE_NOT_IN_CHOICES because the read had only 10 of the 249
    codes. A long list may be cut short, so an option the AI names is kept; a short list (Yes/No) still binds."""

    def test_an_option_missing_from_a_long_list_is_kept(self):
        import answering_agent
        codes = ["Country %d (+%d)" % (number, number) for number in range(10)]
        question = {"answer_type": "choice", "control": "select", "choices": codes}
        self.assertEqual("United States of America (+1)",
                         answering_agent.conform_value("United States of America (+1)", question))

    def test_a_short_list_still_binds(self):
        import answering_agent
        with self.assertRaises(ValueError):
            answering_agent.conform_value("I have not applied before.", {"answer_type": "choice", "choices": ["Yes", "No"]})


class MistypedSeparatorIsRepaired(unittest.TestCase):
    """The same run: the AI echoed "..._or_m_e8733b7db77d" for "..._or_m:e8733b7db77d" and all six answers were lost."""

    def test_a_key_whose_separator_was_mistyped_maps_back(self):
        import answering_agent
        asked = ["unidentified-question:will_you_require_employer_support_to_obtain_or_m:e8733b7db77d",
                 "unidentified-question:what_is_your_gender?*:077991b5717c"]
        entries = [{"question_key": "unidentified-question:will_you_require_employer_support_to_obtain_or_m_e8733b7db77d"},
                   {"question_key": asked[1]}]
        answering_agent._repair_echoed_keys(entries, asked)
        self.assertEqual(asked, [entry["question_key"] for entry in entries])

    def test_two_keys_with_one_fingerprint_are_left_alone(self):
        import answering_agent
        asked = ["a:aaaaaaaaaaaa", "b:aaaaaaaaaaaa"]
        entries = [{"question_key": "c_aaaaaaaaaaaa"}]
        answering_agent._repair_echoed_keys(entries, asked)
        self.assertEqual("c_aaaaaaaaaaaa", entries[0]["question_key"])


class AnswerWithNoSemanticIsSaved(unittest.TestCase):
    """The same run: six accepted answers to questions recorded with semantic null were never saved (the column
    takes no null and the failure was swallowed), so the job retried answering until it gave up."""

    def test_materialize_saves_an_answer_whose_question_has_no_semantic(self):
        import json, sqlite3
        import answering_agent
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        database.execute("CREATE TABLE application_answers (job_key TEXT NOT NULL, field TEXT NOT NULL, semantic TEXT NOT NULL,"
                         " value TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(job_key,field))")
        key = "unidentified-question:what_is_your_gender?*:077991b5717c"
        result = {"answers": {key: {"semantic": None, "value": "Man", "source": answering_agent.AI_SOURCE_PREFIX + "x"}},
                  "unknown": [], "refused": [], "computed": {}, "audit": {}}
        from unittest import mock
        with mock.patch.object(answering_agent, "answer", return_value=result):
            out = answering_agent.materialize(database, {"job_key": "nvidia:jr2025165"}, [], {"answers": {}},
                                              "2027-01-01T00:00:00Z")
        self.assertEqual([key], out.get("written"))
        self.assertEqual(("", json.dumps("Man")), tuple(database.execute(
            "SELECT semantic, value FROM application_answers WHERE field=?", (key,)).fetchone()))


class SavedAnswerWithNoSemanticCounts(unittest.TestCase):
    """The same run: after the six answers were saved (semantic "") and approved, resolve_answers compared the
    question's null semantic with the saved "" and listed them missing again, so the job gave up."""

    def test_a_saved_answer_with_an_empty_semantic_resolves_for_a_question_with_none(self):
        import applications
        question = {"id": "f1e590", "label": "What is your gender?*", "semantic": None, "required": True}
        field = applications.question_field(question)
        policy = {"answers": {field: {"semantic": "", "value": "Man", "source": "owner-approved-application:abc"}}}
        answers, missing = applications.resolve_answers([question], policy)
        self.assertEqual(({field: "Man"}, []), (answers, missing))

    def test_an_owner_card_answer_stored_under_the_field_resolves(self):
        # Q5: `owner_question` asks a no-semantic question with the field as its semantic.
        import applications
        question = {"id": "f1e590", "label": "What is your gender?*", "semantic": None, "required": True}
        field = applications.question_field(question)
        policy = {"answers": {field: {"semantic": field, "value": "Man", "source": "authenticated-owner-decision:x"}}}
        self.assertEqual(({field: "Man"}, []), applications.resolve_answers([question], policy))


class RequiredOnThePage(unittest.TestCase):
    """T6: a question on file as optional that the page shows required is marked required where it is stored."""

    def test_an_optional_question_on_file_becomes_required_not_a_duplicate(self):
        import json, sqlite3
        import applications
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        database.executescript("""
            CREATE TABLE application_requisition_records (job_key TEXT PRIMARY KEY, employer TEXT, requisition TEXT,
              identity_sha256 TEXT, contract_revision TEXT, questions TEXT, conditional_questions TEXT, review TEXT,
              complete INTEGER, missing_fields TEXT, input_sha256 TEXT, observed_at TEXT, updated_at TEXT, form_fingerprint TEXT,
              blocker TEXT);
            CREATE TABLE application_answers (job_key TEXT, field TEXT, semantic TEXT, value TEXT, source TEXT);
            CREATE TABLE application_events (id INTEGER PRIMARY KEY, job_key TEXT, at TEXT, event TEXT, detail TEXT);""")
        optional = {"id": "q1", "label": "Pronouns", "semantic": "pronouns", "required": False}
        database.execute("INSERT INTO application_requisition_records(job_key,questions,conditional_questions,review) VALUES (?,?,?,?)",
                         ("j", json.dumps([optional]), "[]", json.dumps({"questions": [optional]})))
        applications.record_conditional_questions(database, {"job_key": "j"}, [dict(optional, required=True)], "2027-01-01T00:00:00Z")
        row = database.execute("SELECT questions, conditional_questions, review FROM application_requisition_records").fetchone()
        field = applications.question_field(optional)
        # U5: what the next cycle reads - the reused review, and the conditional list a fresh review takes over.
        self.assertEqual([True], [item["required"] for item in json.loads(row["review"])["questions"]])
        self.assertEqual([(field, True)], [(applications.question_field(item), item["required"])
                                           for item in json.loads(row["conditional_questions"])])
        # Recorded again: still one entry, not a duplicate.
        applications.record_conditional_questions(database, {"job_key": "j"}, [dict(optional, required=True)], "2027-01-01T00:01:00Z")
        self.assertEqual(1, len(json.loads(database.execute("SELECT conditional_questions FROM application_requisition_records").fetchone()[0])))


class NoSemanticNoSemanticMatch(unittest.TestCase):
    """T7: a question with an empty semantic never takes another question's answer by semantic."""

    def test_an_empty_semantic_question_is_missing_not_bound(self):
        import applications
        question = {"id": "q", "label": "Anything else?*", "semantic": "", "required": True}
        policy = {"answers": {"other": {"semantic": "", "value": "Man", "source": "owner-approved-application:x"}}}
        answers, missing = applications.resolve_answers([question], policy)
        self.assertEqual(({}, [applications.question_field(question)]), (answers, missing))

if __name__ == "__main__":
    unittest.main()
