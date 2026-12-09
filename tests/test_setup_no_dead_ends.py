"""No dead ends on the license step after checkout: [Use code] trades the 6-character code from the phone
or the email for the key; [Look for my key again] goes to the relay's pickup once more (at most 5 an
hour); the automatic pickup runs once per app start. Every relay call is faked through
setup_steps._post_json (the transport license_clock uses)."""

import profile_home  # a temporary SIDEDOOR_HOME, never the real one
import datetime as dt
import importlib.util
import json
import logging
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

import license_fixtures
import setup_steps

DEPENDENCIES = all(importlib.util.find_spec(name) for name in ("fastapi", "httpx"))
if DEPENDENCIES:
    from fastapi.testclient import TestClient
    from markupsafe import escape as escaped   # as the templates escape a notice

    import dashboard

PORT = 47823   # the TestClient's base URL only; nothing binds a port
SECRET = "test-token-value"
RELAY = "https://relay.test"
KEY = "SD-CODEDKEY"
TYPED = "ab3-k 9z"          # what the user types; "AB3K9Z" once spaces, dashes and case are dropped
SENT = "ab3k9z"
HTMX = {"origin": "http://127.0.0.1:%d" % PORT, "hx-request": "true"}
PLAIN = {"origin": "http://127.0.0.1:%d" % PORT}


class FakeRelay:
    def __init__(self, home, code=(200, None), redeem=(200, None)):
        self.home, self.code, self.redeem, self.urls, self.bodies = home, code, redeem, [], []

    def __call__(self, url, body, timeout=None):
        self.urls.append(url)
        self.bodies.append(body)
        for path, answer in (("/pickup/code", self.code), ("/pickup/redeem", self.redeem)):
            if url == RELAY + path:
                if answer == "down":
                    raise OSError("unreachable")
                return answer[0], json.dumps(answer[1]).encode()
        if url == RELAY + "/license/activate":
            now = dt.datetime.now(dt.timezone.utc)
            answer = license_fixtures.signed(body["key"], setup_steps.machine_id(self.home), now, status="trialing")
            return 200, json.dumps(answer).encode()
        return 500, b"{}"


class Records(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


@unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class NoDeadEndsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.home = Path(self.directory.name)
        signing = license_fixtures.use_test_key()
        signing.start()
        self.addCleanup(signing.stop)
        real = mock.patch.object(setup_steps, "start_pickup", profile_home.REAL_START_PICKUP)   # off in other tests
        real.start()
        self.addCleanup(real.stop)
        self.client = self.client_for(self.home)
        self.bare = TestClient(self.app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)  # no cookie
        self.records = Records()
        logging.getLogger().addHandler(self.records)
        self.addCleanup(logging.getLogger().removeHandler, self.records)

    def client_for(self, home):
        self.app = dashboard.create_app(SECRET, PORT, home=home, config={"text_model": {"model": "test/model"}},
                                        relay_url=RELAY)
        client = TestClient(self.app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        client.get("/", params={"t": SECRET})
        return client

    def use_code(self, relay, typed=TYPED, headers=HTMX):
        with mock.patch.object(setup_steps, "_post_json", relay):
            response = self.client.post("/setup/license/code", data={"code": typed}, headers=headers)
        self.assertNotIn(SENT, response.headers.get("location", "").lower())
        return response

    def look_again(self):
        """[Look for my key again]: the POST, then (T1) the GET it redirects to, as a browser follows it."""
        response = self.client.post("/setup/license/again", headers=PLAIN)
        if response.headers.get("location") == dashboard.LOOK_AGAIN_PATH:
            return self.client.get(dashboard.LOOK_AGAIN_PATH)
        return response

    def come_back(self, state, result, relay=None, code="ABCDEFGHIJKLMNOP1234"):
        query = {"state": state, "result": result}
        if result == "found":
            query["code"] = code
        relay = relay or FakeRelay(self.home)
        with mock.patch.object(setup_steps, "_post_json", relay):
            response = self.bare.get("/setup/pickup?" + urllib.parse.urlencode(query))
        self.assertIn('content="0;url=/setup"', response.text)
        return relay

    def setup_page(self):
        return self.client.get("/setup").text

    # --- [Use code] ---------------------------------------------------------------------------

    def test_a_found_code_activates_the_key_and_fills_step_4(self):
        self.setup_page()   # the automatic try of this app start
        relay = FakeRelay(self.home, code=(200, {"key": KEY, "answers": {"roles": ["Backend Engineering"]}}))
        page = self.use_code(relay).text
        self.assertEqual(relay.urls[:2], [RELAY + "/pickup/code", RELAY + "/license/activate"])
        self.assertEqual(relay.bodies[0], {"code": SENT})                       # in the body only
        self.assertTrue(all(SENT not in url.lower() for url in relay.urls))
        self.assertTrue(setup_steps.license_done(self.home))
        self.assertEqual(setup_steps.license_key(self.home), KEY)
        self.assertIn(str(escaped(setup_steps.PICKUP_FOUND)), page)
        self.assertIn(str(escaped(setup_steps.PICKUP_ANSWERS)), page)
        self.assertNotIn(KEY, page)
        self.assertEqual(setup_steps.load_state(self.home)["steps"]["profile"]["form"]["roles"], ["Backend Engineering"])
        self.assertNotIn("Use code", self.setup_page())                       # a key is saved: no offer
        self.assertFalse(any(KEY in line or SENT in line.lower() for line in self.records.lines))

    def test_wrong_busy_unreachable_and_a_local_misfit_say_what_to_do(self):
        for answer, text in (((404, {"error": "CODE_NOT_FOUND"}), setup_steps.CODE_WRONG),
                             ((429, {"error": "TOO_MANY"}), setup_steps.CODE_BUSY),
                             ("down", setup_steps.CODE_UNREACHABLE),
                             ((500, {"error": "X"}), setup_steps.CODE_UNREACHABLE)):
            relay = FakeRelay(self.home, code=answer)
            page = self.use_code(relay).text
            self.assertIn(str(escaped(text)), page, answer)
            self.assertEqual(relay.urls, [RELAY + "/pickup/code"])
            self.assertFalse(setup_steps.license_done(self.home))
        for typed in ("AB3K9", "AB3K9ZZ", "AB!K9Z", "", "A" * 41):
            relay = FakeRelay(self.home)
            self.assertIn(str(escaped(setup_steps.CODE_WRONG)), self.use_code(relay, typed).text, typed)
            self.assertEqual(relay.urls, [], typed)                              # the relay is not asked

    def test_a_keychain_refusal_is_shown_and_nothing_is_stored(self):
        relay = FakeRelay(self.home, code=(200, {"key": KEY, "answers": None}))
        with mock.patch.object(setup_steps, "keychain_refusal", return_value="Sidedoor can't save to your keychain."):
            page = self.use_code(relay).text
        self.assertIn("Sidedoor can&#39;t save to your keychain.", page)
        self.assertNotIn(str(escaped(setup_steps.PICKUP_FOUND)), page)
        self.assertFalse(setup_steps.license_done(self.home))

    def test_without_htmx_the_notice_waits_for_the_page(self):
        self.setup_page()   # the automatic try of this app start
        response = self.use_code(FakeRelay(self.home, code=(404, {})), headers=PLAIN)
        self.assertEqual(response.status_code, 303)
        self.assertIn(str(escaped(setup_steps.CODE_WRONG)), self.setup_page())

    # --- [Look for my key again] ----------------------------------------------------------------

    def test_look_again_goes_to_the_relay_with_again_and_says_when_none(self):
        self.setup_page()
        page = self.look_again().text
        state = setup_steps.load_state(self.home)["pickup"]
        self.assertTrue(state["again"])
        self.assertIn('content="2;url=%s/pickup?state=%s&amp;again=1"' % (RELAY, state["state"]), page)
        self.assertIn('<a href="/setup">%s</a>' % setup_steps.PICKUP_CONTINUE, page)
        self.come_back(state["state"], "none")
        self.assertIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), self.setup_page())
        self.assertNotIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), self.setup_page())    # shown once

    def test_an_automatic_none_stays_silent(self):
        self.client.get("/setup")
        state = setup_steps.load_state(self.home)["pickup"]
        self.assertNotIn("again", state)
        self.come_back(state["state"], "none")
        self.assertNotIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), self.setup_page())

    def test_a_failed_trade_after_look_again_reads_as_none(self):
        # The worked example: result=found, but the network drops on the trade.
        self.setup_page()
        self.look_again()
        state = setup_steps.load_state(self.home)["pickup"]["state"]
        self.come_back(state, "found", FakeRelay(self.home, redeem="down"))
        page = self.setup_page()
        self.assertIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), page)
        self.assertIn("Look for my key again", page)
        self.assertFalse(setup_steps.license_done(self.home))

    def test_look_again_found_and_expired(self):
        self.setup_page()
        self.look_again()
        self.come_back(setup_steps.load_state(self.home)["pickup"]["state"], "expired")
        self.assertIn(str(escaped(setup_steps.PICKUP_EXPIRED)), self.setup_page())
        self.look_again()
        self.come_back(setup_steps.load_state(self.home)["pickup"]["state"], "found",
                       FakeRelay(self.home, redeem=(200, {"key": KEY, "answers": None})))
        page = self.setup_page()
        self.assertIn(str(escaped(setup_steps.PICKUP_FOUND)), page)
        self.assertNotIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), page)

    def test_five_looks_an_hour(self):
        self.setup_page()
        for _ in range(setup_steps.PICKUP_AGAIN_LIMIT):
            self.assertIn("Looking for your key.", self.look_again().text)
        before = setup_steps.load_state(self.home)["pickup"]
        response = self.look_again()
        self.assertEqual(response.status_code, 303)                            # no relay trip
        self.assertEqual(setup_steps.load_state(self.home)["pickup"], before)
        self.assertIn(str(escaped(setup_steps.PICKUP_AGAIN_LIMITED)), self.setup_page())
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1, seconds=1)
        self.assertEqual(setup_steps.start_pickup_again(self.home, now=later)[0], "started")

    # --- once per app start; when the offer shows ------------------------------------------------

    def test_one_automatic_try_per_app_start(self):
        self.assertIn("Looking for your key.", self.setup_page())
        self.assertNotIn("Looking for your key.", self.setup_page())            # same process: once
        with mock.patch.object(setup_steps, "PROCESS_START", "a-later-start"):
            self.assertIn("Looking for your key.", self.client_for(self.home).get("/setup").text)
            self.assertNotIn("Looking for your key.", self.client.get("/setup").text)

    def test_the_offer_shows_only_without_a_key_and_never_paused(self):
        self.client.get("/setup")   # the automatic try of this app start
        page = self.client.get("/setup?open=1").text
        for text in ("Bought on your phone? Enter the 6-character code from your phone or from our email.",
                     "Use code", "Opened our download link after opening Yoursidedoor?", "Look for my key again"):
            self.assertIn(str(escaped(text)), page)
        for status, valid in (("active", True), ("paused", False)):
            other = tempfile.TemporaryDirectory()
            self.addCleanup(other.cleanup)
            license_fixtures.install(Path(other.name), status=status, valid=valid,
                                     valid_until="2999-01-01T00:00:00Z" if valid else None)
            shown = self.client_for(Path(other.name)).get("/setup?open=1").text
            self.assertNotIn("Use code", shown, status)
            self.assertNotIn("Look for my key again", shown, status)
            self.assertEqual(setup_steps.start_pickup_again(Path(other.name)), (None, None))

    def test_the_new_routes_need_the_session(self):
        for path in ("/setup/license/code", "/setup/license/again"):
            self.assertEqual(self.bare.post(path, headers=PLAIN).status_code, 403)
            self.assertEqual(self.client.post(path).status_code, 403)              # no Origin
        self.assertEqual(self.bare.get(dashboard.LOOK_AGAIN_PATH).status_code, 403)

    # --- review round 2 ----------------------------------------------------------------------------

    def test_t1_look_again_posts_then_redirects_and_back_never_resubmits(self):
        # The worked example: offline, the user presses the button; POST -> 303 GET -> refresh page ->
        # the browser's error page; Back returns to the GET, which finds its state used: /setup.
        self.setup_page()
        response = self.client.post("/setup/license/again", headers=PLAIN)
        self.assertEqual((response.status_code, response.headers["location"]), (303, dashboard.LOOK_AGAIN_PATH))
        presses = setup_steps.load_state(self.home)["pickup_again"]
        self.assertEqual(len(presses), 1)                                       # the POST counted the press
        state = setup_steps.load_state(self.home)["pickup"]["state"]
        page = self.client.get(dashboard.LOOK_AGAIN_PATH)
        self.assertEqual(page.status_code, 200)
        self.assertIn('content="2;url=%s/pickup?state=%s&amp;again=1"' % (RELAY, state), page.text)
        self.assertIn('<a href="/setup">%s</a>' % setup_steps.PICKUP_CONTINUE, page.text)
        for _ in range(2):                                                      # Back, then a reload
            back = self.client.get(dashboard.LOOK_AGAIN_PATH)
            self.assertEqual((back.status_code, back.headers["location"]), (303, "/setup"))
        self.assertEqual(setup_steps.load_state(self.home)["pickup_again"], presses)   # no extra look
        self.assertIn("Look for my key again", self.setup_page())
        self.come_back(state, "none")                                           # the state still works once
        self.assertIn(str(escaped(setup_steps.PICKUP_AGAIN_NONE)), self.setup_page())
        self.assertEqual(self.client.get(dashboard.LOOK_AGAIN_PATH).headers["location"], "/setup")

    def test_t1_the_get_never_uses_the_automatic_or_an_old_state(self):
        self.setup_page()   # the automatic try: not a look-again state
        self.assertEqual(self.client.get(dashboard.LOOK_AGAIN_PATH).headers["location"], "/setup")
        self.client.post("/setup/license/again", headers=PLAIN)
        later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=setup_steps.PICKUP_STATE_SECONDS + 1)
        self.assertIsNone(setup_steps.take_pickup_again_go(self.home, now=later))
        self.assertIn("Looking for your key.", self.client.get(dashboard.LOOK_AGAIN_PATH).text)   # fresh: once

    def test_t2_busy_and_unreachable_keep_the_code_and_wrong_clears(self):
        for answer, kept in (((429, {}), True), ("down", True), ((500, {}), True), ((404, {}), False)):
            page = self.use_code(FakeRelay(self.home, code=answer)).text
            self.assertEqual('name="code" value="%s"' % TYPED in page, kept, answer)
            if not kept:
                self.assertIn('name="code" value=""', page)
        with mock.patch.object(setup_steps, "redeem_code", return_value=("busy", None, None)):
            page = self.use_code(FakeRelay(self.home), typed='"><b>x').text
        self.assertIn('name="code" value="&#34;&gt;&lt;b&gt;x"', page)             # escaped
        self.assertNotIn("<b>x", page)

    def test_t3_the_code_form_comes_first_and_the_key_form_after(self):
        self.setup_page()   # the automatic try of this app start
        page = self.client.get("/setup?open=1").text
        order = [page.index(text) for text in (
            str(escaped("Bought on your phone? Enter the 6-character code from your phone or from our email.")),
            'name="code"', "Or paste your license key.", 'id="license-key"', "Look for my key again")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn("<p class=\"why\">Paste your license key.</p>", page)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        license_fixtures.install(Path(other.name), status="paused", valid=False, valid_until=None)
        shown = self.client_for(Path(other.name)).get("/setup?open=1").text
        self.assertNotIn("Or paste your license key.", shown)
        self.assertNotIn('name="code"', shown)
        with mock.patch.object(setup_steps, "pickup_offered", return_value=False):   # e.g. a key saved
            shown = self.client_for(self.home).get("/setup?open=1").text
        self.assertIn('<p class="why">Paste your license key.</p>', shown)
        self.assertNotIn("Or paste your license key.", shown)
        self.assertLess(shown.index("Paste your license key."), shown.index('id="license-key"'))


if __name__ == "__main__":
    unittest.main()
