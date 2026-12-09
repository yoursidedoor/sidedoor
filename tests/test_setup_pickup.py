"""The key pickup after checkout (owner, C5 a): Setup's first open sends the browser once to the relay,
the relay's redirect back to /setup/pickup is redeemed server-side and activated as a typed key.
Every relay call is faked through setup_steps._post_json (the transport license_clock uses)."""

import profile_home  # a temporary SIDEDOOR_HOME, never the real one
import importlib.util
import json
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

    import dashboard

PORT = 47823   # the TestClient's base URL only; nothing binds a port
SECRET = "test-token-value"
RELAY = "https://relay.test"
CODE = "ABCDEFGHIJKLMNOP1234"
KEY = "SD-PICKEDUPKEY"


class FakeRelay:
    def __init__(self, home, redeem=(200, None), activate_status=200):
        self.home, self.redeem, self.activate_status, self.urls = home, redeem, activate_status, []

    def __call__(self, url, body, timeout=None):
        self.urls.append(url)
        if url == RELAY + "/pickup/redeem":
            if self.redeem == "down":
                raise OSError("unreachable")
            status, value = self.redeem
            return status, json.dumps(value).encode()
        if url == RELAY + "/license/activate":
            if self.activate_status != 200:
                return self.activate_status, b'{"error": "LICENSE_INVALID"}'
            now = license_fixtures.dt.datetime.now(license_fixtures.dt.timezone.utc)
            answer = license_fixtures.signed(body["key"], setup_steps.machine_id(self.home), now, status="trialing")
            return 200, json.dumps(answer).encode()
        return 500, b"{}"


@unittest.skipUnless(DEPENDENCIES, "dashboard packages (fastapi, httpx) are not installed")
class SetupPickupTest(unittest.TestCase):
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
        self.app =dashboard.create_app(SECRET, PORT, home=self.home, config={"text_model": {"model": "test/model"}},
                                        relay_url=RELAY)
        self.client = TestClient(self.app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        self.client.get("/", params={"t": SECRET})
        self.bare = TestClient(self.app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)  # no cookie

    def first_open(self):
        page = self.client.get("/setup").text
        self.assertIn("Looking for your key.", page)
        state = setup_steps.load_state(self.home)["pickup"]["state"]
        self.assertIn('content="2;url=%s/pickup?state=%s"' % (RELAY, state), page)
        self.assertIn('<a href="/setup">%s</a>' % setup_steps.PICKUP_CONTINUE, page)   # J2: never a dead end
        return state

    def come_back(self, state, result, relay=None, code=CODE):
        query = {"state": state, "result": result}
        if code:
            query["code"] = code
        relay = relay or FakeRelay(self.home)
        with mock.patch.object(setup_steps, "_post_json", relay):
            response = self.bare.get("/setup/pickup?" + urllib.parse.urlencode(query))
        self.assertEqual(response.status_code, 200)
        self.assertIn('content="0;url=/setup"', response.text)
        return relay

    def test_first_open_goes_to_the_relay_once(self):
        self.first_open()
        self.assertEqual(setup_steps.load_state(self.home)["pickup_process"], setup_steps.PROCESS_START)
        self.assertNotIn("Looking for your key.", self.client.get("/setup").text)
        fresh = tempfile.TemporaryDirectory()
        self.addCleanup(fresh.cleanup)
        license_fixtures.install(Path(fresh.name), valid_until="2999-01-01T00:00:00Z")   # a saved key: never
        app = dashboard.create_app(SECRET, PORT, home=Path(fresh.name), relay_url=RELAY)
        client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}", follow_redirects=False)
        client.get("/", params={"t": SECRET})
        self.assertNotIn("Looking for your key.", client.get("/setup").text)
        self.assertNotIn("pickup_process", setup_steps.load_state(Path(fresh.name)))

    def test_found_activates_the_key_and_fills_only_empty_step_4_fields(self):
        state = self.first_open()
        setup_steps.update_state(lambda value: value["steps"].setdefault("profile", {}).__setitem__(
            "form", {"levels": ["Senior"], "roles": []}), self.home)
        answers = {"roles": ["Backend Engineering"], "work_modes": ["Remote"], "places": ["Bogus place"],
                   "levels": ["Intern"], "current_location": "Nowhere at all"}
        relay = self.come_back(state, "found", FakeRelay(self.home, redeem=(200, {"key": KEY, "answers": answers})))
        self.assertEqual(relay.urls[:2], [RELAY + "/pickup/redeem", RELAY + "/license/activate"])
        self.assertTrue(setup_steps.license_done(self.home))
        self.assertEqual(setup_steps.license_key(self.home), KEY)
        saved = setup_steps.load_state(self.home)["steps"]["profile"]
        self.assertEqual(saved["form"]["roles"], ["Backend Engineering"])
        self.assertEqual(saved["form"]["work_modes"], ["Remote"])
        self.assertEqual(saved["form"]["levels"], ["Senior"])          # not empty: kept
        self.assertFalse(saved["form"].get("places"))                  # not in the list: dropped
        self.assertFalse(saved["form"].get("current_location"))
        self.assertNotIn("status", saved)                              # step 4 not done
        self.assertFalse((self.home / "profile.json").exists())
        page = self.client.get("/setup").text
        self.assertIn(setup_steps.PICKUP_FOUND, page)
        self.assertIn(setup_steps.PICKUP_ANSWERS, page)
        self.assertNotIn(KEY, page)
        again = self.client.get("/setup").text                         # shown once
        self.assertNotIn(setup_steps.PICKUP_FOUND, again)

    def test_state_must_match_be_fresh_and_used_once(self):
        state = self.first_open()
        relay = self.come_back("wrong-state", "found")
        self.assertEqual(relay.urls, [])
        self.assertIn("pickup", setup_steps.load_state(self.home))
        self.come_back(state, "found", FakeRelay(self.home, redeem=(200, {"key": KEY, "answers": None})))
        self.assertTrue(setup_steps.license_done(self.home))
        relay = self.come_back(state, "found")                         # reused
        self.assertEqual(relay.urls, [])
        # An old state does nothing either.
        setup_steps.update_state(lambda value: value.__setitem__("pickup", {"state": "old-state", "at": "2020-01-01T00:00:00Z"}),
                                 self.home)
        relay = self.come_back("old-state", "expired")
        self.assertEqual(relay.urls, [])
        self.assertNotIn(setup_steps.PICKUP_EXPIRED, self.client.get("/setup").text)

    def test_expired_and_404_say_so_none_and_errors_do_not(self):
        for result, relay, notice in (
                ("expired", None, True),
                ("found", FakeRelay(self.home, redeem=(404, {"error": "PICKUP_NOT_FOUND"})), True),
                ("none", None, False),
                ("found", FakeRelay(self.home, redeem="down"), False),
                ("found", FakeRelay(self.home, redeem=(500, {"error": "X"})), False)):
            setup_steps.update_state(lambda value: value.update(
                pickup_process=setup_steps.PROCESS_START, pickup={"state": "s-" + result, "at": setup_steps.now_iso()}),
                self.home)
            self.come_back("s-" + result, result, relay, code=CODE if result == "found" else None)
            page = self.client.get("/setup").text
            self.assertEqual(setup_steps.PICKUP_EXPIRED in page, notice, (result, relay and relay.redeem))
            self.assertNotIn(setup_steps.PICKUP_FOUND, page)
            self.assertFalse(setup_steps.license_done(self.home))

    def test_a_failed_activation_shows_the_typed_key_message(self):
        state = self.first_open()
        self.come_back(state, "found", FakeRelay(self.home, redeem=(200, {"key": KEY, "answers": None}),
                                                 activate_status=401))
        page = self.client.get("/setup").text
        self.assertIn("This key is not valid or its subscription has ended.", page)
        self.assertNotIn(setup_steps.PICKUP_FOUND, page)

    def test_a_finished_step_4_is_left_as_saved(self):
        # J9: a step 4 already done keeps the user's own picks; the phone answers fill nothing.
        setup_steps.update_state(lambda state: state["steps"].setdefault("profile", {}).update(status="done"), self.home)
        self.assertFalse(setup_steps.apply_pickup_answers({"roles": ["Backend Engineering"]}, self.home))
        self.assertNotIn("roles", setup_steps.load_state(self.home)["steps"]["profile"].get("form", {}))

    def test_the_guard_still_refuses_other_cookieless_requests(self):
        self.assertEqual(self.bare.get("/setup").status_code, 403)
        self.assertEqual(self.bare.get("/").status_code, 403)
        self.assertEqual(self.bare.post("/setup/pickup", headers={"origin": f"http://127.0.0.1:{PORT}"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
