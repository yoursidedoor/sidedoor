"""Outreach follows the application step (owner, 2026-12-14, picks G1 a, G2, G3 a, G4 b).

Research drafts a role's contacts early, before the application step has read the posting. This module
is THE one answer to "may outreach for this role go ahead?", asked by research drafting
(`research_workflow`), the contact finder (`linkedin_contacts.schedule`), note writing and queueing
(`outreach_agent.prepare_drafts`, `outreach_promotion._validate`), the Approvals list
(`approvals.waiting_read`) and the send path (`outreach.cycle`, `outreach.local_gates`), in both
approval modes. `decide` returns one of:

- STOP (with the reason code): the application step said the role is INELIGIBLE, found the posting
  closed (ABANDONED as POSTING_CLOSED or ACCESS_POSTING_CLOSED), or found it a duplicate of an
  application already on record before Sidedoor (DUPLICATE as EXISTING_*) (G1 a). Its unsent notes are
  cancelled with the reason (`cancel_stopped`, every send cycle) and no new note is drafted for it. A
  note already sent is history and is never touched. A STOP that later turns into ALLOW (a Try again)
  lets drafting go on again (`outreach_agent.reopen_application_stopped_tasks`, G9).
- A same-posting copy (DUPLICATE as SAME_POSTING_AS_EXISTING_JOB) does not stop by itself (G5): the
  job its SAME_POSTING_LINKED event names (`same_as`) is followed and decided on, with a cycle guard.
- A FIRST_MESSAGE (the note held back for a free account until the invitation is accepted) to a person
  who already has an initial_sent is never stopped, held or cancelled (G6 a).
- WAIT: the role goes to the application step and the step has not checked it yet (G4 b). Its note may
  be written, but it is not shown on Approvals and never sent until the step has checked the job.
- ALLOW: anything else. "Checked" is any verdict or outcome of the step for the role: an eligibility
  check on record (ELIGIBILITY_CHECKED or a saved review), a submission under way, or any final state.
  Every other outcome keeps outreach (G2, G3 a): SUBMITTED, EXHAUSTED, the user's reject on Approvals
  or Abandon, an access wall abandonment (ACCESS_BLOCKED_*), and so on. A job held BLOCKED after its
  eligibility check (an unknown submission outcome, a question for the user) is checked, and so is a job
  held before its first read on PRIOR_APPLICATION_IDENTITY_UNRESOLVED (G7).

The 7-day content age of a note (`outreach_content_max_age_seconds`) does not count the wait (G8): its
clock starts at the moment the step checked the job when the note actually waited for it (`content_clock`).

Which roles go to the application step, and "no job yet" versus "never a job": research's drafts are
committed by `research_workflow.process_research`, and in the same call (`parallel_research`
accept_research) `orchestrator.store_research` records each stored role as an application job
(`applications.ingest`) a moment later. The contact finder drafts only for roles research already
stored. A note can be shown or sent only after it was written and checked (`outreach_agent`: AI calls)
and queued, long after that moment. So, where this is asked, a research role with a job that the step
has not checked waits (WAIT), and a role with no job is one the step never received: store_research
refused or never reached it (an entry it could not save, a role past its 60-role cap, a run cut off
between the two writes). Such a role behaves as before this change (ALLOW). With the application step
off (`applications_enabled` false, or the monitor-only scope) no job is ever read, so nothing waits
either. A note that is not a research draft (a follow-up, a reply) or names no role: ALLOW.

The job is found as `applications.ingest` resolves it: the posting's URL key first
(`application_source_keys`), then an alias (`application_aliases`), then the draft's own job_key.
"""

import json

import log


LOG = log.get(__name__)
WAIT, ALLOW, STOP = "WAIT", "ALLOW", "STOP"
WAIT_CODE = "WAITING_FOR_APPLICATION_CHECK"
INELIGIBLE_CODE = "APPLICATION_INELIGIBLE"
POSTING_CLOSED_CODE = "APPLICATION_POSTING_CLOSED"
DUPLICATE_CODE = "APPLICATION_DUPLICATE"
STOP_CODES = frozenset({INELIGIBLE_CODE, POSTING_CLOSED_CODE, DUPLICATE_CODE})
# The job's blocker when it was closed because the posting closed (`access_outcomes`): a plain close,
# or one while it waited behind a sign-in or a check.
POSTING_CLOSED_BLOCKERS = frozenset({"POSTING_CLOSED", "ACCESS_POSTING_CLOSED"})
SAME_POSTING_BLOCKER = "SAME_POSTING_AS_EXISTING_JOB"     # posting_judge.SAME_JOB_BLOCKER
SAME_POSTING_EVENT = "SAME_POSTING_LINKED"                # applications.LISTING_LINK_DUPLICATE_EVENT
PRIOR_IDENTITY_BLOCKER = "PRIOR_APPLICATION_IDENTITY_UNRESOLVED"   # external_history.gate
CHECKED_EVENT = "ELIGIBILITY_CHECKED"
# Events that mark the step's first verdict or outcome on a job (`applications.hold` names its event
# after the state): when the wait for the step ended (G8).
OUTCOME_EVENTS = (CHECKED_EVENT, "SUBMITTED", "DUPLICATE", "INELIGIBLE", "EXHAUSTED", "ABANDONED",
                  "WORKER_SUBMISSION_STARTED")
STOPPED_EVENT = "OUTREACH_STOPPED"
SOURCE_KIND = "rw_drafts"     # outreach_promotion.SOURCE_KIND
UNSENT_STATES = ("PENDING", "BLOCKED", "AWAITING_APPROVAL")   # pick_changes.UNSENT_STATES
STOPPED, CHECKED, UNCHECKED = "STOPPED", "CHECKED", "UNCHECKED"


def _tables(database):
    return {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def load_config():
    """The app's config (`dashboard.load_config`), for callers that are not handed one."""
    import resources
    try:
        config = resources.read_json("config.json")
    except (OSError, ValueError):
        return {}
    return config if isinstance(config, dict) else {}


def applications_on(config):
    """Does the application step run at all (`orchestrator.application_cycle`'s own test)?"""
    return (isinstance(config, dict) and bool(config.get("applications_enabled", False))
            and config.get("scope") != "monitor_existing_pipeline")


class Gate:
    """The rule over one database for one pass (a send cycle, an Approvals listing, a sweep): the table
    list and the config are read once (G12), not once per note."""

    def __init__(self, database, config=None):
        self.database = database
        self._config = config
        self.tables = _tables(database)

    @property
    def config(self):
        if self._config is None:
            self._config = load_config()
        return self._config

    # --- the job ---------------------------------------------------------------------------------

    def _by_key(self, key):
        if "application_jobs" not in self.tables:
            return None
        if "application_aliases" in self.tables:
            alias = self.database.execute("SELECT canonical_key FROM application_aliases WHERE alias_key=?", (key,)).fetchone()
            key = alias[0] if alias else key
        row = self.database.execute("SELECT job_key,state,blocker,updated_at FROM application_jobs WHERE job_key=?",
                                    (key,)).fetchone()
        return {"job_key": row[0], "state": row[1], "blocker": row[2], "updated_at": row[3]} if row else None

    def job(self, job_key, url, company):
        """The application job recorded for this role, as `applications.ingest` resolves it, or None."""
        if not isinstance(job_key, str) or not job_key or "application_jobs" not in self.tables:
            return None
        import applications
        try:
            source_key = applications.posting_source_key({"company": company, "url": url}) if url and company else None
        except (KeyError, TypeError, ValueError, AttributeError):
            source_key = None
        owner = (self.database.execute("SELECT job_key FROM application_source_keys WHERE source_key=?",
                                       (source_key,)).fetchone()
                 if source_key and "application_source_keys" in self.tables else None)
        return self._by_key(owner[0] if owner else job_key)

    def _event(self, key, event, column="1"):
        """The latest `event` of this job (its `column`), or None."""
        if "application_events" not in self.tables:
            return None
        return self.database.execute("SELECT " + column + " FROM application_events WHERE job_key=? AND event=? "
                                     "ORDER BY id DESC LIMIT 1", (key, event)).fetchone()

    def _same_as(self, found):
        row = self._event(found["job_key"], SAME_POSTING_EVENT, "detail")
        try:
            same_as = json.loads(row[0]).get("same_as") if row else None
        except (TypeError, ValueError, AttributeError):
            return None
        return same_as if isinstance(same_as, str) and same_as else None

    def _checked(self, found):
        import applications
        if (found["state"] in applications.FINAL or found["state"] in applications.UNCERTAIN
                or found["blocker"] == PRIOR_IDENTITY_BLOCKER):
            return True
        return bool(self._event(found["job_key"], CHECKED_EVENT)
                    or ("application_reviews" in self.tables and self.database.execute(
                        "SELECT 1 FROM application_reviews WHERE job_key=? LIMIT 1", (found["job_key"],)).fetchone()))

    def outcome(self, found, seen=frozenset()):
        """(STOPPED, code) | (CHECKED, None) | (UNCHECKED, None) for an application job."""
        if found["state"] == "INELIGIBLE":
            return STOPPED, INELIGIBLE_CODE
        if found["state"] == "ABANDONED" and found["blocker"] in POSTING_CLOSED_BLOCKERS:
            return STOPPED, POSTING_CLOSED_CODE
        if found["state"] == "DUPLICATE":
            if found["blocker"] != SAME_POSTING_BLOCKER:
                return STOPPED, DUPLICATE_CODE        # an application on record before Sidedoor (EXISTING_*)
            # A copy of another listing of the same posting (G5): decided by the job that carries it.
            target = self._same_as(found)
            followed = self._by_key(target) if target and target not in seen else None
            if followed is None or followed["job_key"] in seen | {found["job_key"]}:
                return CHECKED, None
            return self.outcome(followed, seen | {found["job_key"]})
        return (CHECKED if self._checked(found) else UNCHECKED), None

    def checked_at(self, found):
        """When the step first reached a verdict or outcome for this job (G8), or None."""
        if "application_events" not in self.tables:
            return None
        marks = ",".join("?" for unused in OUTCOME_EVENTS)
        times = [row[0] for row in self.database.execute(
            "SELECT MIN(at) FROM application_events WHERE job_key=? AND (event IN (" + marks + ") "
            "OR (event='BLOCKED' AND json_extract(detail,'$.code')=?))",
            (found["job_key"], *OUTCOME_EVENTS, PRIOR_IDENTITY_BLOCKER)) if row[0]]
        if "application_reviews" in self.tables:
            times += [row[0] for row in self.database.execute(
                "SELECT MIN(observed_at) FROM application_reviews WHERE job_key=?", (found["job_key"],)) if row[0]]
        return _latest_first(times)       # no outcome event and no saved review: no time (G15)

    def created_at(self, found):
        """When the job was recorded (its first event), or None."""
        if "application_events" not in self.tables:
            return None
        row = self.database.execute("SELECT MIN(at) FROM application_events WHERE job_key=?", (found["job_key"],)).fetchone()
        return row[0] if row else None

    # --- notes ---------------------------------------------------------------------------------------

    def first_message_due(self, draft):
        """Has this person already had an initial_sent (G6 a: the note waiting for acceptance goes)?"""
        if "engagement_events" not in self.tables or not isinstance(draft.get("profile"), str):
            return False
        import engagement
        from orchestrator import profile_key
        try:
            identities = engagement.identity_keys(self.database, profile_key(draft["profile"]))
        except (ValueError, TypeError):
            return False
        marks = ",".join("?" for unused in identities)
        return bool(self.database.execute("SELECT 1 FROM engagement_events WHERE kind='initial_sent' AND identity IN ("
                                          + marks + ") LIMIT 1", identities).fetchone())

    def for_draft(self, draft):
        """(WAIT | ALLOW | STOP, code or None) for a research draft (job_key, source_url, company)."""
        found = self.job(draft.get("job_key"), draft.get("source_url"), draft.get("company")) \
            if isinstance(draft, dict) else None
        if found is None:
            return ALLOW, None          # a role the application step never received (module docstring)
        kind, code = self.outcome(found)
        if kind == CHECKED or self.first_message_due(draft):
            return ALLOW, None
        if kind == STOPPED:
            return STOP, code
        return (WAIT, WAIT_CODE) if applications_on(self.config) else (ALLOW, None)

    def draft_stopped(self, draft):
        """The STOP code for a research draft, or None (no config needed)."""
        found = self.job(draft.get("job_key"), draft.get("source_url"), draft.get("company")) \
            if isinstance(draft, dict) else None
        if found is None:
            return None
        kind, code = self.outcome(found)
        return code if kind == STOPPED and not self.first_message_due(draft) else None

    def role_stopped(self, role):
        """The STOP code for a research role (an opportunity: job_key, url, company), or None."""
        found = self.job(role.get("job_key"), role.get("url"), role.get("company")) if isinstance(role, dict) else None
        if found is None:
            return None
        kind, code = self.outcome(found)
        return code if kind == STOPPED else None

    def draft_of(self, action):
        if isinstance(action, str):
            try:
                action = json.loads(action)
            except ValueError:
                return None
        source = action.get("source") if isinstance(action, dict) else None
        if not isinstance(source, dict) or source.get("kind") != SOURCE_KIND or "rw_drafts" not in self.tables:
            return None
        row = self.database.execute("SELECT payload FROM rw_drafts WHERE identity=? AND version=?",
                                    (source.get("identity"), source.get("version"))).fetchone()
        try:
            draft = json.loads(row[0]) if row else None
        except (TypeError, ValueError):
            return None
        return draft if isinstance(draft, dict) else None

    def for_action(self, action):
        """`for_draft` for an outreach action queued from a research draft; ALLOW for any other."""
        draft = self.draft_of(action)
        return (ALLOW, None) if draft is None else self.for_draft(draft)

    def for_action_id(self, action_id):
        """`for_action` for the outreach action with this id (a campaign launch's preparation action)."""
        if not isinstance(action_id, str) or "outreach_actions" not in self.tables:
            return ALLOW, None
        row = self.database.execute("SELECT payload FROM outreach_actions WHERE action_id=?", (action_id,)).fetchone()
        return (ALLOW, None) if row is None else self.for_action(row[0])

    def content_clock(self, action, stated):
        """The time a note's content age counts from (G8, G14): the moment the step checked its role when
        the note actually waited for that check (applications on, and the job already recorded and not yet
        checked when the note was verified); otherwise its own `stated` time, as before."""
        draft = self.draft_of(action)
        found = self.job(draft.get("job_key"), draft.get("source_url"), draft.get("company")) if draft else None
        if found is None or not stated or not applications_on(self.config):
            return stated
        checked, created = self.checked_at(found), self.created_at(found)
        if not checked or not created:
            return stated
        if _latest_first([created, stated]) != created or _latest_first([checked, stated], latest=True) != checked:
            return stated               # the job came after the note was verified, or was checked before it
        return checked


def _latest_first(values, latest=False):
    """The earliest (or latest) of these ISO times, or None; unreadable ones are left out."""
    import engagement
    parsed = []
    for value in values:
        try:
            parsed.append((engagement.timestamp(value), value))
        except (TypeError, ValueError):
            continue
    if not parsed:
        return None
    return (max if latest else min)(parsed)[1]


# --- module-level entry points (one Gate per call) ------------------------------------------------------

def job(database, job_key, url, company):
    return Gate(database).job(job_key, url, company)


def for_role(database, role, config=None):
    if not isinstance(role, dict):
        return ALLOW, None
    return Gate(database, config).for_draft({"job_key": role.get("job_key"), "source_url": role.get("url"),
                                             "company": role.get("company")})


def role_stopped(database, role):
    return Gate(database).role_stopped(role)


def for_draft(database, draft, config=None):
    return Gate(database, config).for_draft(draft) if isinstance(draft, dict) else (ALLOW, None)


def draft_stopped(database, draft):
    return Gate(database).draft_stopped(draft) if isinstance(draft, dict) else None


def for_action(database, action, config=None):
    return Gate(database, config).for_action(action)


def for_action_id(database, action_id, config=None):
    return Gate(database, config).for_action_id(action_id)


def content_clock(database, action, stated, config=None):
    """`Gate.content_clock`; a failed read leaves the stated time as it is."""
    try:
        return Gate(database, config).content_clock(action, stated)
    except Exception:          # the age check then decides on the stated time, as before
        LOG.exception("Could not read when the application step checked this note's role")
        return stated


def cancel_stopped(database, now):
    """Cancel every unsent note whose role the application step stopped (G1 a): unclaimed actions queued
    from research drafts, waiting to be sent, held by a gate or waiting on Approvals. A claimed or sent
    action, and a FIRST_MESSAGE to a person already invited (G6 a), are never touched. The reason is kept
    on the action (`result.application_step`) and once per cancellation on its job (`OUTREACH_STOPPED`).
    Writes in `engagement.transaction` (a savepoint inside a caller's transaction). Returns the cancelled
    action ids."""
    gate = Gate(database)
    if not {"outreach_actions", "outreach_action_claims", "rw_drafts", "application_jobs"} <= gate.tables:
        return []
    import engagement
    now = now if isinstance(now, str) else now.isoformat()
    marks = ",".join("?" for unused in UNSENT_STATES)
    rows = database.execute("SELECT action_id,state,payload,payload_hash FROM outreach_actions WHERE claimed_at IS NULL "
                            "AND state IN (" + marks + ")", UNSENT_STATES).fetchall()
    cancelled, by_job = [], {}
    for action_id, state, payload, payload_hash in rows:
        draft = gate.draft_of(payload)
        code = gate.draft_stopped(draft) if draft else None
        if not code:
            continue
        found = gate.job(draft.get("job_key"), draft.get("source_url"), draft.get("company"))
        with engagement.transaction(database):
            if database.execute("SELECT 1 FROM outreach_action_claims WHERE action_id=?", (action_id,)).fetchone():
                continue
            changed = database.execute(
                "UPDATE outreach_actions SET state='CANCELLED',result=? WHERE action_id=? AND state=? AND payload_hash=? "
                "AND claimed_at IS NULL",
                (json.dumps({"promotion_hold": [code], "application_step": {
                    "at": now, "reason": code, "job_key": found["job_key"], "job_state": found["state"],
                    "job_blocker": found["blocker"], "previous_state": state}}), action_id, state, payload_hash))
            if changed.rowcount:
                cancelled.append(action_id)
                by_job.setdefault((found["job_key"], code), []).append(action_id)
    if by_job:
        import applications
        with engagement.transaction(database):
            for (job_key, code), actions in by_job.items():
                applications.event(database, job_key, STOPPED_EVENT, {"outcome_code": code, "cancelled_actions": actions}, now)
        LOG.info("Cancelled %d unsent outreach notes for roles the application step stopped", len(cancelled))
    return cancelled
