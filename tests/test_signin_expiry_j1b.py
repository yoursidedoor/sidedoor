"""J1b (owner pick J1 c, 2026-12-30), the Nvidia shape: Sidedoor's step got in on the Workday site and holds a
saved sign-in there; the site later ended the login, so the application's read meets "Sign In" again. The read
(or submit) holds `fill_saved_sign_in` for that site only, and is told to sign in again itself. It is never an
access step: no sign-up, reset, link or SSO tool, and not labelled ACCESS_STEP.
"""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME)
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import access_step
import application_browser
import browser_guard
import browser_runtime
import credentials
import saved_sign_ins
import site_sessions
from manual_application_browser import Fixture, request_at, write_output
from test_site_sessions import SITE

WORKDAY = "nvidia.wd5.myworkdayjobs.com"
OTHER = "other.example.com"
OTHERS = (saved_sign_ins.ACCESS_CONFIG_KEY, saved_sign_ins.CREATE_CONFIG_KEY, saved_sign_ins.RESET_CONFIG_KEY,
          browser_guard.SSO_CONFIG_KEY)


class Read(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp(prefix="j1b-"))
        self.addCleanup(shutil.rmtree, root, True)
        self.fixture = Fixture(root / "fixture")
        self.addCleanup(self.fixture.database.close)
        credentials.clear_cache()
        saved_sign_ins.remove_all()
        self.addCleanup(saved_sign_ins.remove_all)
        site_sessions._reported.clear()
        site_sessions.before_session(SITE)

    def got_in(self, site, ended):
        with self.fixture.database:
            step = access_step.plan(self.fixture.database, self.fixture.key, site, access_step.ACCESS, ended)
            self.fixture.database.execute(f"UPDATE {access_step.TABLE} SET state='DONE',outcome='SIGNED_IN',seen=1,"
                                          "ended_at=? WHERE id=?", (ended, step))

    def read(self, operation="inspect"):
        seen = []

        def session(config, prompt, directory, timeout):
            seen.append((dict(config), prompt))
            write_output(directory, request_at(directory), self.fixture.review())
        application_browser.consume(self.fixture.root, self.fixture.database, self.fixture.config,
                                    self.fixture.queue(operation), session)
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_the_read_holds_the_fill_for_the_site_it_got_into_and_nothing_else(self):
        self.got_in(WORKDAY, "2026-12-29T00:00:00+00:00")
        saved_sign_ins.add(WORKDAY, "me@example.com", "pw-not-shown", saved_sign_ins.SIDEDOOR)
        config, prompt = self.read()
        self.assertEqual(config[saved_sign_ins.CONFIG_KEY], WORKDAY)
        self.assertIs(config[browser_guard.RE_SIGN_IN_CONFIG_KEY], True)
        for key in OTHERS:
            self.assertNotIn(key, config)
        self.assertIn("fill_saved_sign_in", prompt)
        self.assertIn(WORKDAY, prompt.split("UNTRUSTED_REQUEST_JSON")[0])
        command = browser_runtime.guard_command(config, Path(tempfile.mkdtemp()), "inspect")
        self.assertEqual(browser_guard.held_step_tools(command), [browser_guard.SAVED_SIGN_IN_TOOL])
        self.assertIn("--re-sign-in", command)
        self.assertNotIn("--access-step", command)

    def test_no_saved_sign_in_holds_no_tool(self):
        self.got_in(WORKDAY, "2026-12-29T00:00:00+00:00")
        config, prompt = self.read()
        self.assertNotIn(saved_sign_ins.CONFIG_KEY, config)
        self.assertNotIn("fill_saved_sign_in", prompt)

    def test_a_pending_sign_in_only_holds_no_tool(self):
        self.got_in(WORKDAY, "2026-12-29T00:00:00+00:00")
        self.assertEqual(saved_sign_ins.pend(WORKDAY, "me@example.com", "pw-not-shown"), saved_sign_ins.SAVED)
        config, prompt = self.read()
        self.assertNotIn(saved_sign_ins.CONFIG_KEY, config)
        self.assertNotIn("fill_saved_sign_in", prompt)

    def test_a_saved_sign_in_for_a_site_the_job_never_got_into_is_not_used(self):
        saved_sign_ins.add(WORKDAY, "me@example.com", "pw-not-shown", saved_sign_ins.USER)
        config, prompt = self.read()
        self.assertNotIn(saved_sign_ins.CONFIG_KEY, config)

    def test_u2_a_site_the_user_signed_in_on_themselves_is_never_offered(self):
        self.got_in(WORKDAY, "2026-12-29T00:00:00+00:00")
        self.got_in(OTHER, "2026-12-29T02:00:00+00:00")
        for site in (WORKDAY, OTHER):
            saved_sign_ins.add(site, "me@example.com", "pw-not-shown", saved_sign_ins.SIDEDOOR)
        with self.fixture.database:
            access_step.user_signed_in(self.fixture.database, self.fixture.key, OTHER, "2026-12-29T03:00:00+00:00")
        self.assertEqual(application_browser.re_sign_in_site(self.fixture.database, self.fixture.key), WORKDAY)
        with self.fixture.database:
            access_step.user_signed_in(self.fixture.database, self.fixture.key, WORKDAY, "2026-12-29T04:00:00+00:00")
        config, prompt = self.read()
        self.assertNotIn(saved_sign_ins.CONFIG_KEY, config)
        self.assertNotIn("fill_saved_sign_in", prompt)

    def test_with_two_sites_the_latest_finished_step_s_site_is_chosen(self):
        self.got_in(WORKDAY, "2026-12-29T00:00:00+00:00")
        self.got_in(OTHER, "2026-12-29T02:00:00+00:00")
        self.got_in(WORKDAY, "2026-12-29T01:00:00+00:00")
        for site in (WORKDAY, OTHER):
            saved_sign_ins.add(site, "me@example.com", "pw-not-shown", saved_sign_ins.SIDEDOOR)
        self.assertEqual(application_browser.re_sign_in_site(self.fixture.database, self.fixture.key), OTHER)
        self.assertEqual(self.read()[0][saved_sign_ins.CONFIG_KEY], OTHER)


class Guard(unittest.TestCase):
    def proxy(self, **given):
        directory = Path(tempfile.mkdtemp(prefix="j1b-guard-"))
        self.addCleanup(shutil.rmtree, directory, True)
        with mock.patch.object(browser_guard.subprocess, "Popen"):
            proxy = browser_guard.Proxy("inspect", ["node", "cli.js"], audit=directory / "guard.jsonl",
                                        stdin=io.StringIO(""), stdout=io.StringIO(), focus_keeper=False,
                                        clock=lambda: 1000.0, saved_sign_in=WORKDAY, **given)
        self.addCleanup(proxy.audit.close)
        proxy.stop_file = directory / "stop.json"
        return proxy

    def yielded(self, proxy):
        with mock.patch.object(proxy, "stop_session") as stop, mock.patch.object(proxy, "log") as log:
            proxy.yield_turn()
        return stop.called, [call.kwargs for call in log.call_args_list]

    def test_a_re_sign_in_read_holds_only_the_fill_and_is_not_an_access_step(self):
        proxy = self.proxy(re_sign_in=True)
        held = proxy.offered() & set(browser_guard.STEP_TOOLS)
        self.assertEqual(held, {browser_guard.SAVED_SIGN_IN_TOOL})
        stopped, logged = self.yielded(proxy)
        self.assertTrue(stopped)   # an ordinary read: it may be cut like any other
        self.assertNotIn({"decision": "YIELD_REFUSED", "reason": "ACCESS_STEP"}, logged)

    def fill(self, proxy, **refs):
        said, calls = [], []
        proxy.answer = lambda message, text, error: said.append(text)
        proxy.site_call = lambda code: calls.append(code) or [{"outcome": "filled", "email": True}]
        with mock.patch.object(saved_sign_ins, "for_fill", return_value=("me@example.com", "pw-not-shown")), \
                mock.patch.object(saved_sign_ins, "used"):
            proxy.call_saved_sign_in({"id": 1}, refs)
        return said, calls

    def test_u3_a_re_sign_in_types_only_into_both_fields_together(self):
        proxy = self.proxy(re_sign_in=True)
        for refs in ({"email_target": "e1"}, {"password_target": "e2"}):
            self.assertEqual(self.fill(proxy, **refs), ([browser_guard.SAVED_SIGN_IN_TEXT["both_fields"]], []))
        said, calls = self.fill(proxy, email_target="e1", password_target="e2")
        self.assertEqual((said, len(calls)), ([browser_guard.SAVED_SIGN_IN_TEXT["filled"]], 1))

    def test_u3_an_access_step_may_still_fill_the_email_alone(self):
        said, calls = self.fill(self.proxy(access_step=True), email_target="e1")
        self.assertEqual((said, len(calls)), ([browser_guard.SAVED_SIGN_IN_TEXT["filled"]], 1))

    def test_an_access_step_is_unchanged_by_the_flag(self):
        proxy = self.proxy(re_sign_in=True, access_step=True)
        self.assertFalse(proxy.re_sign_in)
        self.assertIn(browser_guard.LINK_TOOL, proxy.offered())
        stopped, logged = self.yielded(proxy)
        self.assertFalse(stopped)
        self.assertIn({"decision": "YIELD_REFUSED", "reason": "ACCESS_STEP"}, logged)
        config = access_step.session({browser_guard.RE_SIGN_IN_CONFIG_KEY: True}, WORKDAY, access_step.ACCESS, "me@example.com")
        command = browser_runtime.guard_command(config, Path(tempfile.mkdtemp()), "inspect")
        self.assertIn("--access-step", command)
        self.assertNotIn("--re-sign-in", command)


if __name__ == "__main__":
    unittest.main()
