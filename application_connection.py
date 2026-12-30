import contextlib
import datetime as dt
import json
import sqlite3
import uuid

import applications
import browser_runtime
import desktop_adapter
import provider_limits
import reply_resume
import run_locks
import workflow_tasks


# At most this many AI coordinator admissions per job per scope (see `coordinator_admissions`).
# Reaching it is an orchestrator-side limit, not an AI judgment: application_recovery parks
# the job on an orchestrator hold instead of counting it as a coordinator failure.
COORDINATOR_ADMISSION_CAP = 5
COORDINATOR_CAP_CODE = "APPLICATION_COORDINATOR_ATTEMPTS_EXHAUSTED"
# The purposes the cap is counted by, each on its own (owner's pick Z3 b, 2026-12-29: sign-in recovery and
# application recovery each get COORDINATOR_ADMISSION_CAP per job and scope, same number and rule).
COORDINATOR_PURPOSE = "orchestrator_recovery"
SIGN_IN_PURPOSE = "sign_in_recovery"
# What one browser operation books against the daily allowance (equal to
# application_browser.MAX_SECONDS), and how many a submission books up front
# (`prepare_submission`: the submit session and its verify).
SECONDS_PER_OPERATION = 900
SUBMIT_OPERATIONS = 2


# A complete read (assessed ELIGIBLE and saved for reuse, `applications.process`) is recorded
# with this event; such a read never counts toward the three-inspect cap (owner, 2026-10-02).
# Only inconclusive reads count.
COMPLETE_READ_EVENT = applications.COMPLETE_READ_EVENT


# Chrome was held by another session (the contact finder) past `browser_wait_seconds`.
BROWSER_BUSY_CODE = "APPLICATION_BROWSER_BUSY"
# Capacity waits of Sidedoor's own browser (E7.T1): no try spent, no request, no reservation.
BROWSER_UNAVAILABLE_CODES = ("APPLICATION_BROWSER_RUNTIME_MISSING", "APPLICATION_BROWSER_PROFILE_IN_USE")
BROWSER_BUSY_RETRY_SECONDS = 300


@contextlib.contextmanager
def paced_until_done(paced):
    try:
        yield paced
    finally:
        paced.release()


class SessionYielded(applications.AdapterPending):
    """The session was stopped for an attended submit the user is waiting on and its request handed back
    (E16 Y1 c, session_yield.py). `applications.process` leaves the job as it was before the session, due now;
    anywhere else it is an ordinary wait for the browser."""

    def __init__(self, request_id, next_at):
        super().__init__(request_id, next_at)
        self.code = "DESKTOP_BROWSER_PENDING"


class CapacityWait(applications.AdapterPending):
    def __init__(self, code, next_at):
        super().__init__(code, next_at)
        self.code = code
        self.next_action = "Resume the same guarded application when browser capacity is available; no submission retry is authorized"


# PermissionWait, release_restored_permission_hold and reconcile_inherited_denials are deleted
# (owner, 2026-09-30: no remnants of permission denials): a browser refusal is an ordinary
# failed or blocked read on the ordinary retry and recovery path.


def moment(value):
    """A timezone-aware datetime for an ISO timestamp, or None."""
    try:
        parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def inspect_scope_start(database, job_key, now):
    """Start of the job's current inspect scope: the latest of the newest owner reopen grant
    for the job (grants never expire, owner 2026-09-28), its last recovery supersession, and the current inspect
    contract revision. Structural (timestamps from durable records) only."""
    import application_recovery
    starts = [moment(applications.READ_CONTRACT_REVISION_AT)]
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if {"application_reopen_grants", "application_reopen_grant_jobs"} <= tables:
        current = moment(now)
        for (reopened_at,) in database.execute("""SELECT consumed.reopened_at
                FROM application_reopen_grant_jobs AS consumed JOIN application_reopen_grants AS granted
                ON granted.authorization_id=consumed.authorization_id WHERE consumed.job_key=?""", (job_key,)):
            reopened = moment(reopened_at)
            if reopened and current and reopened <= current:
                starts.append(reopened)
    if "application_events" in tables:
        for (at,) in database.execute("SELECT at FROM application_events WHERE job_key=? AND event=?",
                                      (job_key, application_recovery.SUPERSEDED_EVENT)):
            starts.append(moment(at))
        # A per-job, owner-authorized scope reset (owner, 2026-09-22). The cap asks "would
        # another read tell us anything new?" and answers it from the job and the contract
        # timestamp - it cannot see that the READING CODE changed. Nineteen patches landed on
        # 2026-09-21/22 (the answer key twice, the question schema, what the read must judge
        # and emit); abstergo resolved 7 of 10 required answers under the old code and
        # resolves 10 of 10 under this one, with the same input. Bumping
        # READ_CONTRACT_REVISION_AT is the global form of this and grants every job a fresh
        # read at once; this is the same statement scoped to one job the owner names. The
        # other two per-job resets could not be used honestly: a reopen grant requires a
        # fresh terminal decision, and SUPERSEDED asserts the blocker is no longer raised,
        # which is untrue for a job whose questions really are unanswered.
        for (at,) in database.execute("SELECT at FROM application_events WHERE job_key=? AND event=?",
                                      (job_key, "APPLICATION_INSPECT_SCOPE_RESET")):
            starts.append(moment(at))
        # The user's own action on the job's Needs you card (I've signed in, the live view's Done, I've
        # confirmed it, Resend) or the setting they chose released its wait (E15): the user asked for
        # another try, as an owner reopen does. Try again on Applications already writes a reopen grant.
        # Never a release nobody asked for (a site that became free again).
        import access_outcomes
        for at, detail in database.execute("SELECT at,detail FROM application_events WHERE job_key=? AND event=?",
                                           (job_key, access_outcomes.RELEASED_EVENT)):
            try:
                outcome = json.loads(detail).get("outcome")
            except (TypeError, ValueError, AttributeError):
                continue
            if outcome in ("released", access_outcomes.SETTING_RELEASED):
                starts.append(moment(at))
    starts = [value for value in starts if value is not None]
    return max(starts) if starts else None


def result_source(result):
    """The `source` a stored read result carries (it names the session's trace hash), or None."""
    try:
        value = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    source = value.get("source") if isinstance(value, dict) else None
    return source if isinstance(source, str) and source else None


def complete_read_sources(database, job_key):
    """Sources of this job's reads recorded complete (COMPLETE_READ_EVENT)."""
    sources = set()
    for (detail,) in database.execute("SELECT detail FROM application_events WHERE job_key=? AND event=?",
                                      (job_key, COMPLETE_READ_EVENT)):
        try:
            source = json.loads(detail).get("source")
        except (TypeError, ValueError, AttributeError):
            continue
        if isinstance(source, str) and source:
            sources.add(source)
    return sources


def in_scope(created_at, since):
    created = moment(created_at)
    # An unparseable timestamp is counted: the cap errs towards fewer reads.
    return since is None or created is None or created >= since


class HostedDesktopAdapter(desktop_adapter.DesktopAdapter):
    # How long a session waits for Chrome while a contact-finder read holds it (owner,
    # 2026-10-02: the two "would need to take turns on it"); then a capacity wait, no try spent.
    browser_wait_seconds = run_locks.APPLICATION_BROWSER_WAIT_SECONDS

    def __init__(self, database, root, config, clock=applications.stamp, consumer=None):
        super().__init__(database, root, config, clock)
        import application_browser
        self.consumer = consumer or application_browser.consume
        settings = config.get("application_browser", {})
        # Owner, 2026-09-19: process every queued job each cycle, best effort; null means no
        # per-cycle cap (the daily compute budget still bounds the work).
        self.limit = settings.get("max_operations", 4)
        if self.limit is not None and (type(self.limit) is not int or self.limit < 1):
            raise ValueError("APPLICATION_BROWSER_OPERATION_LIMIT_INVALID")
        self.allocated = 0
        self.prepaid = {}
        workflow_tasks.initialize(database)

    def provider_gate(self, now):
        """Refuse new admissions while a recorded provider usage-limit wait is fresh.

        Each waiting item already carries the provider's reset as its next_at; this only stops
        new work from re-probing a refusing provider more than once per bounded backoff, so a
        restored subscription is noticed within the hour. Nothing is reserved or counted.
        """
        latest = self.database.execute("SELECT detail FROM application_events WHERE event=? ORDER BY id DESC LIMIT 1",
                                       (provider_limits.EVENT,)).fetchone()
        try:
            detail = json.loads(latest[0]) if latest else None
            resume = dt.datetime.fromisoformat(detail["resume_at"])
            probe = dt.datetime.fromisoformat(detail["observed_at"]) + dt.timedelta(seconds=provider_limits.BACKOFF_SECONDS)
        except (TypeError, KeyError, ValueError):
            return
        if dt.datetime.fromisoformat(now) < min(resume, probe):
            raise desktop_adapter.ProviderUsageWait("provider-usage-limit", detail["resume_at"])

    def provider_waited(self, job_key, detail, now, **extra):
        applications.event(self.database, job_key, provider_limits.EVENT, dict(detail, **extra), now)

    # 240 -> 480 with `application_browser.MAX_SECONDS` (owner, 2026-09-22). These two must
    # stay equal: this is what charges the daily allowance, and a session ceiling above it
    # would let a read run longer than the compute it booked.
    def reserve(self, operations, job_key, *, seconds_per_operation=SECONDS_PER_OPERATION, purpose="browser"):
        now = self.clock()
        self.provider_gate(now)
        if self.limit is not None and self.allocated + operations > self.limit:
            raise CapacityWait("APPLICATION_BROWSER_CYCLE_CAPACITY", desktop_adapter.later(now, 60))
        reservation = "application-browser:" + str(uuid.uuid4())
        self.last_reservation = reservation   # `recovery_decision` credits it back when no answer came
        with self.database:
            reserved = workflow_tasks.reserve_application_compute(self.database, reservation, job_key,
                now, operations * seconds_per_operation, self.config.get("timezone", "America/Los_Angeles"),
                daily_seconds=self.config.get("daily_compute_seconds", 10800))
            if reserved:
                # Remembered so the unused tail can be credited back once the operations this
                # booking covers have committed (`workflow_tasks.settle_browser_reservations`).
                # Only the browser purpose is tracked: the 30-second orchestrator-recovery
                # reservation is already smaller than any session it covers.
                if purpose == "browser":
                    workflow_tasks.track_browser_reservation(self.database, reservation, job_key,
                        operations, operations * seconds_per_operation, now)
                applications.event(self.database, job_key, "BROWSER_CAPACITY_RESERVED",
                    {"reservation": reservation, "operations": operations, "seconds": operations * seconds_per_operation,
                     "purpose": purpose,
                     "restart_policy": "Retain charge; never reuse a prior process's admission"}, now)
        if not reserved:
            reset = workflow_tasks.next_day_start(now, self.config.get("timezone", "America/Los_Angeles"),
                                                  workflow_tasks.day_start_hour(self.config))
            raise CapacityWait("APPLICATION_BROWSER_SHARED_BUDGET_EXHAUSTED", reset.astimezone(dt.timezone.utc).isoformat())
        self.allocated += operations

    def coordinator_admissions(self, job_key, now=None, purpose=COORDINATOR_PURPOSE):
        """Coordinator admissions counted against the cap in the job's CURRENT scope.

        Same scope as the inspect cap (`inspect_scope_start`: newest unexpired owner reopen
        grant, last recovery supersession, current contract revision): admissions spent in
        an earlier lifecycle do not starve an owner-authorized reopen of every decision.
        Nothing is erased; the ledger keeps every admission. `purpose`: whose admissions (Z3 b): application
        recovery's (COORDINATOR_PURPOSE) or sign-in recovery's (SIGN_IN_PURPOSE), each counted on its own.
        """
        import access_recovery
        import application_recovery
        since = inspect_scope_start(self.database, job_key, now or self.clock())
        admissions = sum(in_scope(row[0], since) for row in self.database.execute("""SELECT at FROM application_events
            WHERE job_key=? AND event='BROWSER_CAPACITY_RESERVED'
            AND json_extract(detail,'$.purpose')=?""", (job_key, purpose)))
        # Each coordinator call the provider refused for usage used one admission and made no
        # decision; it is not counted (recorded waits, plus failures recorded before the
        # refusal was classified whose saved executor log shows it).
        refused = sum(in_scope(row[0], since) for row in self.database.execute("""SELECT at FROM application_events
            WHERE job_key=? AND event=? AND json_extract(detail,'$.purpose')=?""",
            (job_key, provider_limits.EVENT, purpose)))
        # Nor is a call that got no answer back (owner, 2026-11-13: network, timeout, server error, key):
        # it used an admission and made no decision, so an outage never spends the scope's admissions.
        # Each purpose's own failure records: sign-in recovery's (`access_recovery`) for its admissions.
        failed = ((access_recovery.FAILED_EVENT,) * 2 if purpose == SIGN_IN_PURPOSE
                  else ("APPLICATION_RECOVERY_DECISION_FAILED", application_recovery.HOLD_REVIEW_FAILED_EVENT))
        refused += sum(in_scope(row[0], since) and (provider_limits.decision_limited(json.loads(row[1]))
                                                    or application_recovery.unreachable_record(json.loads(row[1])))
                       for row in self.database.execute(
            "SELECT at,detail FROM application_events WHERE job_key=? AND event IN (?,?)", (job_key,) + failed))
        return admissions - refused

    def coordinator_cap_reached(self, job_key, now=None, purpose=COORDINATOR_PURPOSE):
        return self.coordinator_admissions(job_key, now, purpose) >= COORDINATOR_ADMISSION_CAP

    def recovery_decision(self, packet):
        import application_recovery_decision
        import access_recovery
        job_key = packet["job"]["job_key"]
        purpose = SIGN_IN_PURPOSE if packet.get("recovery_kind") == access_recovery.KIND else COORDINATOR_PURPOSE
        if self.coordinator_cap_reached(job_key, purpose=purpose):
            raise RuntimeError(COORDINATOR_CAP_CODE)
        self.last_reservation = None
        booked_at = self.clock()
        self.reserve(1, job_key, seconds_per_operation=30, purpose=purpose)
        booked = self.last_reservation
        try:
            # The coordinator sees the whole raw résumé text saved at upload (owner, 2026-10-21, E4.T2).
            try:
                resume = reply_resume.context(self.root)
            except ValueError as error:
                resume = {"state": "UNAVAILABLE", "reason": str(error)}
            return application_recovery_decision.decide(self.root, self.config, dict(packet, candidate_resume=resume),
                                                        timeout=30)
        except Exception as error:
            limit = provider_limits.wait_of(error)
            if not limit:
                # A call that got no answer back spends none of the day's compute (owner, 2026-11-13): its
                # 30-second booking is credited back whole, so an outage cannot starve the browser work.
                import application_recovery
                booked = getattr(self, "last_reservation", None)
                if booked and application_recovery.failure_kind(error) == application_recovery.UNREACHABLE:
                    at = self.clock()
                    try:
                        with self.database:
                            workflow_tasks.refund_compute(self.database, booked, at, at, at, "coordinator call got no answer")
                    except (ValueError, sqlite3.Error):
                        pass   # a credit that cannot be recorded never changes what the failure is
                raise
            with self.database:
                self.provider_waited(job_key, limit.detail(), self.clock(), purpose=purpose,
                                     artifacts=getattr(error, "artifacts", None))
            raise desktop_adapter.ProviderUsageWait("coordinator:" + job_key, limit.next_at) from error
        finally:
            # Answered, failed or interrupted: the unused tail of the 30-second booking goes back,
            # measured from the booking to now (owner T2, 2026-11-19). A call with no answer was
            # already credited whole above; a credit is recorded once, so this adds nothing then.
            if booked:
                workflow_tasks.give_back_compute(self.database, booked, booked_at, self.clock(),
                                                 "coordinator call ended; unused tail of its reservation")

    def prepare_submission(self, job):
        if self.prepaid.get(job["job_key"], 0) < SUBMIT_OPERATIONS:
            self.reserve(SUBMIT_OPERATIONS, job["job_key"])
            self.prepaid[job["job_key"]] = SUBMIT_OPERATIONS

    def call(self, operation, payload):
        # The browser permission check before each request (item 2) is deleted (owner,
        # 2026-09-27); the browser platform still enforces its own permissions.
        try:
            body = self.request_body(operation, payload)
        except ValueError as error:
            return {"blocked": {"code": str(error), "next_action": "Verify official ATS destination and canonical requisition"}}
        if self.cached_available(operation, payload):
            return super().call(operation, payload)
        job_key = payload["job"]["job_key"]
        if operation == "inspect":
            # Keyed on the posting being read (job key, stored payload and destination URL),
            # not on the policy hash: an profile.json edit does not change the page
            # and must not buy three more reads of it. The policy still binds where it matters,
            # at the submit guard (`desktop_adapter.submission_gate` refuses POLICY_CHANGED).
            # The cap is per scope: claims made before the current scope started (an owner
            # reopen grant, a recovery supersession, or the current inspect contract) were
            # spent under a lifecycle or contract that no longer applies. Within a scope the
            # cap stays three; nothing is erased or un-counted in the ledger.
            since = inspect_scope_start(self.database, job_key, self.clock())
            # A read the provider refused for usage was never a read and spends no claim. A
            # complete read (saved for reuse when it was assessed ELIGIBLE) spends none either
            # (owner, 2026-10-02): the cap bounds repeated inconclusive reads, and a good read
            # that a compute wait kept from its submit is not one (Cyberdyne, 2026-10-02).
            complete = complete_read_sources(self.database, job_key)
            # Nor is the access step's own request a read of the posting, nor a read that ended at an
            # account wall the product answered with a step (E15, access_step.not_reads): wall, step and
            # the read after it used to be the whole three, so no second step could ever run.
            import access_step
            spared = access_step.not_reads(self.database, job_key)
            # Nor is the one read that timed out right after the user's step on a human check (E16.T3).
            import access_outcomes
            spared = set(spared) | access_outcomes.free_reads(self.database, job_key)
            reviewed = sum(row[1] for row in self.database.execute("""SELECT created_at,claims,result,request_id FROM desktop_requests
                WHERE job_key=? AND operation='inspect'
                AND json_extract(payload,'$.job.payload')=? AND json_extract(payload,'$.url')=?""",
                (job_key, body["job"]["payload"], body["url"]))
                if in_scope(row[0], since) and not provider_limits.stored_result_limited(row[2])
                and result_source(row[2]) not in complete and row[3] not in spared)
            if reviewed >= 3:
                # A step still to run is never left behind an exhausted job with no card: it is settled
                # as unknown and the wall goes to the user (the sign-in or unknown-outcome card).
                if self.database.in_transaction:
                    wall = access_step.settle_unrun(self.database, job_key, self.clock())
                else:
                    with self.database:
                        wall = access_step.settle_unrun(self.database, job_key, self.clock())
                if wall:
                    return {"blocked": {"code": wall, "next_action": access_step.NEXT_ACTION}}
                return {"blocked": {"code": "APPLICATION_BROWSER_INVESTIGATION_EXHAUSTED",
                    "next_action": "Orchestrator must review the saved browser findings and provide new verified evidence or an alternative official route; no repeated unchanged investigation"}}
        # One Chrome session at a time (state/browser.lock, owner 2026-10-02). Taken before any
        # compute is reserved or any request is created, and held until the session's result is
        # read, so a busy browser costs the job nothing: it waits as a capacity wait.
        # The provider pacing slot (2026-10-27) comes before the browser lock, never waited for while holding
        # it, and before any request is created or claimed, so the claim's lease starts after the wait. A
        # wait past provider_pacing.BROWSER_SLOT_WAIT_SECONDS is the short rate-limit wait: no try spent.
        import provider_pacing
        try:
            paced = provider_pacing.browser_slot(self.config)
        except provider_limits.ProviderUsageLimit as limit:
            raise desktop_adapter.ProviderUsageWait("pacing:" + job_key, limit.next_at) from limit
        # Holding the slot, the browser is waited for only briefly: busy, the slot is released at once and
        # the job retries after BROWSER_BUSY_RETRY_SECONDS as the same capacity wait (no try, no request).
        with paced_until_done(paced), run_locks.browser_session(
                self.root, wait_seconds=min(self.browser_wait_seconds, provider_pacing.BROWSER_LOCK_WAIT_SECONDS)) as free:
            if not free:
                raise CapacityWait(BROWSER_BUSY_CODE, desktop_adapter.later(self.clock(), BROWSER_BUSY_RETRY_SECONDS))
            # Sidedoor's browser runtime missing, or a Chrome already on its profile (E7.T1 review fix
            # 2): a capacity wait like a busy browser, before any reservation or request.
            code = browser_runtime.check_available(self.database, self.config, "APPLICATION_BROWSER_", "applications")
            if code:
                raise CapacityWait(code, desktop_adapter.later(self.clock(), BROWSER_BUSY_RETRY_SECONDS))
            import engines
            engine = engines.engine(self.config)
            missing = engine.wait(self.config)   # Codex: setup_steps.codex_wait, unchanged (U1 3e)
            if missing:
                # No usable engine (Codex 2026-10-23; Claude not found or signed out, U1 3e): before any
                # reservation or request, the job waits like a provider wait (no try spent, nothing
                # abandoned) and resumes after the backoff. The wait key names the engine ("codex:" kept).
                raise desktop_adapter.ProviderUsageWait(engine.name + ":" + job_key, missing.next_at)
            if self.prepaid.get(job_key, 0):
                self.prepaid[job_key] -= 1
            else:
                self.reserve(1, job_key)
            try:
                return super().call(operation, payload)
            except applications.AdapterPending as pending:
                request = self.database.execute("SELECT operation,state,job_key,attempt_id FROM desktop_requests WHERE request_id=?",
                                                (pending.request_id,)).fetchone()
                if (not request or request["state"] != "PENDING" or request["operation"] != operation
                        or request["job_key"] != job_key or request["attempt_id"] != body["attempt_id"]):
                    raise
                # E16.T2: a job whose attended submit the user asked for from its card gets an attended
                # session (attended_submit.claim: a submit only, once); every other session is as ever.
                import attended_submit
                if operation == "submit" and attended_submit.unwatched(self.database, job_key, self.clock()):
                    # Its card stopped being watched since the round checked: no session, attended or not
                    # (the check is on the form). The request is answered as stopped on the check and the
                    # job waits for its card again, with no try spent (attended_submit.hand_back).
                    attended_submit.hand_back(self.database, self.root, job_key, pending.request_id, self.clock())
                    return super().call(operation, payload)
                session_config = attended_submit.claim(self.database, self.config, job_key, operation,
                                                       pending.request_id, self.clock())
                try:
                    summary = self.consumer(self.root, self.database, session_config, pending.request_id)
                finally:
                    if session_config is not self.config:
                        attended_submit.ended(self.database, job_key, pending.request_id, self.clock())
                if isinstance(summary, dict) and summary.get("yielded") is True:
                    raise SessionYielded(pending.request_id, self.clock())
                self.provider_refusal(pending.request_id, job_key)
                return super().call(operation, payload)

    def provider_refusal(self, request_id, job_key):
        """Record and raise the wait when the provider refused the consumed read for usage."""
        request = self.database.execute("SELECT state,result FROM desktop_requests WHERE request_id=?", (request_id,)).fetchone()
        resume = provider_limits.stored_wait(request["result"]) if request and request["state"] == "DONE" else None
        if not resume:
            return
        now = self.clock()
        detail = json.loads(request["result"])["error"]
        with self.database:
            self.database.execute("UPDATE desktop_requests SET state='CONSUMED' WHERE request_id=? AND state='DONE'", (request_id,))
            desktop_adapter.record(self.database, request_id, provider_limits.EVENT, now,
                                   {"resume_at": resume, "counts_as_read": False, "counts_as_failure": False})
            self.provider_waited(job_key, {key: detail.get(key) for key in (
                "code", "resume_at", "stated_reset", "observed_at", "provider_message", "counts_as_attempt", "counts_as_failure")},
                now, request_id=request_id, purpose="browser")
        raise desktop_adapter.ProviderUsageWait(request_id, resume)
