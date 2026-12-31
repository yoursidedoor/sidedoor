"""Sign-in recovery (owner's picks R1, R2; 2026-12-29), by outcome, with a scripted coordinator: a sign-in step
that did not get in (or said it did, and the same wall came back) is put to the application recovery AI,
whose RETRY runs one more step with its directions, RELEASE returns the job to its ordinary path and ABANDON
(or any of application recovery's own limits) gives the user's usual sign-in card. Never a closed job."""

import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME)
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import access_outcomes
import access_recovery
import access_step
import application_recovery
import applications
import desktop_adapter
from tests.test_dashboard_overview import database_with_schema


def recovery_off(case):
    """For the access step's own tests: the step's outcome rules as they stand, without the coordinator."""
    for name in ("step_failed", "wall_again"):
        patcher = mock.patch.object(access_recovery, name,
                                    side_effect=lambda database, job, code, site, step, now, reason, origin=None: ("WAIT", reason))
        patcher.start()
        case.addCleanup(patcher.stop)


SITE = "jobs.example.com"                  # the posting's host
ORIGIN = "https://login.example.org"       # where the job's session met the wall (S1: the step's site)
WALL_SITE = "login.example.org"
WALL = {"sign_in_offered": True, "sign_up_offered": False, "apply_without_account_offered": False,
        "account_exists_signal": None, "sso_providers": ["google"], "second_step": "NONE", "signed_in_as": None}


class Coordinator:
    """The adapter's `recovery_decision`, scripted: each item a decision dict or an exception to raise."""

    def __init__(self, *script):
        self.script, self.packets = list(script), []

    def recovery_decision(self, packet):
        self.packets.append(packet)
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def retry(text):
    return {"action": "RETRY", "method": access_recovery.METHOD, "instructions": text, "reason": "wrong site", "progress": False}


ABANDON = {"action": "ABANDON", "method": "", "instructions": "", "reason": "no way in", "progress": False}
RELEASE = {"action": "RELEASE", "method": "", "instructions": "", "reason": "transient", "progress": False}


class Case(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.db = database_with_schema(self.root)
        self.addCleanup(self.db.close)
        desktop_adapter.initialize(self.db)
        self.clock = dt.datetime(2026, 12, 29, 12, tzinfo=dt.timezone.utc)
        # The admission caps count only inside the current read-contract scope; pin its start before this
        # fixed clock so the tests stay about the caps, not the calendar (as test_part_c_read_gating does).
        contract = mock.patch.object(applications, "READ_CONTRACT_REVISION_AT", "2026-12-01T00:00:00+00:00")
        contract.start()
        self.addCleanup(contract.stop)
        self.ids = iter(range(1, 1000))
        with self.db:
            access_outcomes.set_account_setting(self.db, access_outcomes.SIGN_IN_FOR_ME, self.now())
            self.db.execute("INSERT INTO application_jobs(job_key,employer,requisition,payload,state,updated_at) "
                            "VALUES ('j','acme','r1',?,'QUEUED',?)",
                            (json.dumps({"company": "Acme", "role": "Engineer", "url": "https://%s/j" % SITE}), self.now()))

    def now(self, minutes=0):
        self.clock += dt.timedelta(minutes=minutes)
        return self.clock.isoformat()

    def add_job(self, key, url):
        with self.db:
            self.db.execute("INSERT INTO application_jobs(job_key,employer,requisition,payload,state,updated_at) "
                            "VALUES (?,'acme',?,?,'QUEUED',?)",
                            (key, key, json.dumps({"company": "Acme", "role": "Engineer", "url": url}), self.now()))

    def job(self, key="j"):
        return dict(self.db.execute("SELECT * FROM application_jobs WHERE job_key=?", (key,)).fetchone())

    def session_met_wall(self, code="AUTHENTICATION_REQUIRED", key="j", origin=ORIGIN, page=None, wall=WALL):
        """The job's read stopped on the account wall, with its description; recorded as the product does."""
        result = {"blocked": {"code": code, "next_action": "sign in", "wall": wall}, "observed_origin": origin}
        if page:
            result["observed_page"] = page
        with self.db:
            self.db.execute("INSERT INTO desktop_requests(request_id,binding,job_key,operation,payload,state,created_at,"
                            "expires_at,claims,result) VALUES (?,?,?,'inspect','{}','DONE',?,?,1,?)",
                            ("r%d" % next(self.ids), "b", key, self.now(), self.now(), json.dumps(result)))
            return access_outcomes.record(self.db, self.job(key), code, self.now(), result=result)

    def step_ends(self, outcome, key="j"):
        """The job's due step ran and ended with `outcome` (as `access_step.run` records it: on its own site)."""
        with self.db:
            step = self.db.execute("SELECT * FROM application_access_steps WHERE job_key=? AND state='DUE' "
                                   "ORDER BY id DESC LIMIT 1", (key,)).fetchone()
            self.db.execute("UPDATE application_access_steps SET state='DONE',outcome=?,ended_at=?,seen=0 WHERE id=?",
                            (outcome, self.now(), step["id"]))
            applications.event(self.db, key, access_step.FINISHED_EVENT,
                               {"site": step["site"], "kind": step["kind"], "outcome": outcome, "password_typed": False},
                               self.now())
        return step

    def decide(self, coordinator, key="j"):
        with mock.patch.object(applications, "uncertain_submission", return_value=False):
            return access_recovery.decide(self.db, self.job(key), coordinator, self.now())

    def wait(self, key="j"):
        return access_outcomes.open_wait(self.db, key)

    def events(self, name):
        return [json.loads(row[0]) for row in self.db.execute(
            "SELECT detail FROM application_events WHERE job_key='j' AND event=? ORDER BY id", (name,))]

    def failed_step(self, outcome="SIGN_IN_REFUSED"):
        """Wall, the one planned step, which does not get in: the coordinator is now owed a decision."""
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)
        self.step_ends(outcome)
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)   # not the card: recovery is asked


class Recovery(Case):
    def test_a_failed_step_retries_with_directions_the_step_prompt_carries(self):
        self.failed_step()
        self.assertIsNone(self.wait())
        coordinator = Coordinator(retry("Start at https://login.example.org and use the Google sign-in"))
        self.assertTrue(self.decide(coordinator))
        [packet] = coordinator.packets
        self.assertEqual(packet["recovery_kind"], "SIGN_IN")
        self.assertEqual(packet["sign_in"]["step"]["outcome"], "SIGN_IN_REFUSED")
        self.assertEqual(packet["sign_in"]["application_session"]["wall"]["observed_origin"], ORIGIN)
        self.assertEqual((packet["sign_in"]["site"], packet["sign_in"]["step"]["site"]), (WALL_SITE, WALL_SITE))
        step = dict(self.db.execute("SELECT * FROM application_access_steps WHERE job_key='j' ORDER BY id DESC LIMIT 1").fetchone())
        self.assertEqual((step["state"], step["kind"], step["site"]), ("DUE", "ACCESS", WALL_SITE))
        self.assertEqual(self.job()["state"], "RETRY_WAIT")
        self.assertIsNone(access_recovery.pending(self.db, "j"))
        # The step's own session is told the directions (its prompt), and nothing else of its rules changes.
        seen = []

        def executor(worker, prompt, folder, timeout):
            seen.append((worker, prompt))
            raise RuntimeError("no browser here")

        request = {"request_id": "q", "binding": "b", "payload": {"url": "https://%s/j" % SITE, "job": {"job_key": "j"}}}
        with self.assertRaises(RuntimeError):
            access_step.run(self.db, {}, request, self.root / "run", 5, executor, step, WALL_SITE, self.now(), root=self.root)
        [(worker, prompt)] = seen
        self.assertIn("Start at https://login.example.org and use the Google sign-in", prompt)
        self.assertIn('"directions"', prompt)

    def test_a_got_through_the_same_wall_contradicts_is_put_to_the_coordinator(self):
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)
        self.step_ends("SIGNED_IN")
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)   # got through: the job goes on
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)   # the same wall again: recovery, no card
        self.assertIsNone(self.wait())
        [asked] = self.events(access_recovery.ASKED_EVENT)
        self.assertEqual((asked["trigger"], asked["step"]["outcome"]), (access_recovery.GOT_THROUGH_CONTRADICTED, "SIGNED_IN"))

    def test_abandon_is_the_usual_sign_in_card_and_the_job_is_not_closed(self):
        self.failed_step("SIGN_IN_REFUSED")
        self.assertTrue(self.decide(Coordinator(ABANDON)))
        wait = self.wait()
        self.assertEqual((wait["reason"], wait["wall"]), ("SIGN_IN", "AUTHENTICATION_REQUIRED"))
        self.assertEqual(json.loads(wait["description"])["observed_origin"], ORIGIN)
        self.assertEqual((wait["host"], wait["origin"]), (WALL_SITE, ORIGIN))
        self.assertNotIn(self.job()["state"], applications.FINAL)
        self.assertEqual(self.job()["state"], "BLOCKED")
        self.assertEqual(self.events(access_recovery.ENDED_EVENT)[-1]["outcome"], "ABANDONED")

    def test_release_goes_back_to_the_ordinary_path_and_the_same_wall_goes_to_the_coordinator_again(self):
        self.failed_step()
        self.assertTrue(self.decide(Coordinator(RELEASE)))
        self.assertEqual((self.job()["state"], self.wait()), ("RETRY_WAIT", None))
        self.assertIsNone(self.db.execute("SELECT 1 FROM application_access_steps WHERE state='DUE'").fetchone())
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)   # owner's pick Z2: not the card
        self.assertIsNone(self.wait())
        self.assertEqual(access_recovery.pending(self.db, "j")[2]["trigger"], access_recovery.WALL_AFTER_RELEASE)
        self.assertTrue(self.decide(Coordinator(ABANDON)))   # an ending other than RELEASE stands
        self.assertEqual(self.wait()["reason"], "SIGN_IN")

    def test_releases_are_bounded_by_the_sign_in_admission_cap_and_end_on_the_card(self):
        import application_connection
        import application_recovery_decision
        adapter = application_connection.HostedDesktopAdapter(self.db, self.root, {"application_browser": {"enabled": True}},
                                                              clock=lambda: self.clock.isoformat())
        adapter.limit = None   # no per-cycle browser allowance in this test: one adapter serves many cycles
        self.failed_step()
        calls = []
        with mock.patch.object(application_recovery_decision, "decide", lambda root, config, packet, timeout: calls.append(1) or dict(RELEASE)):
            for _ in range(application_connection.COORDINATOR_ADMISSION_CAP):
                self.assertTrue(self.decide(adapter))
                self.assertIsNone(self.wait())
                self.assertEqual(self.session_met_wall(), access_step.PLANNED)
            self.assertTrue(self.decide(adapter))   # the sixth: refused on the cap
        self.assertEqual(len(calls), application_connection.COORDINATOR_ADMISSION_CAP)
        self.assertEqual(self.wait()["reason"], "SIGN_IN")
        self.assertEqual(self.events(access_recovery.ENDED_EVENT)[-1]["outcome"], "COORDINATOR_CAP")
        self.assertNotIn(self.job()["state"], applications.FINAL)

    def test_the_admission_caps_of_sign_in_and_application_recovery_are_counted_apart(self):
        import application_connection
        adapter = application_connection.HostedDesktopAdapter(self.db, self.root, {"application_browser": {"enabled": True}},
                                                              clock=lambda: self.clock.isoformat())
        cap = application_connection.COORDINATOR_ADMISSION_CAP

        def admit(purpose, count):
            with self.db:
                for _ in range(count):
                    applications.event(self.db, "j", "BROWSER_CAPACITY_RESERVED",
                                       {"operations": 1, "seconds": 30, "purpose": purpose}, self.now())

        admit(application_connection.SIGN_IN_PURPOSE, cap)
        self.assertTrue(adapter.coordinator_cap_reached("j", purpose=application_connection.SIGN_IN_PURPOSE))
        self.assertEqual(adapter.coordinator_admissions("j"), 0)   # application recovery's own count is untouched
        self.assertFalse(adapter.coordinator_cap_reached("j"))
        admit(application_connection.COORDINATOR_PURPOSE, cap - 1)
        self.assertEqual(adapter.coordinator_admissions("j", purpose=application_connection.SIGN_IN_PURPOSE), cap)
        self.assertEqual(adapter.coordinator_admissions("j"), cap - 1)
        # Each call books under its own purpose: a sign-in packet is refused on the sign-in cap only.
        with self.assertRaisesRegex(RuntimeError, application_recovery.COORDINATOR_CAP_CODE):
            adapter.recovery_decision({"job": self.job(), "recovery_kind": access_recovery.KIND})
        import application_recovery_decision
        with mock.patch.object(application_recovery_decision, "decide", lambda *a, **k: dict(RELEASE)):
            self.assertEqual(adapter.recovery_decision({"job": self.job()})["action"], "RELEASE")
        self.assertTrue(adapter.coordinator_cap_reached("j"))
        self.assertEqual(adapter.coordinator_admissions("j", purpose=application_connection.SIGN_IN_PURPOSE), cap)

    def test_nvidia_shape_the_card_is_on_the_wall_site_and_another_linkedin_job_is_not_held(self):
        workday = "https://nvidia.wd5.myworkdayjobs.com"
        with self.db:
            self.db.execute("DELETE FROM application_jobs")
        self.add_job("nv", "https://www.linkedin.com/jobs/view/4000000001")
        self.add_job("other", "https://www.linkedin.com/jobs/view/4000000002")
        self.assertEqual(self.session_met_wall(key="nv", origin=workday + "/en-US/careers/login"), access_step.PLANNED)
        self.step_ends("SIGN_IN_REFUSED", key="nv")
        self.assertEqual(self.session_met_wall(key="nv", origin=workday + "/en-US/careers/login"), access_step.PLANNED)
        self.assertTrue(self.decide(Coordinator(ABANDON), key="nv"))
        wait = self.wait("nv")
        self.assertEqual((wait["host"], wait["origin"]), ("nvidia.wd5.myworkdayjobs.com", workday))
        with self.db:
            self.assertFalse(access_outcomes.wait_on_host(self.db, self.job("other"), self.now()))
        self.assertIsNone(self.wait("other"))

    def test_attempt_limit_is_the_card(self):
        self.failed_step()
        for attempt in range(application_recovery.MAX_RECOVERY_ATTEMPTS):
            self.assertTrue(self.decide(Coordinator(retry("try %d" % attempt))))
            self.step_ends("SIGN_IN_REFUSED")
            verdict = self.session_met_wall()
        self.assertEqual(verdict, "WAITING")
        self.assertEqual(self.events(access_recovery.ENDED_EVENT)[-1]["outcome"], "ATTEMPTS_EXHAUSTED")
        self.assertNotIn(self.job()["state"], applications.FINAL)

    def test_coordinator_cap_is_the_card(self):
        self.failed_step()
        self.assertTrue(self.decide(Coordinator(RuntimeError(application_recovery.COORDINATOR_CAP_CODE))))
        self.assertEqual(self.wait()["reason"], "SIGN_IN")
        self.assertEqual(self.events(access_recovery.ENDED_EVENT)[-1]["outcome"], "COORDINATOR_CAP")

    def test_unreadable_answers_wait_then_the_card_at_the_limit(self):
        self.failed_step()
        for count in range(1, application_recovery.UNREADABLE_LIMIT + 1):
            self.assertTrue(self.decide(Coordinator({"action": "MAYBE"})))
            if count < application_recovery.UNREADABLE_LIMIT:
                self.assertIsNone(self.wait())
                self.assertIsNotNone(self.job()["next_at"])
        self.assertEqual(self.wait()["reason"], "SIGN_IN")
        self.assertEqual(self.events(access_recovery.ENDED_EVENT)[-1]["outcome"], "UNREADABLE_LIMIT")

    def test_an_unreachable_ai_is_a_growing_wait_never_counted(self):
        self.failed_step()
        gaps = []
        for _ in range(application_recovery.UNREADABLE_LIMIT + 3):
            before = self.clock
            self.assertTrue(self.decide(Coordinator(TimeoutError("no answer"))))
            gaps.append(round((dt.datetime.fromisoformat(self.job()["next_at"]) - before).total_seconds() / 60))
        self.assertEqual(gaps[:4], list(application_recovery.UNREACHABLE_WAIT_MINUTES))
        self.assertIsNone(self.wait())
        self.assertIsNotNone(access_recovery.pending(self.db, "j"))   # still owed: a later answer decides
        self.assertTrue(self.decide(Coordinator(retry("Use the site's own sign-in"))))
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM application_access_steps WHERE state='DUE'").fetchone())

    def test_nothing_while_a_submission_may_have_reached_the_employer(self):
        self.failed_step()
        with mock.patch.object(applications, "uncertain_submission", return_value=True):
            self.assertFalse(access_recovery.decide(self.db, self.job(), Coordinator(), self.now()))


    def test_the_same_coordinator_reads_the_packet_with_its_sign_in_guidance(self):
        import application_recovery_decision
        import manual_application_recovery_decision_slice as manual
        self.failed_step()
        captured = Coordinator(retry("first"))
        self.decide(captured)
        [packet] = captured.packets
        calls = []
        value = application_recovery_decision.decide(self.root, manual.CONFIG, packet, 30,
                                                     manual.executor_for(retry("Start at the observed origin"), calls))
        self.assertEqual((value["action"], value["method"]), ("RETRY", access_recovery.METHOD))
        self.assertIn("Sidedoor's sign-in step", calls[0]["prompt"])
        self.assertNotIn("application agent's inability", calls[0]["prompt"])

    def test_the_ordinary_pipeline_asks_the_coordinator_before_any_session(self):
        self.failed_step()
        adapter = mock.Mock(recovery_decision=Coordinator(ABANDON).recovery_decision)
        with mock.patch.object(applications, "with_current_kept_answers", side_effect=lambda policy: policy), \
                mock.patch.object(applications, "uncertain_submission", return_value=False):
            applications.process(self.db, self.job(), adapter, {"answers": {"email": {"value": "c@example.invalid"}}},
                                 None, self.now())
        adapter.call.assert_not_called()
        self.assertEqual(self.wait()["reason"], "SIGN_IN")


    def test_q3_a_directed_retry_starts_on_the_wall_page_like_the_first_step(self):
        page = ORIGIN + "/acme/careers/login?token=secret#frag"
        self.assertEqual(self.session_met_wall(page=page), access_step.PLANNED)
        first = self.step_ends("SIGN_IN_REFUSED")
        self.assertEqual((first["site"], first["origin"]), (WALL_SITE, ORIGIN + "/acme/careers/login"))   # Q2: no query
        self.assertEqual(self.session_met_wall(page=page), access_step.PLANNED)
        self.assertTrue(self.decide(Coordinator(retry("Use the site's own sign-in"))))
        step = self.db.execute("SELECT * FROM application_access_steps WHERE state='DUE'").fetchone()
        self.assertEqual((step["site"], step["origin"]), (WALL_SITE, ORIGIN + "/acme/careers/login"))

    def test_q4_a_contradicted_step_is_listed_only_for_a_later_wait_on_the_same_wall(self):
        since = self.now()
        for key, code, reason, listed in (("j", "CAPTCHA_REQUIRED", "HUMAN_CHECK", False),
                                          ("k", "AUTHENTICATION_REQUIRED", "SIGN_IN", True)):
            if key != "j":
                self.add_job(key, "https://%s/%s" % (SITE, key))
            self.assertEqual(self.session_met_wall(key=key), access_step.PLANNED)
            step = self.step_ends("SIGNED_IN", key=key)
            with self.db:
                access_outcomes.record(self.db, self.job(key), code, self.now(), reason=reason, wall=(WALL_SITE, ORIGIN))
            found = [row["id"] for row, contradicted in access_step.not_through(self.db, since) if contradicted]
            self.assertEqual(step["id"] in found, listed, reason)

    def test_q5_the_account_site_the_session_reports_is_the_steps_site_not_the_sign_in_provider(self):
        workday = "https://nvidia.wd5.myworkdayjobs.com/en-US/careers"
        self.assertEqual(self.session_met_wall(origin="https://accounts.google.com", page="https://accounts.google.com/signin",
                                               wall=dict(WALL, account_site=workday + "?x=1", last_page_is_sign_in_service=True)),
                         access_step.PLANNED)
        step = self.db.execute("SELECT * FROM application_access_steps WHERE job_key='j'").fetchone()
        self.assertEqual((step["site"], step["origin"]), ("nvidia.wd5.myworkdayjobs.com", workday))
        # Untrusted data, shape only: an address that is not a web page is ignored (the last page's site then).
        self.assertNotIn("account_site", access_outcomes.clean_description(dict(WALL, account_site="javascript:alert(1)")))


    def test_p1_the_account_site_counts_only_when_the_last_page_was_a_sign_in_service(self):
        workday, nvidia = "https://nvidia.wd5.myworkdayjobs.com", "https://www.nvidia.com"
        cases = (  # (last page, wall extras, the wall's site)
            ("a", workday + "/en-US/careers/login", {"last_page_is_sign_in_service": False, "account_site": nvidia},
             "nvidia.wd5.myworkdayjobs.com"),
            ("b", "https://accounts.google.com/signin", {"last_page_is_sign_in_service": True, "account_site": workday},
             "nvidia.wd5.myworkdayjobs.com"),
            ("c", workday + "/login", {"account_site": nvidia}, "nvidia.wd5.myworkdayjobs.com"),
            ("d", workday + "/login", {"last_page_is_sign_in_service": "yes", "account_site": nvidia},
             "nvidia.wd5.myworkdayjobs.com"))
        for key, page, extra, expected in cases:
            self.add_job(key, "https://www.linkedin.com/jobs/view/%s" % key)
            origin = access_outcomes.origin_of(page)
            self.assertEqual(self.session_met_wall(key=key, origin=origin, page=page, wall=dict(WALL, **extra)), access_step.PLANNED)
            step = self.db.execute("SELECT * FROM application_access_steps WHERE job_key=?", (key,)).fetchone()
            self.assertEqual(step["site"], expected, key)
            result = {"blocked": {"code": "AUTHENTICATION_REQUIRED", "wall": dict(WALL, **extra)}, "observed_origin": origin}
            self.assertEqual(access_outcomes.met_site(result), expected, key)   # the same rule for the forget check
        self.assertEqual(self.db.execute("SELECT origin FROM application_access_steps WHERE job_key='a'").fetchone()[0],
                         workday + "/en-US/careers/login")

    def test_p2_every_got_through_step_is_handled_and_a_contradicted_one_is_also_on_failures(self):
        since = self.now()
        for key, code, reason in (("j", "CAPTCHA_REQUIRED", "HUMAN_CHECK"), ("k", "AUTHENTICATION_REQUIRED", "SIGN_IN")):
            if key != "j":
                self.add_job(key, "https://%s/%s" % (SITE, key))
            self.assertEqual(self.session_met_wall(key=key), access_step.PLANNED)
            self.step_ends("SIGNED_IN", key=key)
            with self.db:
                access_outcomes.record(self.db, self.job(key), code, self.now(), reason=reason, wall=(WALL_SITE, ORIGIN))
        failures = {row["job_key"] for row, contradicted in access_step.not_through(self.db, since) if contradicted}
        handled = len(access_step.got_through(self.db))
        self.assertEqual(failures, {"k"})
        self.assertEqual(handled, 2)   # M1 a (2026-12-31): each sign-in is handled; k's later card is its own ask


    def run_step(self, report):
        """The due step's real `run`, its session scripted: it reports `report` as its access result."""
        step = dict(self.db.execute("SELECT * FROM application_access_steps WHERE job_key='j' AND state='DUE'").fetchone())

        def executor(worker, prompt, folder, timeout):
            (folder / "output.json").write_text(json.dumps({"request_id": "q", "binding": "b", "evidence": [],
                                                            "result_json": json.dumps({"access": report})}))
        request = {"request_id": "q", "binding": "b", "payload": {"url": "https://%s/j" % SITE, "job": {"job_key": "j"}}}
        access_step.run(self.db, {}, request, self.root / ("run%d" % step["id"]), 5, executor, step, step["site"], self.now(),
                        root=self.root)

    def test_k2_the_sites_own_words_reach_the_record_and_the_coordinator(self):
        words = "Something went wrong. Please try again."
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)
        self.run_step({"outcome": "SIGN_IN_REFUSED", "site_message": "  Something went wrong.\n Please try again. "})
        self.assertEqual(self.events(access_step.FINISHED_EVENT)[-1]["site_message"], words)
        self.assertEqual(self.session_met_wall(), access_step.PLANNED)
        coordinator = Coordinator(ABANDON)
        self.decide(coordinator)
        step = coordinator.packets[0]["sign_in"]["step"]
        self.assertEqual((step["outcome"], step["site_message"]), ("SIGN_IN_REFUSED", words))
        for bad in ("x" * (access_step.SITE_MESSAGE_LIMIT + 1), {"text": words}, 42, ""):
            self.assertIsNone(access_step._site_message({"access": {"site_message": bad}}), bad)


    def test_h1_each_directed_retry_waits_recoverys_growing_gaps_first(self):
        self.failed_step()
        for gap in application_recovery.UNREACHABLE_WAIT_MINUTES[:2]:
            decided = self.clock
            self.assertTrue(self.decide(Coordinator(retry("try after %d minutes" % gap))))
            step = dict(self.db.execute("SELECT * FROM application_access_steps WHERE state='DUE'").fetchone())
            at = (decided + dt.timedelta(minutes=gap)).isoformat()
            self.assertEqual((step["not_before"], self.job()["next_at"]), (at, at))
            early = (decided + dt.timedelta(minutes=gap - 1)).isoformat()
            self.assertIsNone(access_step.due(self.db, "j", SITE, early))          # nothing runs early
            self.assertEqual(access_step.due(self.db, "j", SITE, at)["id"], step["id"])
            self.step_ends("SIGN_IN_REFUSED")
            self.assertEqual(self.session_met_wall(), access_step.PLANNED)


if __name__ == "__main__":
    unittest.main()
