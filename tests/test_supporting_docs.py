"""Supporting documents (owner picks 2026-12-14, S1 a, S2 a, S3 a; review picks S4 to S18).

Storage, extraction and the background AI read; the Settings and Setup entry points through
dashboard.create_app with home=None and SIDEDOOR_HOME set; every reader's packet; send-time re-checks;
a Needs-you file kept as a supporting document; and a file control answered with a matching document,
checked by the judge, falling back to the FILE card when none fits.
"""
import hashlib
import io
import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import applications
import supporting_docs
import user_profile
import user_uploads

DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))
if DEPENDENCIES:
    from fastapi.testclient import TestClient
    import dashboard
    import test_applications_e2e as fixtures
    import test_owner_questions as owner_questions
    from test_file_controls import FileModel, control
    from test_answering_agent import PACKET_MARKER, entry
    from answering_fixtures import is_judge_prompt, judge_reply

CERTIFICATE = "AWS Certified Solutions Architect - Associate. Issued 2024. Valid to 2027. Holder Alex Example."
PORT = 47851
SECRET = "test-token-value"
ORIGIN = {"origin": f"http://127.0.0.1:{PORT}"}
HTMX = dict(ORIGIN, **{"hx-request": "true"})


def docx(text):
    """A minimal Word file whose body is `text` (what resume_intake._docx_text reads)."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml",
                         '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                         "<w:body><w:p><w:r><w:t>" + text + "</w:t></w:r></w:p></w:body></w:document>")
    return buffer.getvalue()


def reader(config, text, file_name, transport=None):
    return {"name": "AWS Solutions Architect Associate certificate", "description": "issued 2024, valid to 2027",
            "claims": [{"text": "AWS Certified Solutions Architect - Associate", "tags": ["cloud"]}]}


def inline():
    """The background read runs at once in tests (S13 runs it on a thread in the app)."""
    return mock.patch.object(supporting_docs, "_start", lambda target: target())


class Home(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name) / "home"
        self.home.mkdir()
        environment = mock.patch.dict(os.environ, {user_profile.HOME_VARIABLE: str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)

    def add(self, file_name, text, **kwargs):
        with inline():
            return supporting_docs.add(file_name, docx(text), config={}, reader=reader, **kwargs)["document"]


class Storage(Home):
    def test_saved_at_once_then_named_in_the_background(self):
        started = []
        with mock.patch.object(supporting_docs, "_start", started.append):
            result = supporting_docs.add("aws-saa.docx", docx(CERTIFICATE), config={}, reader=reader)
        document = result["document"]
        # S13: usable at once under its file name, before any AI call.
        self.assertEqual((document["name"], document["reading"]), ("aws saa", "pending"))
        self.assertTrue(user_uploads.verify(supporting_docs.marker(document["id"])))
        started[0]()
        named = supporting_docs.get(document["id"])
        self.assertEqual((named["name"], named["description"], named["named_by"]),
                         ("AWS Solutions Architect Associate certificate", "issued 2024, valid to 2027", "ai"))
        self.assertEqual(named["claims"], [{"text": "AWS Certified Solutions Architect - Associate", "tags": ["cloud"]}])
        [read] = supporting_docs.context()
        self.assertIn(CERTIFICATE, read["text"])
        self.assertEqual((read["source"], read["sha256"]), ("supporting_document:" + document["id"], document["sha256"]))
        self.assertIsNone(supporting_docs.marker("0" * 16))

    def test_a_typed_name_is_kept_and_a_failed_read_keeps_the_file_name(self):
        typed = self.add("a.docx", CERTIFICATE, name="My AWS cert")
        self.assertEqual(supporting_docs.get(typed["id"])["name"], "My AWS cert")

        def broken(*unused, **ignored):
            raise TimeoutError
        with inline():
            failed = supporting_docs.add("pe_license.docx", docx("Professional Engineer license 123"), config={}, reader=broken)
        self.assertEqual((supporting_docs.get(failed["document"]["id"])["name"], failed["state"]), ("pe license", "READY"))

    def test_same_file_rules_as_the_resume_and_plain_copy(self):
        self.assertEqual(supporting_docs.add("x.txt", b"text")["reason"], supporting_docs.UNSUPPORTED)
        self.assertEqual(supporting_docs.add("x.pdf", b"")["reason"], supporting_docs.EMPTY)
        self.assertEqual(supporting_docs.add("x.pdf", b"0" * (supporting_docs.MAX_BYTES + 1))["reason"], supporting_docs.TOO_BIG)
        # S17: a file the reader cannot open gets the plain sentence, never the reader's error.
        self.assertEqual(supporting_docs.add("x.pdf", b"not a pdf")["reason"],
                         "Yoursidedoor could not open this file. Save it again as a PDF or .docx.")
        self.assertEqual(supporting_docs.load(), [])

    def test_a_missing_or_changed_file_is_left_out_of_every_reader(self):
        document = self.add("a.docx", CERTIFICATE)
        Path(document["path"]).write_bytes(b"changed")
        self.assertEqual((supporting_docs.context(), supporting_docs.catalog()), ([], []))   # S14
        self.assertTrue(supporting_docs.view()[0]["missing"])

    def test_removal_clears_answers_first_and_keeps_submitted_or_submitting_jobs(self):
        document = self.add("a.docx", CERTIFICATE)
        marker = json.dumps(supporting_docs.marker(document["id"]))
        database_path = self.home / "state" / "jobs.sqlite3"
        database_path.parent.mkdir()
        with sqlite3.connect(database_path) as database:
            database.execute("CREATE TABLE application_answers (job_key, field, semantic, value, source)")
            database.execute("CREATE TABLE application_jobs (job_key, state)")
            for key, state in (("open", "BLOCKED"), ("busy", "SUBMITTING"), ("done", "SUBMITTED")):
                database.execute("INSERT INTO application_jobs VALUES (?,?)", (key, state))
                database.execute("INSERT INTO application_answers VALUES (?,'cert','cert',?,'x')", (key, marker))
        with mock.patch("paths.database", lambda root=None, home=None: database_path):
            # S15: a database that cannot be written removes nothing.
            with mock.patch("sqlite3.connect", side_effect=sqlite3.OperationalError("locked")):
                self.assertEqual(supporting_docs.remove(document["id"]), supporting_docs.FAILED)
            self.assertTrue(Path(document["path"]).exists())
            self.assertIsNotNone(supporting_docs.get(document["id"]))
            self.assertEqual(supporting_docs.remove(document["id"]), supporting_docs.REMOVED)
        with sqlite3.connect(database_path) as database:
            kept = sorted(row[0] for row in database.execute("SELECT job_key FROM application_answers"))
        self.assertEqual(kept, ["busy", "done"])                       # S6/S18: submitting and submitted keep theirs
        self.assertTrue(Path(document["path"]).exists())               # S21: the submitting job still uploads it

    def test_a_submitting_jobs_file_is_kept_until_the_job_is_final(self):
        document = self.add("a.docx", CERTIFICATE)
        marker = supporting_docs.marker(document["id"])
        database_path = self.home / "state" / "jobs.sqlite3"
        database_path.parent.mkdir()
        with sqlite3.connect(database_path) as database:
            database.execute("CREATE TABLE application_answers (job_key, field, semantic, value, source)")
            database.execute("CREATE TABLE application_jobs (job_key, state)")
            database.execute("INSERT INTO application_jobs VALUES ('busy','SUBMITTING')")
            database.execute("INSERT INTO application_answers VALUES ('busy','cert','cert',?,'x')", (json.dumps(marker),))
        with mock.patch("paths.database", lambda root=None, home=None: database_path):
            self.assertEqual(supporting_docs.remove(document["id"]), supporting_docs.REMOVED)
            # S21: out of the list and every agent, but the submit still uploads it and passes its hash check.
            self.assertEqual((supporting_docs.load(), supporting_docs.context()), ([], []))
            user_uploads.verify_attachments({"cert": {"path": marker["user_file"], "sha256": marker["sha256"]}},
                                            {"cert": marker})
            self.assertEqual(supporting_docs.sweep(), [])
            self.assertTrue(Path(document["path"]).exists())
            with sqlite3.connect(database_path) as database:
                database.execute("UPDATE application_jobs SET state='SUBMITTED'")
            self.assertEqual(supporting_docs.sweep(), [document["path"]])
        self.assertFalse(Path(document["path"]).exists())

    def test_a_plain_removal_deletes_the_file(self):
        document = self.add("a.docx", CERTIFICATE)
        self.assertEqual(supporting_docs.remove(document["id"]), supporting_docs.REMOVED)   # S24
        self.assertFalse(Path(document["path"]).exists())
        self.assertFalse(Path(document["text_path"]).exists())

    def test_an_attempt_that_ends_unsubmitted_never_reuses_the_removed_file(self):
        document = self.add("a.docx", CERTIFICATE)
        marker = supporting_docs.marker(document["id"])
        database_path = self.home / "state" / "jobs.sqlite3"
        database_path.parent.mkdir()
        with sqlite3.connect(database_path) as database:
            database.execute("CREATE TABLE application_answers (job_key, field, semantic, value, source)")
            database.execute("CREATE TABLE application_jobs (job_key, state)")
            database.execute("INSERT INTO application_jobs VALUES ('busy','SUBMITTING')")
            database.execute("INSERT INTO application_answers VALUES ('busy','cert','cert',?,'x')", (json.dumps(marker),))
        question = {"semantic": "cert", "answer_type": "file", "control": "file", "id": "cert", "label": "Cert"}
        with mock.patch("paths.database", lambda root=None, home=None: database_path):
            supporting_docs.remove(document["id"])
            # S23 a: a new attempt never uploads it, even before its answer is cleared.
            with self.assertRaisesRegex(ValueError, user_uploads.CHANGED):
                user_uploads.attachments([question], {applications.question_field(question): marker})
            with sqlite3.connect(database_path) as database:
                self.assertEqual(supporting_docs.clear_removed_answers(database), [])   # still submitting: kept
                database.execute("UPDATE application_jobs SET state='QUEUED'")          # closed, not submitted
                self.assertEqual(supporting_docs.clear_removed_answers(database), [("busy", "cert")])
            self.assertEqual(supporting_docs.sweep(), [document["path"]])
        self.assertFalse(Path(document["path"]).exists())

    def test_a_sweep_before_the_next_cycle_still_clears_the_stale_answer(self):
        document = self.add("a.docx", CERTIFICATE)
        marker = supporting_docs.marker(document["id"])
        database_path = self.home / "state" / "jobs.sqlite3"
        database_path.parent.mkdir()
        with sqlite3.connect(database_path) as database:
            database.execute("CREATE TABLE application_answers (job_key, field, semantic, value, source)")
            database.execute("CREATE TABLE application_jobs (job_key, state)")
            database.execute("INSERT INTO application_jobs VALUES ('busy','SUBMITTING')")
            database.execute("INSERT INTO application_answers VALUES ('busy','cert','cert',?,'x')", (json.dumps(marker),))
        with mock.patch("paths.database", lambda root=None, home=None: database_path):
            supporting_docs.remove(document["id"])
            with sqlite3.connect(database_path) as database:
                database.execute("UPDATE application_jobs SET state='QUEUED'")       # closed without submitting
            self.assertEqual(supporting_docs.sweep(), [document["path"]])           # the sweep runs first
        with sqlite3.connect(database_path) as database:
            self.assertEqual(database.execute("SELECT COUNT(*) FROM application_answers").fetchone()[0], 0)
            # A stale answer the sweep missed (its path already gone from the list) is cleared too.
            database.execute("INSERT INTO application_answers VALUES ('busy','cert','cert',?,'x')", (json.dumps(marker),))
            self.assertEqual(supporting_docs.clear_removed_answers(database), [("busy", "cert")])

    def test_the_service_cycle_sweeps_removed_files(self):
        import orchestrator

        class Stop(BaseException):
            pass
        calls = []

        def sweep(home=None, root=None):
            calls.append(root)
            raise Stop
        database = sqlite3.connect(":memory:")
        with mock.patch.object(supporting_docs, "sweep", sweep), self.assertRaises(Stop):
            orchestrator.service_cycle(self.home, {}, database)                    # S23 b
        self.assertEqual(calls, [self.home])

    def test_routing_skips_claims_of_removed_documents(self):
        import pipeline_routing
        import research_workflow
        document = self.add("a.docx", CERTIFICATE)
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        research_workflow.initialize(database)
        [claim_id] = research_workflow.register_document_claims(database)
        row = database.execute("SELECT * FROM rw_claims WHERE id=?", (claim_id,)).fetchone()
        self.assertFalse(pipeline_routing._stale_document_claim(row, supporting_docs))
        supporting_docs.remove(document["id"])
        self.assertTrue(pipeline_routing._stale_document_claim(row, supporting_docs))   # S25: no REVIEW item

    def test_routing_accepts_a_current_document_claim_and_refuses_a_removed_one(self):
        import pipeline_routing
        import research_workflow
        document = self.add("a.docx", CERTIFICATE)
        database = sqlite3.connect(":memory:")
        database.row_factory = sqlite3.Row
        research_workflow.initialize(database)
        [claim_id] = research_workflow.register_document_claims(database)
        row = database.execute("SELECT * FROM rw_claims WHERE id=?", (claim_id,)).fetchone()
        claim = pipeline_routing._claim(database, row, "f" * 64)          # S22: no designated-résumé refusal
        self.assertEqual(claim["source"], "supporting_document:" + document["id"])
        supporting_docs.remove(document["id"])
        with self.assertRaisesRegex(ValueError, supporting_docs.CHANGED):
            pipeline_routing._claim(database, row, "f" * 64)

    def test_send_time_checks_and_outreach_records_every_document(self):
        first, second = self.add("a.docx", CERTIFICATE), self.add("b.docx", "Reference letter")
        carried = supporting_docs.context()
        recorded = supporting_docs.cited(carried)                     # S7: every document in the packet
        self.assertEqual(set(recorded), {first["id"], second["id"]})
        self.assertTrue(supporting_docs.rename(first["id"], "Renamed"))
        self.assertEqual(supporting_docs.changed(recorded), [])       # a rename is not a change
        self.add("c.docx", "Transcript")
        self.assertEqual(supporting_docs.changed(carried), [])        # a document added later never counts
        supporting_docs.remove(second["id"])
        self.assertEqual(supporting_docs.changed(recorded), [second["id"]])

    def test_a_reply_or_follow_up_written_from_a_removed_document_is_refused_at_send(self):
        import followup_execution
        import reply_execution
        document = self.add("a.docx", CERTIFICATE)
        request = {"supporting_documents": supporting_docs.context(), "job_scope": []}
        reply = object.__new__(reply_execution.Adapter)
        reply.database = None
        followup = object.__new__(followup_execution.FollowupAdapter)
        followup.database, followup.root = None, None
        saved = {"followup_context": {"candidate_resume": "R", "supporting_documents": request["supporting_documents"]}}
        supporting_docs.remove(document["id"])
        with mock.patch.object(reply_execution, "context", lambda *unused: (request, {}, None)):
            with self.assertRaisesRegex(ValueError, "REPLY_SUPPORTING_DOCUMENT_CHANGED"):
                reply.judgment_context({"purpose": "REPLY", "reply_task_id": "t"}, {}, None)
        with mock.patch.object(followup_execution, "judgment_context", lambda *unused: saved), \
                mock.patch.object(followup_execution.reply_resume, "context", lambda root=None: "R"):
            with self.assertRaisesRegex(ValueError, "FOLLOWUP_SUPPORTING_DOCUMENT_CHANGED"):
                followup.judgment_context({"purpose": "FOLLOWUP"}, {}, None)

    def test_document_claims_are_registered_current_and_refused_once_removed(self):
        import research_workflow
        import outreach_promotion
        document = self.add("a.docx", CERTIFICATE)
        database = sqlite3.connect(":memory:")
        research_workflow.initialize(database)
        [claim_id] = research_workflow.register_document_claims(database)
        [(found_id, claim)] = research_workflow.document_claims(database)
        self.assertEqual((found_id, claim["source"], claim["source_sha256"], claim["exact_excerpt"]),
                         (claim_id, "supporting_document:" + document["id"], document["sha256"],
                          "AWS Certified Solutions Architect - Associate"))
        supporting_docs.remove(document["id"])
        self.assertEqual(research_workflow.document_claims(database), [])
        with self.assertRaisesRegex(ValueError, supporting_docs.CHANGED):
            outreach_promotion._require(not supporting_docs.changed({document["id"]: claim["source_sha256"]}),
                                        supporting_docs.CHANGED)

    def test_trim_leaves_out_supporting_text_first_and_marks_it(self):
        self.add("a.docx", "A" * 5000)
        self.add("b.docx", "B" * 100)
        documents = supporting_docs.context()
        left_out = supporting_docs.trim(documents, lambda: sum(len(d["text"] or "") for d in documents) > 1000)
        self.assertEqual(len(left_out), 1)
        big = next(d for d in documents if d["id"] == left_out[0])
        self.assertEqual((big["text"], big["text_left_out_for_size"]), (None, True))

    def test_reply_input_trims_supporting_text_before_the_resume(self):
        import reply_worker
        request = {"candidate_resume": {"text": "R" * 3000},
                   "supporting_documents": [{"id": "d1", "text": "S" * 1000}]}
        with mock.patch.object(reply_worker, "MAX_INPUT_BYTES", 3500):
            trimmed, prompt = reply_worker.fit("T", request)
        self.assertIsNotNone(prompt)
        self.assertEqual(trimmed["candidate_resume"]["text"], "R" * 3000)
        self.assertIsNone(trimmed["supporting_documents"][0]["text"])
        self.assertIn("supporting_documents.d1.text", trimmed["context_trimmed_for_size"]["left_out"])

    def test_no_documents_means_unchanged_packets_prompts_and_schemas(self):
        import answering_agent
        import resources
        job = {"job_key": "j", "employer": "e", "requisition": "r"}
        packet = answering_agent.build_packet(job, [], {"answers": {}}, {}, None)
        self.assertNotIn("supporting_documents", packet)                 # S16
        self.assertEqual(answering_agent.prompt_for(None, packet),
                         resources.read_text(answering_agent.PROMPT_FILE) + answering_agent.PACKET_MARKER
                         + json.dumps(packet, sort_keys=True, ensure_ascii=False))
        self.assertEqual(answering_agent.answer_schema_text(False), resources.read_text(answering_agent.SCHEMA_FILE))
        import reply_worker
        self.assertNotIn("supporting_documents", reply_worker.prompt_template())
        # With a document: the key, the rules and the extra schema role.
        self.add("a.docx", CERTIFICATE + " " + "x" * 3000)
        packet = answering_agent.build_packet(job, [], {"answers": {}}, {}, None)
        self.assertIn(CERTIFICATE, packet["supporting_documents"][0]["text"])
        self.assertIn("## Supporting documents", answering_agent.prompt_for(None, packet))
        self.assertIn("supporting_document_id", answering_agent.answer_schema_text(True))
        with mock.patch.object(answering_agent, "MAX_PACKET_BYTES", len(json.dumps(packet)) - 1000):
            packet = answering_agent.build_packet(job, [], {"answers": {}}, {}, None)
        self.assertIsNone(packet["supporting_documents"][0]["text"])
        self.assertIn("supporting_documents_trimmed_for_size", packet)

    def test_research_input_trims_documents_to_its_bound(self):
        import orchestrator
        self.assertEqual(orchestrator.RESEARCH_PROMPT_BYTES, 600 * 1024)
        context = {"supporting_documents": [{"id": "d", "text": "x" * 2000}]}
        left_out = supporting_docs.trim(context["supporting_documents"],
                                        lambda: len(json.dumps(context)) > 1000)
        self.assertEqual(left_out, ["d"])


@unittest.skipUnless(DEPENDENCIES, "dashboard dependencies not installed")
class EntryPoint(Home):
    """Settings and Setup through the app's own entry point with its defaults (home=None)."""

    def setUp(self):
        super().setUp()
        root = self.home.parent / "root"
        root.mkdir()
        app = dashboard.create_app(SECRET, PORT, home=None, root=root, config={},
                                   browser=mock.Mock(is_open=lambda: False), relay_url="https://relay.test")
        self.client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        self.client.get("/", params={"t": SECRET})

    def test_settings_add_rename_remove_and_missing(self):
        page = self.client.get("/settings").text
        self.assertIn('id="documents"', page)
        self.assertIn("Supporting documents", page)
        with inline(), mock.patch.object(supporting_docs, "read_document", reader):
            response = self.client.post("/supporting-documents/add", headers=HTMX,
                                        data={"back": "/settings#documents", "name": ""},
                                        files={"file": ("aws-saa.docx", docx(CERTIFICATE), "application/octet-stream")})
        self.assertEqual(response.status_code, 200)
        self.assertIn("Added: aws saa. Yoursidedoor is reading it to name it.", response.text)
        [document] = supporting_docs.load()
        self.assertEqual(document["name"], "AWS Solutions Architect Associate certificate")
        self.assertEqual(Path(document["path"]).parent, self.home / supporting_docs.DIRECTORY)
        self.assertEqual(self.client.get("/supporting-documents/%s/file" % document["id"]).status_code, 200)
        response = self.client.post("/supporting-documents/rename", headers=HTMX,
                                    data={"id": document["id"], "name": "AWS cert", "back": "/settings#documents"})
        self.assertIn("AWS cert", response.text)
        Path(document["path"]).unlink()                                  # S14: shown missing, with Remove
        page = self.client.get("/settings").text
        self.assertIn("is missing or was changed on this computer", page)
        self.assertIn('action="/supporting-documents/remove"', page)
        response = self.client.post("/supporting-documents/remove", headers=HTMX,
                                    data={"id": document["id"], "back": "/settings#documents"})
        self.assertIn("Removed.", response.text)
        self.assertEqual(supporting_docs.load(), [])
        response = self.client.post("/supporting-documents/add", headers=ORIGIN, data={"back": "/settings#documents"},
                                    files={"file": ("x.txt", b"text", "text/plain")})
        self.assertEqual((response.status_code, response.headers["location"]), (303, "/settings#documents"))

    def test_setup_resume_step_offers_them_and_the_reading_poll_leaves_them_alone(self):
        import setup_steps
        setup_steps.record(None, "openrouter", "done", "Key saved.")
        number = setup_steps.NUMBER["resume"]
        response = self.client.get("/setup/step/%d" % number, headers=HTMX)
        self.assertIn("Supporting documents (optional)", response.text)
        self.assertIn('action="/supporting-documents/add"', response.text)
        self.assertIn('value="/setup#step-3"', response.text)
        self.assertNotEqual(setup_steps.progress(None)["state"]["steps"].get("resume", {}).get("status"), "done")
        # S4: while the résumé is read, the poll swaps only #resume-part and carries no documents form.
        setup_steps._reads.add("r")                                     # a read this process is running
        self.addCleanup(setup_steps._reads.discard, "r")
        setup_steps.record(None, "resume", "reading", "Reading...", read_id="r")
        step = self.client.get("/setup/step/%d" % number, headers=HTMX).text
        self.assertIn('hx-target="#resume-part"', step)
        poll = self.client.get("/setup/resume/status?open=1&part=1", headers=HTMX).text
        self.assertIn('id="resume-part"', poll)
        self.assertNotIn("supporting-documents/add", poll)


if DEPENDENCIES:
    class DocumentModel(FileModel):
        """The answering AI picking a supporting document by id for the named semantics; its judge refuses
        the picks for the semantics in `refuse` (a document of the wrong kind)."""

        def __init__(self, picks=None, refuse=(), **kwargs):
            super().__init__(**kwargs)
            self.picks, self.refuse = picks or {}, set(refuse)

        def __call__(self, prompt):
            if is_judge_prompt(prompt):
                def decide(item, packet):
                    if item["question"]["semantic"] in self.refuse:
                        return ("CANNOT_ANSWER", "That document is not the one this control asks for.", None, True)
                    return "ACCEPT"
                return judge_reply(prompt, decide)
            packet = json.loads(prompt.split(PACKET_MARKER, 1)[1])
            if not any(question["semantic"] in self.picks for question in packet["questions"]):
                return super().__call__(prompt)
            self.packets.append(packet)
            answers = []
            for question in packet["questions"]:
                if question["semantic"] in self.picks:
                    answers.append(entry(question, file_role="supporting_document", status="ANSWERED", value=None,
                                         unknown_reason=None, supporting_document_id=self.picks[question["semantic"]],
                                         derivation="fixture: the matching supporting document"))
                else:
                    answers.append(entry(question, unknown_reason="The packet does not record this."))
            return json.dumps({"packet_sha256": packet["packet_sha256"], "answers": answers})


@unittest.skipUnless(DEPENDENCIES, "dashboard dependencies not installed")
class Applications(owner_questions.OwnerQuestions if DEPENDENCIES else unittest.TestCase):
    # Only this class's own tests (the inherited end-to-end tests run in their own module).
    def run(self, result=None):
        if self._testMethodName not in type(self).__dict__:
            return result
        return super().run(result)

    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, supporting_docs.folder(), True)   # the shared example home stays clean

    def document(self):
        with inline():
            return supporting_docs.add("aws-saa.docx", docx(CERTIFICATE), config={}, reader=reader)["document"]

    def saved(self, key, field):
        row = self.database.execute("SELECT value,source FROM application_answers WHERE job_key=? AND field=?",
                                    (key, field)).fetchone()
        return (json.loads(row[0]), row[1]) if row else None

    def test_owner_an_optional_certification_upload_gets_the_matching_document_no_card(self):
        document = self.document()
        question = control("certifications_upload", "Upload certifications (optional)", required=False)
        field = applications.question_field(question)
        key = self.discover(fixtures.role("Hooli", "hooli-sd"))
        self.form({"hooli": [question]})
        model = DocumentModel(picks={"certifications_upload": document["id"]})
        self.run_cycle(model)
        self.assertEqual(self.pending(key), [])
        self.assertEqual(self.job(key)["state"], "SUBMITTED")
        self.assertEqual(model.packets[0]["supporting_documents"][0]["name"], supporting_docs.get(document["id"])["name"])
        [submission] = self.submissions()
        attached = submission["attachments"][field]
        self.assertEqual((attached["path"], attached["sha256"], attached["user_supplied"]),
                         (document["path"], document["sha256"], True))
        value, source = self.saved(key, field)
        self.assertTrue(source.startswith("ai-supporting-document:" + document["id"]), source)

    def test_owner_the_judge_refuses_a_document_picked_for_a_cover_letter(self):
        document = self.document()
        question = control("cover_letter_upload", "Cover letter*")
        field = applications.question_field(question)
        key = self.discover(fixtures.role("Initech", "initech-sd"))
        self.form({"initech": [question]})
        self.run_cycle(DocumentModel(picks={"cover_letter_upload": document["id"]}, refuse={"cover_letter_upload"}))
        self.assertEqual(self.submissions(), [])
        self.assertIsNone(self.saved(key, field))                          # S5 a: nothing attached unreviewed
        [decision] = self.pending(key)
        self.assertEqual(decision["answer_type"], "file")

    def test_owner_an_unknown_document_id_on_a_required_field_attaches_nothing(self):
        self.document()
        question = control("certificate_upload", "Certificate*")
        field = applications.question_field(question)
        key = self.discover(fixtures.role("Umbrella", "umbrella-sd"))
        self.form({"umbrella": [question]})
        self.run_cycle(DocumentModel(picks={"certificate_upload": "0" * 16}))
        self.assertEqual(self.submissions(), [])
        self.assertIsNone(self.saved(key, field))
        self.assertEqual(self.pending(key), [])                            # the AI's to retry, never a card
        self.assertTrue(self.job(key)["blocker"].startswith("ANSWERING_RETRY:"), self.job(key)["blocker"])

    def test_owner_a_stale_answer_to_a_swept_document_is_answered_again_not_exhausted(self):
        document = self.document()
        question = control("certificate_upload", "Certificate*")
        field = applications.question_field(question)
        key = self.discover(fixtures.role("Umbrella", "umbrella-sweep"))
        self.form({"umbrella": [question]})
        gone = str(supporting_docs.folder() / "0123456789abcdef.docx")             # removed and already swept
        with self.database:
            self.database.execute("INSERT INTO application_answers VALUES (?,?,?,?,?)", (
                key, field, "certificate_upload",
                json.dumps({"user_file": gone, "sha256": "a" * 64, "file_name": "old.docx"}), "ai-supporting-document:x"))
        self.run_cycle(DocumentModel(picks={"certificate_upload": document["id"]}))
        self.assertEqual(self.job(key)["state"], "SUBMITTED")
        [submission] = self.submissions()
        self.assertEqual(submission["attachments"][field]["path"], document["path"])

    def test_owner_no_matching_document_raises_the_file_card_and_the_upload_is_kept(self):
        self.document()
        question = control("pe_license", "PE license*")
        key = self.discover(fixtures.role("Vandelay", "vandelay-sd"))
        self.form({"vandelay": [question]})
        self.run_cycle(FileModel(roles={"pe_license": ("other", "UNKNOWN")}))
        [decision] = self.pending(key)
        self.assertEqual(decision["answer_type"], "file")
        with inline(), mock.patch.object(supporting_docs, "read_document", lambda *unused, **ignored: {
                "name": "Professional Engineer license", "description": "state of Texas", "claims": []}):
            response = self.client.post("/approvals/questions/answer", headers=owner_questions.ORIGIN,
                                        data={"decision_id": decision["id"], "payload_hash": decision["payload_hash"]},
                                        files={"file": ("pe.docx", docx("Professional Engineer license 12345"),
                                                        "application/octet-stream")})
        self.assertIn("It is also in Settings, under Supporting documents.", response.text)
        self.assertEqual(self.pending(key), [])
        self.assertIn("Professional Engineer license", [record["name"] for record in supporting_docs.load()])


if __name__ == "__main__":
    unittest.main()
