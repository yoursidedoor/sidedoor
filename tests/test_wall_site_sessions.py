"""Owner's picks Y1, Y2 (2026-12-29), the Nvidia shape: a posting found on one site whose wall is on another.

Y1: Sidedoor's step signs in on the wall's site and saves its session there; Chrome exits (session cookies
dropped); the job's next application read restores that site's session beside the posting's, and keeps
(captures and settles) it again. Y2: the user's own step on the card opens the job's own address, and Done
also saves the wall's site's session.

No browser: `Chrome` (tests/test_site_sessions.py) is a cookie jar that answers site_sessions' page code.
"""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME)
import asyncio
import io
import json
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import access_outcomes
import access_step
import application_browser
import browser_guard
import browser_runtime
import live_view
import site_sessions
import user_step
from manual_application_browser import Fixture, request_at, write_output
from test_site_sessions import SECRET, SITE, Chrome, Home, answer, cookie

WORKDAY = "nvidia.wd5.myworkdayjobs.com"
WORKDAY_ORIGIN = "https://" + WORKDAY


class SignInSites(Home):
    def step_signed_in(self, chrome):
        """Sidedoor's step got in on the workday site: its session is saved there (as `access_step.run` settles it)."""
        chrome.url = WORKDAY_ORIGIN + "/en-US/careers"
        chrome.jar.append(cookie("wd-session", SECRET, WORKDAY))
        self.assertGreaterEqual(site_sessions.save(WORKDAY, chrome.call, pending=True), 1)
        self.assertEqual(site_sessions.settle(WORKDAY, signed_in=True), "saved")
        chrome.exit()                                              # Chrome restarts: the session cookie is gone
        self.assertIsNone(chrome.value("wd-session"))

    def proxy(self, chrome, also):
        directory = Path(tempfile.mkdtemp(prefix="wall-site-guard-"))
        self.addCleanup(shutil.rmtree, directory, True)
        with mock.patch.object(browser_guard.subprocess, "Popen"):
            proxy = browser_guard.Proxy("inspect", ["node", "cli.js"], audit=directory / "guard.jsonl",
                                        stdin=io.StringIO(""), stdout=io.StringIO(), focus_keeper=False,
                                        clock=lambda: 1000.0, site_session=SITE, site_sessions_also=also)
        self.addCleanup(proxy.audit.close)
        proxy.child_call = lambda method, params: answer(chrome.call(params["arguments"]["code"]))
        proxy.to_child = lambda message: None
        return proxy

    def test_y1_the_application_session_restores_the_wall_sites_sign_in_after_chrome_restarts(self):
        chrome = Chrome(url="https://%s/synthetic/role-123" % SITE, jar=[cookie("sid", "posting", SITE)])
        self.assertEqual(site_sessions.save(SITE, chrome.call, pending=True), 1)
        self.assertEqual(site_sessions.settle(SITE, signed_in=True), "saved")
        self.step_signed_in(chrome)
        restored = []
        real = site_sessions.restore
        with mock.patch.object(site_sessions, "restore", side_effect=lambda site, call, **k: restored.append(site) or real(site, call, **k)):
            self.proxy(chrome, [WORKDAY]).handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(restored, [SITE, WORKDAY])
        self.assertEqual((chrome.value("wd-session"), chrome.value("sid")), (SECRET, "posting"))   # both back
        # The control: without the also-site the workday sign-in stays lost.
        chrome.exit()
        self.proxy(chrome, []).handle({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertIsNone(chrome.value("wd-session"))

    def test_y1_the_guard_is_told_the_also_sites_on_its_command_line(self):
        with tempfile.TemporaryDirectory() as directory:
            argv = browser_runtime.guard_command({site_sessions.CONFIG_KEY: SITE,
                                                  site_sessions.ALSO_CONFIG_KEY: [WORKDAY, SITE, "evil host; rm"]},
                                                 directory, "inspect")
            self.assertEqual([argv[i + 1] for i, word in enumerate(argv) if word == "--site-session-also"], [WORKDAY])


class Consume(unittest.TestCase):
    """Through the real `application_browser.consume`: the read is told the job's sign-in sites and keeps them."""

    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="wall-site-consume-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.fixture = Fixture(root / "fixture")
        self.addCleanup(self.fixture.database.close)
        site_sessions._reported.clear()
        site_sessions.before_session(SITE)
        with self.fixture.database:
            step = access_step.plan(self.fixture.database, self.fixture.key, WORKDAY, access_step.ACCESS, "2026-12-29T00:00:00+00:00")
            self.fixture.database.execute(f"UPDATE {access_step.TABLE} SET state='DONE',outcome='SIGNED_IN',seen=1 WHERE id=?", (step,))
        self.chrome = Chrome(url=WORKDAY_ORIGIN + "/en-US/careers/job/1", jar=[cookie("wd-session", SECRET, WORKDAY)])

    def test_y1_the_read_restores_and_keeps_the_wall_sites_session(self):
        self.assertEqual(access_step.signed_in_sites(self.fixture.database, self.fixture.key), [WORKDAY])
        request_id = self.fixture.queue("inspect")
        started = []

        def session(config, prompt, directory, timeout):
            started.append((config.get(site_sessions.CONFIG_KEY), config.get(site_sessions.ALSO_CONFIG_KEY)))
            for site in [config[site_sessions.CONFIG_KEY], *config[site_sessions.ALSO_CONFIG_KEY]]:
                site_sessions.save(site, self.chrome.call, pending=True)   # the guard's captures
            write_output(directory, request_at(directory), self.fixture.review())
        summary = application_browser.consume(self.fixture.root, self.fixture.database, self.fixture.config, request_id, session)
        self.assertEqual(summary["state"], "COMPLETE")
        self.assertEqual(started, [(SITE, [WORKDAY])])
        self.assertTrue(site_sessions.has(WORKDAY))                 # the refreshed sign-in is kept
        self.assertEqual(site_sessions._load(None)["pending"], {})  # no capture left behind

    def test_q1_a_sign_in_wall_on_the_wall_site_forgets_that_site_only(self):
        for site in (SITE, WORKDAY):   # both signed in earlier
            self.assertEqual(site_sessions.save(site, Chrome(url="https://%s/x" % site,
                                                             jar=[cookie("s", SECRET, site)]).call), 1)
        request_id = self.fixture.queue("inspect")
        wall = {"sign_in_offered": True, "account_site": WORKDAY_ORIGIN + "/en-US/careers",   # P1: sent on to a sign-in service
                "last_page_is_sign_in_service": True}

        def session(config, prompt, directory, timeout):
            write_output(directory, request_at(directory),
                         {"blocked": {"code": "AUTHENTICATION_REQUIRED", "next_action": "Sign in", "wall": wall}})
        summary = application_browser.consume(self.fixture.root, self.fixture.database, self.fixture.config, request_id, session)
        self.assertEqual(summary["state"], "COMPLETE")
        self.assertTrue(site_sessions.has(SITE))       # the posting site's good sign-in stays
        self.assertFalse(site_sessions.has(WORKDAY))   # the site that refused it is forgotten


class Pages(Home):
    def test_q2_the_wall_page_without_query_or_fragment_is_kept_and_carried_by_resend(self):
        self.assertEqual(access_outcomes.page_of("https://NVIDIA.wd5.myworkdayjobs.com/en-US/careers/login?token=t#f"),
                         "https://nvidia.wd5.myworkdayjobs.com/en-US/careers/login")
        self.assertEqual(access_outcomes.page_of("https://a.example.com/"), "https://a.example.com")
        import tests.test_dashboard_overview as overview
        root = Path(tempfile.mkdtemp(prefix="wall-page-"))
        self.addCleanup(shutil.rmtree, root, True)
        database = overview.database_with_schema(root)
        self.addCleanup(database.close)
        now = "2026-12-29T00:00:00+00:00"
        page = WORKDAY_ORIGIN + "/en-US/careers/login"
        with database:
            database.execute("INSERT INTO application_jobs(job_key,employer,requisition,payload,state,updated_at) "
                             "VALUES ('nv','nvidia','r',?,'QUEUED',?)",
                             (json.dumps({"url": "https://www.linkedin.com/jobs/view/1"}), now))
            access_outcomes.record(database, dict(database.execute("SELECT * FROM application_jobs").fetchone()),
                                   "AUTHENTICATION_REQUIRED", now, reason="SIGN_IN_EMAIL_MISSING",
                                   result={"blocked": {"code": "AUTHENTICATION_REQUIRED", "wall": {}},
                                           "observed_origin": WORKDAY_ORIGIN, "observed_page": page + "?code=1"})
            wait = access_outcomes.open_wait(database, "nv")
            self.assertEqual((wait["host"], wait["origin"]), (WORKDAY, page))
            access_step.resend(database, wait, now)
        step = database.execute(f"SELECT * FROM {access_step.TABLE} WHERE job_key='nv'").fetchone()
        self.assertEqual((step["kind"], step["site"], step["origin"]), (access_step.RESEND, WORKDAY, page))
        # The step's session starts on that page (`run`: the posting is on another site).
        seen = []

        def executor(worker, prompt, folder, timeout):
            seen.append(prompt)
            raise RuntimeError("no browser here")
        request = {"request_id": "q", "binding": "b", "payload": {"url": "https://www.linkedin.com/jobs/view/1", "job": {}}}
        with self.assertRaises(RuntimeError):
            access_step.run(database, {}, request, root / "run", 5, executor, dict(step), WORKDAY, now, root=root)
        self.assertIn(json.dumps(page)[1:-1], seen[0])
        self.assertNotIn("code=1", seen[0])

    def test_q7_the_starters_last_capture_reads_chrome_once_for_every_site(self):
        reads = []

        def read(endpoint, seconds):
            reads.append(endpoint)
            return [{"name": "s", "value": SECRET, "domain": SITE, "path": "/", "expires": -1},
                    {"name": "w", "value": SECRET, "domain": WORKDAY, "path": "/", "expires": -1}]
        with tempfile.TemporaryDirectory() as directory:
            self.assertTrue(browser_runtime.last_capture({site_sessions.CONFIG_KEY: SITE, site_sessions.ALSO_CONFIG_KEY: [WORKDAY]},
                                                         directory, "http://127.0.0.1:9222", 5, read=read))
        self.assertEqual(len(reads), 1)
        pending = site_sessions._load(None)["pending"]
        self.assertEqual(set(pending), {site_sessions._entry_key(SITE), site_sessions._entry_key(WORKDAY)})


class UserStep(Home):
    """Y2: Done on the card's own step also keeps the wall's site; the page opened is still the job's own."""

    def test_y2_done_saves_the_wall_sites_session_too(self):
        import tests.test_dashboard_overview as overview
        root = Path(tempfile.mkdtemp(prefix="wall-site-step-"))
        self.addCleanup(shutil.rmtree, root, True)
        database = overview.database_with_schema(root)
        self.addCleanup(database.close)
        url = "https://www.linkedin.com/jobs/view/4000000001"
        now = "2026-12-29T00:00:00+00:00"
        with database:
            database.execute("INSERT INTO application_jobs(job_key,employer,requisition,payload,state,updated_at) "
                             "VALUES ('nv','nvidia','r',?,'QUEUED',?)", (json.dumps({"company": "Nvidia", "url": url}), now))
            access_outcomes.record(database, dict(database.execute("SELECT * FROM application_jobs").fetchone()),
                                   "AUTHENTICATION_REQUIRED", now, reason="SIGN_IN", wall=(WORKDAY, WORKDAY_ORIGIN + "/login"))
        self.assertEqual(access_outcomes.open_wait(database, "nv")["host"], WORKDAY)
        live = {"database": lambda: overview.orchestrator.connect(root)}
        also = user_step._wall_sites(live, "nv", "linkedin.com")
        self.assertEqual(also, (WORKDAY,))
        view = live_view.LiveView(root=root, config={"browser_driver": {"profile": str(root / "profile")}},
                                  is_supported=lambda config: True)
        target = view.target(view.offer("nv", url, "sign_in", domain="linkedin.com", cleared="AUTHENTICATION_REQUIRED",
                                        also=also))
        self.assertEqual(target.url, url)                            # the job's own address, as before
        self.assertEqual(view.session_config(target)[site_sessions.ALSO_CONFIG_KEY], [WORKDAY])
        # The user signs in on the workday page the posting led to, then presses Done.
        chrome = Chrome(url=WORKDAY_ORIGIN + "/en-US/careers", jar=[cookie("li", "x", "linkedin.com"),
                                                                    cookie("wd-session", SECRET, WORKDAY)])
        for site in ("linkedin.com", WORKDAY):
            site_sessions.save(site, chrome.call, pending=True)    # the step's guard captures both
        session = types.SimpleNamespace(target=target, guard=object(), reason=live_view.DONE, settling=None)
        self.assertTrue(asyncio.run(view._settle(session)))
        self.assertTrue(site_sessions.has(WORKDAY))
        self.assertTrue(site_sessions.has("linkedin.com"))


if __name__ == "__main__":
    unittest.main()
