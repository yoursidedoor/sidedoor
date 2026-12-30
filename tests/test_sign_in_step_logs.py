"""Owner's pick G1 a (2026-12-29): every run of Sidedoor's own sign-in step has its own row in "What Sidedoor did",
titled as the application rows are ("Application · Company, Role · sign-in", "sign-up" or "profile"), what happened
in plain words as its outcome, with its scrubbed log view and its Download, findable with the search and job filter."""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import io
import json
import unittest
import zipfile
from unittest import mock

import access_step
import applications
import failures_page
import log_downloads
import test_dashboard_failures as pages
import test_log_operations as operations

KEY = operations.KEY
SITE = "nvidia.wd5.myworkdayjobs.com"
ROLE = "Senior System Software Engineer - Dynamo-Triton Inference Server"


class SignInStepLogs(unittest.TestCase):
    get = pages.FailuresPageTest.get
    tearDown = pages.FailuresPageTest.tearDown
    folder = operations.LogOperationsTest.folder
    rows = operations.LogOperationsTest.rows
    labelled = operations.LogOperationsTest.labelled
    searched = operations.LogOperationsTest.searched
    job = operations.LogOperationsTest.job

    def setUp(self):
        operations.LogOperationsTest.setUp(self)
        self.job("nv", "Nvidia", ROLE)
        access_step.initialize(self.database)

    def step(self, session, outcome, ended, kind=access_step.ACCESS, reset=False, sign_up=False):
        step = access_step.plan(self.database, "nv", SITE, kind, ended)
        self.database.execute(f"UPDATE {access_step.TABLE} SET state='DONE',outcome=?,ended_at=?,session=? WHERE id=?",
                              (outcome, ended, session, step))
        applications.event(self.database, "nv", access_step.FINISHED_EVENT,
                           {"site": SITE, "kind": kind, "outcome": outcome, "reset_password_typed": reset,
                            "sign_up_submitted": sign_up}, ended)
        self.folder("application-browser", session, {"summary.json": "{}", "access/trace.jsonl": '{"step": 1}\n',
                                                     "access/stderr.log": "key " + KEY + "\n"})

    def test_each_sign_in_step_run_is_a_row_with_its_log_and_download(self):
        self.step("request-aaaa1", "SIGNED_IN", "2026-12-29T10:00:00+00:00")
        self.step("request-bbbb2", "ACCOUNT_CREATED", "2026-12-29T11:00:00+00:00", sign_up=True)
        self.step("request-cccc3", "SIGN_IN_REFUSED", "2026-12-29T12:00:00+00:00")
        self.step("request-dddd4", "SIGNED_IN", "2026-12-29T13:00:00+00:00", reset=True)
        self.step("request-eeee5", "PROFILE_COMPLETED", "2026-12-29T14:00:00+00:00", kind=access_step.PROFILE)
        # Opening the emailed confirmation after a sign-up finishes the account: a sign-up row (review L2).
        self.step("request-ffff6", "SIGNED_IN", "2026-12-29T15:00:00+00:00", kind=access_step.CONFIRM)
        rows = {row["id"]: row for row in self.rows()}
        title = "Application · Nvidia, %s · %%s" % ROLE
        expected = {
            "request-aaaa1": (title % "sign-in", "Signed in on %s" % SITE),
            "request-bbbb2": (title % "sign-up", "Account created on %s" % SITE),
            "request-cccc3": (title % "sign-in", "Could not sign in on %s" % SITE),
            "request-dddd4": (title % "sign-in", "Signed in on %s after a password reset" % SITE),
            "request-eeee5": (title % "profile", "Filled in the site's profile on %s" % SITE),
            "request-ffff6": (title % "sign-up", "Signed in on %s" % SITE)}
        for session, (label, outcome) in expected.items():
            row = rows["dir:application-browser/%s/access" % session]
            self.assertEqual((row["label"], row["outcome"]), (label, outcome))
            self.assertEqual((row["kind"], row["component"], row["job"]), ("application", "applications", "nv"))
            self.assertEqual(sorted(item["name"] for item in row["files"]), ["stderr.log", "trace.jsonl"])
        # Found with the list's own search and job filter.
        self.assertEqual(len([row for row in self.rows(find="dynamo-triton signed") if row.get("step")]), 3)
        self.assertEqual(len([row for row in self.rows(job="nv") if row.get("step")]), 6)
        self.database.commit()
        with mock.patch.object(failures_page, "_redaction_complete", return_value=True):
            page = self.searched("nvidia")
            self.assertIn(title % "sign-up", page.text)
            self.assertIn("Account created on %s" % SITE, page.text)
            self.assertIn(failures_page.run_href("dir", "application-browser/request-aaaa1/access"), page.text)
            view = self.get("/failures", run="dir:application-browser/request-cccc3/access")
            self.assertEqual(view.status_code, 200)
            self.assertIn(failures_page.STEP_FOLDER_WORDS.replace("'", "&#39;") % "request-cccc3", pages.text_of(view.text))
            self.assertNotIn(KEY, view.text)
            response = self.get("/failures/operation.zip", id="dir:application-browser/request-bbbb2/access")
        self.assertEqual(response.status_code, 200)
        archive = zipfile.ZipFile(io.BytesIO(response.content))
        self.assertEqual(sorted(archive.namelist()), sorted(
            ["index.txt"] + ["reports/application-browser/request-bbbb2/access/" + name for name in ("stderr.log", "trace.jsonl")]))
        self.assertNotIn(KEY, archive.read("reports/application-browser/request-bbbb2/access/stderr.log").decode())


if __name__ == "__main__":
    unittest.main()
