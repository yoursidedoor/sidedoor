"""The wall's own site (owner's picks S1 a and S2 a, 2026-12-29), from the real run of job nvidia:jr2025165: a
posting found on one site whose Apply led to the employer's own site, which asked for the sign-in there.

S1: Sidedoor's sign-in step and the wait are for the site where the wall was met (the session's recorded
`observed_origin`), not the posting's; the step starts on that page; a job posted on the posting's site is
not held behind it. S2: the Failures page lists each sign-in step that did not get the job through (ended
not signed in, or said it got in and the job met the same site's sign-in again), with its own session's Logs
link; the job's card links that log too. Through the product's own consume and the dashboard's own app.
"""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import importlib.util
import json
import unittest
from unittest import mock

import access_outcomes
import access_step
import applications
import setup_steps
import site_sessions
import user_step
from test_access_step_e15_t8 import Case, WALL
from tests.test_dashboard_overview import CONFIG, PORT, SECRET, finished_home

DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))
if DEPENDENCIES:
    from fastapi.testclient import TestClient

    import dashboard

POSTING_SITE = "jobs.ashbyhq.com"                         # the Fixture's posting (LinkedIn in the real run)
WALL_ORIGIN = "https://nvidia.wd5.myworkdayjobs.com"
WALL_SITE = "nvidia.wd5.myworkdayjobs.com"


class WallSite(Case):
    origin = WALL_ORIGIN

    def request(self, session):
        """As the product's: the read's result carries the origin its browser last showed
        (`application_browser.normalize` writes it from the trace; written here as it would be)."""
        original = applications.hold_access_block

        def hold(database, job, code, action, now, config=None, result=None, mailbox=None):
            if isinstance(result, dict) and self.origin and not self.stepping:
                result = dict(result, observed_origin=self.origin)
            return original(database, job, code, action, now, config, result, mailbox)
        with mock.patch.object(applications, "hold_access_block", hold):
            return super().request(session)

    stepping = False

    def step(self, *arguments, **keywords):
        self.stepping = True    # the step's own request reports no page (`access_step.stop_result`)
        try:
            return super().step(*arguments, **keywords)
        finally:
            self.stepping = False

    def rows(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM %s ORDER BY id" % access_step.TABLE)]

    def other_job(self, url, role):
        with self.db:
            key = applications.ingest(self.db, {"company": "Synthetic Company", "role": role, "url": url,
                                                "requisition_id": role.replace(" ", "-")}, applications.stamp())
        return dict(self.db.execute("SELECT * FROM application_jobs WHERE job_key=?", (key,)).fetchone())

    def nvidia_shape(self):
        """Wall on the employer's site, Sidedoor's step there says it signed in, the next read meets it again."""
        summary, code, verdict = self.meet_wall()
        self.assertEqual(verdict, access_step.PLANNED)
        self.assertEqual([(row["site"], row["origin"]) for row in self.rows()], [(WALL_SITE, WALL_ORIGIN)])
        self.page.url = WALL_ORIGIN + "/login"
        summary, code, verdict = self.step(None, {"outcome": "SIGNED_IN", "sign_up_submitted": False})
        self.assertEqual(verdict, access_step.PLANNED)
        asked = json.loads((self.directory / "request.json").read_text())
        self.assertEqual((asked["payload"]["url"], asked["access"]["site"]), (WALL_ORIGIN, WALL_SITE))
        self.assertEqual(self.configs[-1][site_sessions.CONFIG_KEY], WALL_SITE)
        self.assertEqual(self.meet_wall()[2], "WAITING")
        return access_outcomes.open_wait(self.db, self.fixture.key)

    def test_the_step_and_the_wait_are_for_the_site_where_the_wall_was_met(self):
        wait = self.nvidia_shape()
        self.assertEqual((wait["host"], wait["origin"]), (WALL_SITE, WALL_ORIGIN))
        self.assertEqual([(row["site"], row["outcome"]) for row in self.rows()], [(WALL_SITE, "SIGNED_IN")])
        # The user's own step on the card still opens the job's own address (never a page a session reported).
        self.assertEqual(user_step._page(self.db, self.fixture.key)[:2], ("https://%s/synthetic/role-123" % POSTING_SITE, POSTING_SITE))
        # A job posted on the posting's site is not held behind the employer's sign-in; one posted there is.
        now = applications.stamp()
        with self.db:
            self.assertFalse(access_outcomes.wait_on_host(self.db, self.other_job("https://%s/synthetic/role-456" % POSTING_SITE,
                                                                                  "Senior Engineer 456"), now))
            self.assertTrue(access_outcomes.wait_on_host(self.db, self.other_job(WALL_ORIGIN + "/en-US/careers/job/role-789",
                                                                                 "Senior Engineer 789"), now))

    def test_a_step_that_did_not_get_in_is_answered_on_its_own_site(self):
        self.meet_wall()
        self.page.url = WALL_ORIGIN + "/login"
        summary, code, verdict = self.step(None, {"outcome": "SIGN_IN_REFUSED", "sign_up_submitted": False})
        self.assertEqual(verdict, "WAITING")
        self.assertEqual(access_outcomes.open_wait(self.db, self.fixture.key)["host"], WALL_SITE)
        self.assertEqual(len(self.rows()), 1)   # no second step planned on the posting's site

    def test_with_no_origin_recorded_the_posting_site_is_used_as_before(self):
        self.origin = None
        self.meet_wall()
        self.assertEqual([(row["site"], row["origin"]) for row in self.rows()], [(POSTING_SITE, None)])

    # --- S2: what the dashboard shows ------------------------------------------------------------------
    def client(self):
        home = self.fixture.root / "dashboard-home"
        finished_home(home)
        patch = mock.patch.object(setup_steps, "chrome_path", return_value="/chrome")
        patch.start()
        self.addCleanup(patch.stop)
        app = dashboard.create_app(SECRET, PORT, home=home, root=self.fixture.root, config=CONFIG,
                                   browser=mock.Mock(is_open=lambda: False), relay_url="https://relay.test")
        client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        client.get("/", params={"t": SECRET})
        return client

    def logs_link(self):
        session = self.rows()[-1]["session"]
        self.assertTrue((self.fixture.root / "reports" / "application-browser" / session / "access").is_dir())
        return "dir:application-browser/%s/access" % session

    @unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
    def test_failures_lists_a_step_that_said_it_got_in_and_the_wall_came_back_with_its_log(self):
        self.nvidia_shape()
        client, link = self.client(), self.logs_link()
        page = client.get("/failures").text
        self.assertIn("Yoursidedoor signed in on %s, but the site asked for the sign-in again." % WALL_SITE, page)
        self.assertIn("The application waits for you to sign in. Its card is on Approvals.", page)
        self.assertIn("run=" + link.replace(":", "%3A").replace("/", "%2F"), page)
        shown = client.get("/failures", params={"run": link})
        self.assertEqual(shown.status_code, 200)
        self.assertIn("Yoursidedoor&#39;s sign-in, session", shown.text)
        # The job's card links the same log.
        with mock.patch.object(access_outcomes, "resolver_available", return_value=True):
            approvals = client.get("/approvals").text
        self.assertIn("See the log of Yoursidedoor&#39;s sign-in", approvals)
        self.assertIn("run=" + link.replace(":", "%3A").replace("/", "%2F"), approvals)

    @unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
    def test_failures_lists_a_step_that_ended_not_signed_in_with_its_log(self):
        self.meet_wall()
        self.page.url = WALL_ORIGIN + "/login"
        self.step(None, {"outcome": "SIGN_IN_REFUSED", "sign_up_submitted": False})
        client, link = self.client(), self.logs_link()
        page = client.get("/failures").text
        self.assertIn("Yoursidedoor could not sign in on %s." % WALL_SITE, page)
        self.assertIn("run=" + link.replace(":", "%3A").replace("/", "%2F"), page)
        self.assertEqual(client.get("/failures/details.zip", params={"run": link}).status_code, 200)

    @unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
    def test_a_step_that_got_the_job_through_is_not_a_failure(self):
        self.meet_wall()
        self.page.url = WALL_ORIGIN + "/login"
        self.step(None, {"outcome": "SIGNED_IN", "sign_up_submitted": False})
        self.assertNotIn("Yoursidedoor signed in on", self.client().get("/failures").text)


if __name__ == "__main__":
    unittest.main()
