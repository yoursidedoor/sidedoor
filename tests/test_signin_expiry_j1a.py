"""J1 a (owner, 2026-12-30): a sign-in that got through is used in the same applications run, not the next
one an hour later (Nvidia's Workday ended the login in between). Offline: no browser, no AI, no network."""
import profile_home  # noqa: F401 (a temporary SIDEDOOR_HOME, never the real one)
import json
import unittest
from unittest import mock

import access_outcomes
import access_step
import applications
import test_access_outcomes_e15_t1 as walls


class SignInUsedAtOnce(unittest.TestCase):
    for _name in ("setUp", "connect", "write_config", "review", "job", "advance", "cycle", "row", "second_job"):
        locals()[_name] = getattr(walls.AccessOutcomeTests, _name)
    del _name

    def run_round(self, outcome, every_time=False):
        """One round in which the job's first turn is a sign-in step ending with `outcome`."""
        order = []

        def process(database, job, *args, **kwargs):
            order.append(job["job_key"])
            if job["job_key"] == self.key and (every_time or order.count(self.key) == 1):
                with database:
                    applications.event(database, self.key, access_step.FINISHED_EVENT,
                                       {"site": "careers.example.com", "kind": "ACCESS", "outcome": outcome}, self.now)
                    database.execute("UPDATE application_jobs SET state='RETRY_WAIT',blocker=NULL,next_at=NULL "
                                     "WHERE job_key=?", (self.key,))

        with mock.patch.object(applications, "process", process):
            self.cycle()
        return order

    def test_a_step_that_got_in_is_followed_by_the_jobs_application_in_the_same_run(self):
        order = self.run_round("SIGNED_IN")
        self.assertEqual(order.count(self.key), 2, order)
        self.assertEqual(order[order.index(self.key) + 1], self.key, order)   # next, while the login is fresh

    def test_taken_once_per_run_even_if_it_signs_in_again(self):
        self.assertEqual(self.run_round("SIGNED_IN", every_time=True).count(self.key), 2)

    def test_a_step_that_did_not_get_in_waits_for_the_next_run(self):
        self.assertEqual(self.run_round("SIGN_IN_REFUSED").count(self.key), 1)

    def test_the_users_sign_in_on_a_card_takes_every_job_it_released(self):
        other = self.second_job()
        at = applications.stamp()
        with self.database:
            before = applications._last_event_id(self.database)
            for key in (self.key, other):
                self.database.execute(
                    f"INSERT INTO {access_outcomes.TABLE}(job_key,host,wall,reason,source,since,deadline,state,ended_at,"
                    "outcome,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (key, "careers.example.com", "AUTHENTICATION_REQUIRED", "SIGN_IN", "session", at, at,
                     access_outcomes.RESOLVED, at, "released", at))
            access_step.user_signed_in(self.database, self.key, "careers.example.com", at)
        self.assertEqual(applications.signed_in_since(self.database, before), [self.key, other])
        self.assertEqual(applications.signed_in_since(self.database, before, only={other}), [other])
        self.assertEqual(applications.signed_in_since(self.database, applications._last_event_id(self.database)), [])

    def test_a_press_during_the_run_moves_a_later_job_up_and_takes_it_once(self):
        middle, pressed = self.second_job("456"), self.second_job("789")
        order = []

        def process(database, job, *args, **kwargs):
            order.append(job["job_key"])
            if len(order) == 1:   # the user presses "I've signed in" for `pressed` while the first job runs
                at = applications.stamp()
                with database:
                    database.execute(
                        f"INSERT INTO {access_outcomes.TABLE}(job_key,host,wall,reason,source,since,deadline,state,"
                        "ended_at,outcome,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (pressed, "careers.example.com", "AUTHENTICATION_REQUIRED", "SIGN_IN", "session", at, at,
                         access_outcomes.RESOLVED, at, "released", at))
                    access_step.user_signed_in(database, pressed, "careers.example.com", at)

        with mock.patch.object(applications, "process", process):
            self.cycle()
        self.assertEqual(sorted(order), sorted([self.key, middle, pressed]), order)   # each job once
        self.assertEqual(order.index(pressed), 1, order)                               # moved up, next after the first

    def test_a_press_made_between_two_jobs_is_not_missed(self):
        """T2 (U4): a press recorded after one job's scan and before the next job starts is seen after that job."""
        first_middle, second_middle, pressed = self.second_job("456"), self.second_job("567"), self.second_job("789")
        order, presses = [], []
        import session_yield
        real = session_yield.take_stopped

        def take_stopped():   # runs after the J1a scan of each job: the dashboard's press lands here, once
            if not presses:
                presses.append(1)
                at = applications.stamp()
                with self.database:
                    self.database.execute(
                        f"INSERT INTO {access_outcomes.TABLE}(job_key,host,wall,reason,source,since,deadline,state,"
                        "ended_at,outcome,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (pressed, "careers.example.com", "AUTHENTICATION_REQUIRED", "SIGN_IN", "session", at, at,
                         access_outcomes.RESOLVED, at, "released", at))
                    access_step.user_signed_in(self.database, pressed, "careers.example.com", at)
            return real()

        with mock.patch.object(applications, "process", lambda database, job, *a, **k: order.append(job["job_key"])), \
                mock.patch.object(session_yield, "take_stopped", take_stopped):
            self.cycle()
        self.assertEqual(order, [self.key, first_middle, pressed, second_middle], order)

    def test_a_finished_job_is_not_taken_again(self):
        with self.database:
            self.database.execute("UPDATE application_jobs SET state='ABANDONED' WHERE job_key=?", (self.key,))
        self.assertIsNone(applications.due_now(self.database, self.key, applications.stamp()))


if __name__ == "__main__":
    unittest.main()
