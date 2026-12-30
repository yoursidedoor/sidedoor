"""Sign-in recovery (owner's picks R1, R2; 2026-12-29): the application recovery AI steers the sign-in step.

The access step (`access_step`) plans ONE sign-in step per job and site. Until now its outcome was final: it
got the job through, or the job waited on the user with a sign-in card. Real incident: the step reported
SIGNED_IN on the wrong site, the job met the same wall an hour later, and it just waited on the user.

When. Under "Sign in and create accounts for me", at the two points where `access_step.on_wall` would
otherwise make the job wait on the user (the hooks there):
- `step_failed`: a sign-in step ended without getting in (its outcome was just read);
- `wall_again`: a step reported it got in, and the job then met the same account wall on the same site.
Each records the question (both sessions' records: the step's FINISHED record and the application session's
wall description) and makes the job due again with no wait. The coordinator is asked from the job's next
pass on the ordinary pipeline (`decide`, called by `applications.process`), never inside the transaction
that records the wall.

Who decides. The SAME coordinator as application recovery: `adapter.recovery_decision` (its executor, its
admission booking and cap) and `application_recovery_decision.decide` (its schema RETRY/RELEASE/ABANDON with
method and instructions, its validation), with sign-in guidance in the prompt
(`application_recovery_decision.sign_in_decision_prompt`):
- RETRY: one more sign-in step carrying the coordinator's directions (stored with the step, given to the
  step's prompt as request.access.directions, `directions`);
- RELEASE: the job goes back to its ordinary application path;
- ABANDON: the job goes to the user's sign-in card with its usual WAIT_DAYS wait (`access_outcomes.record`,
  the reason the step's outcome gave, as before). Recovery never closes the job.

The stops are application recovery's own (owner: "dont create a new stopping mechanism"):
- application_recovery.MAX_RECOVERY_ATTEMPTS directed tries per recovery, then the card;
- application_connection.COORDINATOR_ADMISSION_CAP coordinator decisions per scope, counted apart from
  application recovery's (owner's pick Z3 b: application_connection.SIGN_IN_PURPOSE; the adapter refuses
  past it with COORDINATOR_CAP_CODE): the card;
- application_recovery.UNREADABLE_LIMIT answers that cannot be used (waits UNREADABLE_WAIT_MINUTES between):
  the card;
- an unreachable AI (application_recovery.failure_kind) is a wait with UNREACHABLE_WAIT_MINUTES gaps, never
  counted (application_recovery.consecutive_unreachable; the adapter refunds its admission and compute);
- no time limit.
One recovery per job and site until something has changed (access_step's epoch: a wait of the job). After the
coordinator's RELEASE the same wall goes back to it (owner's pick Z2), bounded by the stops above only.

What it never changes: nothing happens while a submission may have reached the employer
(`applications.uncertain_submission`); the step's tools, its passwords and its sign-up and reset rules are
decided by `access_step` alone (`run`, `session`, `sign_up_allowed`, `own_account`) whatever the directions
say; human checks never reach here (the step's HUMAN_CHECK is seen at once and is not a sign-in wall).
"""

import datetime as dt
import json

import access_outcomes
import access_step
import application_recovery
import applications


STARTED_EVENT = "ACCESS_RECOVERY_STARTED"
ASKED_EVENT = "ACCESS_RECOVERY_ASKED"          # a question for the coordinator, pending until DECIDED or ENDED
DECIDED_EVENT = "ACCESS_RECOVERY_DECIDED"
FAILED_EVENT = "ACCESS_RECOVERY_DECISION_FAILED"
ENDED_EVENT = "ACCESS_RECOVERY_ENDED"
EVENTS = (STARTED_EVENT, ASKED_EVENT, DECIDED_EVENT, FAILED_EVENT, ENDED_EVENT)
STEP_FAILED, GOT_THROUGH_CONTRADICTED = "STEP_FAILED", "GOT_THROUGH_CONTRADICTED"
WALL_AFTER_RELEASE = "WALL_AFTER_RELEASE"      # the same wall after the coordinator's RELEASE (owner's pick Z2)
KIND = "SIGN_IN"                                # the packet's recovery_kind (the coordinator's sign-in guidance)
METHOD = "sign_in_step"
METHODS = {METHOD: "One more run of Sidedoor's sign-in step on this site, under its fixed rules and tools, "
                   "carrying your directions: the page to start from, which way in to use, what went wrong before"}


def _events(database, job_key):
    found = []
    for row_id, event, detail in database.execute(
            "SELECT id,event,detail FROM application_events WHERE job_key=? AND event IN (%s) ORDER BY id"
            % ",".join("?" * len(EVENTS)), (job_key,) + EVENTS):
        try:
            value = json.loads(detail)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            found.append((row_id, event, value))
    return found


def lifecycle(database, job_key, site):
    """The job's newest recovery on `site`: (its STARTED detail with `id`, [(id, event, detail)] after it),
    or (None, [])."""
    start, items = None, []
    for row_id, event, value in _events(database, job_key):
        if value.get("site") != site:
            continue
        if event == STARTED_EVENT:
            start, items = dict(value, id=row_id), []
        elif start is not None:
            items.append((row_id, event, value))
    return start, items


def _retries(items):
    return sum(1 for _, event, value in items
               if event == DECIDED_EVENT and (value.get("decision") or {}).get("action") == "RETRY")


def _record(database, job_key, step):
    """The step's record: its own row (site, kind, outcome, start page) and what its ACCESS_STEP_FINISHED
    event adds (the newest for this job on the step's own site, which `run` writes as it settles the row)."""
    own = {"step_id": step["id"], "site": step["site"], "kind": step["kind"], "outcome": step["outcome"],
           "origin": step["origin"] if "origin" in step.keys() else None}
    for (detail,) in database.execute("SELECT detail FROM application_events WHERE job_key=? AND event=? ORDER BY id DESC",
                                      (job_key, access_step.FINISHED_EVENT)):
        try:
            value = json.loads(detail)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and value.get("site") == step["site"]:
            return dict({"site_message": None}, **dict(value, **own))   # K2 a: the site's own words, when kept
    return dict(own, site_message=None)


def _released(items):
    """True when this recovery's latest ending was the coordinator's RELEASE (owner's pick Z2, 2026-12-29:
    the same wall after a release goes to the coordinator again, bounded by the existing stops only)."""
    ends = [value for _, event, value in items if event == ENDED_EVENT]
    return bool(ends) and ends[-1].get("outcome") == "RELEASED"


def _session(database, job_key):
    """The application session that met the wall: the job's newest never-armed read or submit whose result
    carries a wall description (`access_outcomes.description_of`: the AI's cleaned values and the
    observed_origin), as {code, next_action, wall}; None when there is none."""
    try:
        rows = database.execute(
            "SELECT result FROM desktop_requests WHERE job_key=? AND armed_at IS NULL AND result IS NOT NULL "
            "AND operation IN ('inspect','investigate','submit') ORDER BY rowid DESC LIMIT 20", (job_key,)).fetchall()
    except Exception:
        return None
    for (raw,) in rows:
        try:
            result = json.loads(raw)
        except (TypeError, ValueError):
            continue
        described = access_outcomes.description_of(result)
        if described:
            stop = result.get("blocked") if isinstance(result.get("blocked"), dict) else {}
            words = stop.get("next_action")
            return {"code": applications.stop_code(result), "wall": described,
                    "next_action": words[:500] if isinstance(words, str) else None}
    return None


def _engage(database, job, code, site, step, now, reason, trigger, origin=None):
    """Ask the coordinator instead of the card, when this recovery still may: returns on_wall's answer."""
    key = job["job_key"]
    epoch = access_step._epoch(database, key)
    start, items = lifecycle(database, key, site)
    if start is not None and start.get("epoch") == epoch:
        if any(event == ENDED_EVENT for _, event, _ in items) and not _released(items):
            return "WAIT", reason    # this recovery ended and nothing has changed since: the user's card
        if _retries(items) >= application_recovery.MAX_RECOVERY_ATTEMPTS:
            applications.event(database, key, ENDED_EVENT, {"site": site, "outcome": "ATTEMPTS_EXHAUSTED",
                                                            "limit": application_recovery.MAX_RECOVERY_ATTEMPTS}, now)
            return "WAIT", reason
    else:
        applications.event(database, key, STARTED_EVENT, {"site": site, "epoch": epoch, "trigger": trigger}, now)
        items = []
    applications.event(database, key, ASKED_EVENT, {
        "site": site, "epoch": epoch, "trigger": trigger, "attempt": _retries(items) + 1, "reason": reason,
        "wall_code": code, "origin": access_outcomes.page_of(origin), "step": _record(database, key, step),
        "session": _session(database, key)}, now)
    access_step._go_on(database, job, now, access_step.PLANNED_WORDS)
    return access_step.PLANNED, None


def step_failed(database, job, code, site, step, now, reason, origin=None):
    """`access_step.on_wall` hook: the step `step` (just read, DONE) ended without getting in, and the job
    would wait on the user for `reason`; `code` is the wall the request ended with. Returns on_wall's answer: (PLANNED, None) while the coordinator is
    to be asked, else ("WAIT", reason) unchanged. Only a sign-in step (never the site's profile step).
    `site`, `origin`: where the wall was met (on_wall's own, `access_outcomes.wall_site`)."""
    if step is None or step["kind"] == access_step.PROFILE or step["outcome"] in access_step.GOT_THROUGH:
        return "WAIT", reason
    return _engage(database, job, code, site, step, now, reason, STEP_FAILED, origin)


def wall_again(database, job, code, site, step, now, reason, origin=None):
    """`access_step.on_wall` hook: the job met its account wall on `site` again, its newest step there in
    this epoch is spent and nothing has changed since. When that step reported it got in (the
    contradiction), or the coordinator RELEASED the job in this recovery (Z2), the coordinator is asked;
    anything else is the card, unchanged."""
    if step is None or step["kind"] == access_step.PROFILE or step["state"] != access_step.DONE or step["lent"]:
        return "WAIT", reason
    if step["outcome"] in access_step.GOT_THROUGH:
        return _engage(database, job, code, site, step, now, reason, GOT_THROUGH_CONTRADICTED, origin)
    start, items = lifecycle(database, job["job_key"], site)
    if start is not None and start.get("epoch") == access_step._epoch(database, job["job_key"]) and _released(items):
        return _engage(database, job, code, site, step, now, reason, WALL_AFTER_RELEASE, origin)
    return "WAIT", reason


def pending(database, job_key):
    """The question the coordinator still owes this job: (STARTED detail, items, ASKED detail), else None."""
    asked = next(((row_id, value) for row_id, event, value in reversed(_events(database, job_key)) if event == ASKED_EVENT), None)
    if asked is None:
        return None
    start, items = lifecycle(database, job_key, asked[1].get("site"))
    if start is None or start.get("epoch") != access_step._epoch(database, job_key):
        return None
    if any(row_id > asked[0] and event in (DECIDED_EVENT, ENDED_EVENT) for row_id, event, _ in items):
        return None
    return start, items, asked[1]


def directions(step):
    """The coordinator's directions a step was planned with (`decide`), for its prompt; None for any other."""
    try:
        value = json.loads((step or {}).get("detail") or "null")
    except (TypeError, ValueError):
        return None
    found = value.get("recovery") if isinstance(value, dict) else None
    return found if isinstance(found, dict) else None


def _permitted(database, site):
    """What Sidedoor's own rules allow on the site now (for the coordinator to read; enforced elsewhere)."""
    import saved_sign_ins
    held = saved_sign_ins.has(site)
    return {"saved_sign_in": held, "pending_password": bool(saved_sign_ins.pending(site)),
            "may_create_account": bool(not held and not saved_sign_ins.pending(site) and access_step.sign_up_allowed(database, site)),
            "password_reset_permitted": bool(not held and access_step.own_account(database, site)),
            "single_sign_on": access_outcomes.single_sign_on()}


def _packet(database, job, start, items, asked):
    asks = [value for _, event, value in items if event == ASKED_EVENT]
    decisions = [value for _, event, value in items if event == DECIDED_EVENT]
    findings = []
    for value in asks:
        before = next((entry for entry in decisions if entry.get("attempt") == value.get("attempt", 0) - 1), None)
        if before and (before.get("decision") or {}).get("action") == "RETRY":
            findings.append({"attempt": before["attempt"], "step": value.get("step"), "trigger": value.get("trigger"),
                             "supported_alternative": {"method": before["decision"].get("method"),
                                                       "instructions": before["decision"].get("instructions")}})
    failures = [value for _, event, value in items if event == FAILED_EVENT]
    return {"recovery_kind": KIND, "job": dict(job), "read_only": False,
            "original_blocker": asks[0].get("wall_code") if asks else access_step.DEFAULT_WALL,
            "supported_methods": METHODS, "previous_findings": findings, "previous_decisions": decisions,
            "sign_in": {"site": asked.get("site"), "trigger": asked.get("trigger"), "attempt": asked.get("attempt"),
                        "max_attempts": application_recovery.MAX_RECOVERY_ATTEMPTS, "step": asked.get("step"),
                        "application_session": asked.get("session"), "earlier": asks[:-1],
                        "permitted": _permitted(database, asked.get("site")), "coordinator_failures": failures}}


def _card(database, job_key, start, asked, outcome, now, detail=None):
    """R2: the user's sign-in card, exactly as the step's outcome would have written it (its reason, its
    wall, WAIT_DAYS), with the application session's wall description. Never closes the job."""
    applications.event(database, job_key, ENDED_EVENT, dict(detail or {}, site=asked.get("site"), outcome=outcome), now)
    current = database.execute("SELECT * FROM application_jobs WHERE job_key=?", (job_key,)).fetchone()
    if not current:
        return
    # S1 a: the wait is kept under the site where the wall was met (the step's own site) and its page there.
    written = access_outcomes.record(database, dict(current), asked.get("wall_code") or access_step.DEFAULT_WALL, now,
                                     reason=asked.get("reason") or "SIGN_IN",
                                     wall=(asked.get("site"), asked.get("origin")) if asked.get("site") else None)
    wait = access_outcomes.open_wait(database, job_key) if written else None
    wall = (asked.get("session") or {}).get("wall")
    if wait is not None and wall and not wait["description"]:
        database.execute(f"UPDATE {access_outcomes.TABLE} SET description=? WHERE id=?",
                         (json.dumps(wall, sort_keys=True), wait["id"]))


def _counted(items):
    return [value for _, event, value in items if event == FAILED_EVENT and value.get("kind") == application_recovery.UNREADABLE]


def _valid(decision, findings):
    if (not isinstance(decision, dict) or decision.get("action") not in {"RETRY", "ABANDON", "RELEASE"}
            or not isinstance(decision.get("reason"), str) or not decision["reason"].strip()
            or type(decision.get("progress")) is not bool):
        raise ValueError("ACCESS_RECOVERY_DECISION_INVALID")
    if decision["action"] != "RETRY" and (decision.get("method") or decision.get("instructions")):
        raise ValueError("ACCESS_RECOVERY_DECISION_CANNOT_DISPATCH")
    if decision["action"] == "RETRY" and (
            decision.get("method") not in METHODS or not isinstance(decision.get("instructions"), str)
            or not decision["instructions"].strip()
            or any(" ".join(decision["instructions"].split()) == " ".join(str(item["supported_alternative"]["instructions"]).split())
                   for item in findings)):
        raise ValueError("ACCESS_RECOVERY_SUPPORTED_ALTERNATIVE_REQUIRED")
    return decision


def decide(database, job, adapter, now):
    """Called by `applications.process` before the job's ordinary path: when the coordinator owes this job
    an answer, ask it and act on it. Returns True when the job's pass is spent here."""
    key = job["job_key"]
    owed = pending(database, key)
    if owed is None or applications.uncertain_submission(database, key):
        return False
    start, items, asked = owed
    site = asked.get("site")
    packet = _packet(database, job, start, items, asked)
    try:
        decision = _valid(adapter.recovery_decision(packet), packet["previous_findings"])
    except applications.AdapterPending as waiting:   # the provider's usage wait: application recovery's `wait`
        application_recovery.wait(database, job, waiting, start, now)
        return True
    except Exception as error:
        failure = application_recovery.exception_failure(error)
        with database:
            if failure["code"] == application_recovery.COORDINATOR_CAP_CODE:
                _card(database, key, start, asked, "COORDINATOR_CAP", now)
                return True
            # A failed call is never a decision (owner, 2026-11-13, G1 to G3): an unreachable AI waits,
            # uncounted, with growing gaps; an unusable answer is counted, up to the card.
            kind = application_recovery.failure_kind(error)
            applications.event(database, key, FAILED_EVENT, {
                "site": site, "attempt": asked.get("attempt"), "reason": failure["code"] or failure["exception_type"],
                "exception": failure, "kind": kind, "counts": kind == application_recovery.UNREADABLE,
                "artifacts": getattr(error, "artifacts", None)}, now)
            failures = _counted(lifecycle(database, key, site)[1])
            if kind == application_recovery.UNREADABLE and len(failures) >= application_recovery.UNREADABLE_LIMIT:
                _card(database, key, start, asked, "UNREADABLE_LIMIT", now, {"failures": len(failures)})
                return True
            gaps, count = ((application_recovery.UNREACHABLE_WAIT_MINUTES,
                            application_recovery.consecutive_unreachable(database, key, start["id"], (FAILED_EVENT, DECIDED_EVENT)))
                           if kind == application_recovery.UNREACHABLE
                           else (application_recovery.UNREADABLE_WAIT_MINUTES, len(failures)))
            minutes = gaps[max(min(count, len(gaps)), 1) - 1]
            access_step._go_on(database, job, now, access_step.PLANNED_WORDS,
                               (dt.datetime.fromisoformat(now) + dt.timedelta(minutes=minutes)).isoformat())
        return True
    with database:
        applications.event(database, key, DECIDED_EVENT, {"site": site, "attempt": asked.get("attempt"), "decision": decision}, now)
        if decision["action"] == "ABANDON":
            _card(database, key, start, asked, "ABANDONED", now)
        elif decision["action"] == "RELEASE":
            applications.event(database, key, ENDED_EVENT, {"site": site, "outcome": "RELEASED"}, now)
            access_step._go_on(database, job, now, access_step.PLANNED_WORDS)
        else:
            # Owner's pick H1 a: each directed try waits recovery's own growing gaps first
            # (application_recovery.UNREACHABLE_WAIT_MINUTES, by the directed tries already made in this
            # recovery), so a site error lasting minutes does not use the tries up back to back.
            gaps = application_recovery.UNREACHABLE_WAIT_MINUTES
            at = (dt.datetime.fromisoformat(now) + dt.timedelta(minutes=gaps[min(_retries(items), len(gaps) - 1)])).isoformat()
            # Q3: the directed step starts where the wall was met, as the first step did.
            step = access_step.plan(database, key, site, access_step.ACCESS, now, not_before=at, origin=asked.get("origin"))
            database.execute(f"UPDATE {access_step.TABLE} SET detail=? WHERE id=?", (json.dumps({"recovery": {
                "attempt": asked.get("attempt"), "instructions": decision["instructions"],
                "why": decision["reason"]}}), step))
            access_step._go_on(database, job, now, access_step.PLANNED_WORDS, at,
                               {"site": site, "kind": access_step.ACCESS, "after": "RECOVERY", "attempt": asked.get("attempt"),
                                "not_before": at})
    return True
