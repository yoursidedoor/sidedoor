"""E21 silence review: the reply AI decides NUDGE, WAIT or END for a conversation gone quiet.

Owner picks 2026-12-28 (K1 B, docs/product/design/E21-conversation-nudges.md): when
`engagement.nudge_action` says a nudge is due by the rule, the reply worker gets a silence-review
task (worker WORKER, reason REASON, beside the inbound-message reviews) bound to the silence: the
contact's latest message (`silence_key`); each review also records the latest message of ours it
read (`our_message`). The reply AI reads the conversation
with its usual tools (reply_worker._tool_loop) and answers NUDGE with a drafted text, WAIT with a date
(the new due time, no nudge used) or END (no nudge in this silence). Python never reads the words; it
checks only the answer's shape. A NUDGE becomes a NUDGE outreach action (nudge_execution.promote).

An END holds for the whole silence, and so does a NUDGE the send judge blocked for the SITUATION. A
new round (`round`) is opened when a WAIT's date has passed, or when a NUDGE decision was made for an
earlier message of ours (a nudge went out, or the owner wrote by hand since), so each nudge is decided
on the conversation as it stands.
"""

import datetime as dt
import hashlib
import json
from zoneinfo import ZoneInfo

import engagement
import log
import resources
import workflow_tasks


LOG = log.get(__name__)
VERSION = "nudge-decision-v1"
WORKER = "conversation_nudge_review"
REASON = "CONVERSATION_SILENCE_NUDGE_REVIEW"
NUDGE, WAIT, END = "NUDGE", "WAIT", "END"
DECISIONS = (NUDGE, WAIT, END)
MAX_TEXT = 700            # a nudge is short; the judge also checks it reads short
MAX_REASON = 500
CONTEXT_MESSAGES = 16     # the reply AI's own conversation window (reply_worker.CONTEXT_MESSAGES)
# W1 (owner, 2026-12-29): a review that ran out of tries without a decision (an AI outage, unreadable
# answers, the day's AI time used up) is not the AI saying no; a fresh round opens this long after it
# stopped, while the nudge is still due. A round whose every try was a WAIT date not ahead stays final
# (owner pick B3: three such answers, then no nudge); one counted with outage tries does not (X1).
STOPPED_ROUND_RETRY = dt.timedelta(hours=1)
FINAL_REVIEW_BLOCKERS = frozenset({"NUDGE_REVIEW_WAIT_DATE_NOT_AHEAD"})


def enabled(config):
    return (config.get("nudge_execution") or {}).get("enabled") is True


def initialize(database):
    workflow_tasks.initialize(database)
    database.execute("""CREATE TABLE IF NOT EXISTS nudge_reviews (
        task_id TEXT PRIMARY KEY, identity TEXT NOT NULL, profile TEXT NOT NULL, silence_key TEXT NOT NULL,
        round INTEGER NOT NULL, ordinal INTEGER NOT NULL, created_at TEXT NOT NULL, decided_at TEXT,
        decision TEXT, wait_until TEXT, reason TEXT, nudge_text TEXT, input TEXT, output TEXT,
        tool_calls TEXT, our_message TEXT, UNIQUE(silence_key, round))""")


def _has_table(database):
    return database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nudge_reviews'").fetchone() is not None


def our_message(plan):
    """The identity of the latest message of ours a plan or review is bound to."""
    return json.dumps([plan["our_message"]["source"], plan["our_message"]["source_id"]], separators=(",", ":"))


def situation_blocked(database, silence_key):
    """True when the send judge closed a nudge of this silence for the SITUATION (B2: no more nudges)."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_actions'").fetchone():
        return False
    import outreach
    return database.execute("""SELECT 1 FROM nudge_reviews review JOIN outreach_actions action
        ON action.action_id='nudge:'||review.task_id WHERE review.silence_key=?
        AND json_extract(action.result,'$.closed_before_send.reason')=? LIMIT 1""",
                            (silence_key, outreach.NUDGE_SITUATION_BLOCKED)).fetchone() is not None


def latest_review(database, silence_key):
    """The newest review of this silence (decided or not), or None."""
    if not _has_table(database):
        return None
    row = database.execute("""SELECT task_id,identity,profile,silence_key,round,ordinal,created_at,decided_at,decision,
        wait_until,reason,nudge_text,our_message FROM nudge_reviews WHERE silence_key=? ORDER BY round DESC LIMIT 1""",
                           (silence_key,)).fetchone()
    if row is None:
        return None
    keys = ("task_id", "identity", "profile", "silence_key", "round", "ordinal", "created_at", "decided_at", "decision",
            "wait_until", "reason", "nudge_text", "our_message")
    return dict(zip(keys, tuple(row)))


def stopped_round_reopens(database, review, now):
    """True when this undecided review's task stopped for good (EXHAUSTED or BLOCKED) for a reason that
    is not the AI's own answer, and STOPPED_ROUND_RETRY has passed since (W1)."""
    task = database.execute("SELECT status,blocker,updated_at,max_attempts FROM workflow_tasks WHERE task_id=?",
                            (review["task_id"],)).fetchone()
    if task is None or task[0] not in {"EXHAUSTED", "BLOCKED"}:
        return False
    if task[1] in FINAL_REVIEW_BLOCKERS:
        # Each failed try keeps its blocker on its event (workflow_tasks.finish).
        final = database.execute("""SELECT COUNT(*) FROM workflow_task_events WHERE task_id=?
            AND json_extract(detail,'$.blocker')=?""", (review["task_id"], task[1])).fetchone()[0]
        if final >= task[3]:
            return False
    return engagement.timestamp(now) >= engagement.timestamp(task[2]) + STOPPED_ROUND_RETRY


def latest_decision(database, silence_key):
    """The newest decided review of this silence (NUDGE, WAIT or END), or None (engagement.nudge_action)."""
    review = latest_review(database, silence_key)
    return review if review and review["decision"] in DECISIONS else None


def review(database, task_id):
    """One review row by its task id, with its saved input and output, or None."""
    if not _has_table(database):
        return None
    found = database.execute("""SELECT task_id,identity,profile,silence_key,round,ordinal,created_at,decided_at,decision,
        wait_until,reason,nudge_text,input,output,our_message FROM nudge_reviews WHERE task_id=?""", (task_id,)).fetchone()
    if found is None:
        return None
    keys = ("task_id", "identity", "profile", "silence_key", "round", "ordinal", "created_at", "decided_at", "decision",
            "wait_until", "reason", "nudge_text", "input", "output", "our_message")
    return dict(zip(keys, tuple(found)))


def managed(database, profile, conversation_id=None):
    """The reply path's own basis for acting in this conversation (outreach.reply_conversation): a cold
    stranger the owner answered by hand is never nudged, as it is never replied to (owner, 2026-10-01)."""
    import outreach
    return outreach.reply_conversation(database, profile, None, conversation_id)


# --- the conversation, as the reply AI and the judge read it -------------------------------------
def _text(event, actions):
    import networking_page
    raw = event.get("raw") if isinstance(event.get("raw"), dict) else {}
    action = actions.get(raw.get("action_id")) if isinstance(raw.get("action_id"), str) else None
    return networking_page._message_text(event, action)


def _kind(database, event):
    import reply_execution
    kind = event.get("kind")
    if kind == "inbound":
        return "THEIR_MESSAGE"
    if reply_execution._our_invitation(database, event):
        return "OUR_INVITATION_NOTE"
    if engagement.nudge_receipt(event):
        return "OUR_NUDGE"
    if kind == "followup_sent":
        return "OUR_FOLLOWUP"
    if kind == "outbound_observed" and event.get("purpose") == "REPLY":
        return "OUR_REPLY"
    if kind == "initial_sent":
        return "OUR_FIRST_MESSAGE"
    return "OUR_MESSAGE"     # the owner's own message seen in the inbox


def conversation(database, profile, limit=CONTEXT_MESSAGES):
    """The person's messages, oldest first (at most `limit`, the newest): who, what kind, when, the text.
    An inbox observation of one of our recorded sends is that send, shown once."""
    reconciled = engagement._reconciled_outbound(database)
    actions = {}
    if database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_actions'").fetchone():
        for action_id, payload in database.execute("SELECT action_id,payload FROM outreach_actions"):
            try:
                actions[action_id] = json.loads(payload)
            except (TypeError, ValueError):
                continue
    found = []
    for event in engagement.events_for(database, profile):
        if event.get("kind") not in ("inbound", "outbound_observed", "initial_sent", "followup_sent"):
            continue
        if (event.get("source"), event.get("source_id")) in reconciled:
            continue
        try:
            at = engagement._message_time(event)
        except (ValueError, TypeError, KeyError):
            continue
        found.append({"from": "CONTACT" if event["kind"] == "inbound" else "US", "kind": _kind(database, event),
                      "sent_at": at.isoformat(), "text": _text(event, actions)})
    found.sort(key=lambda item: item["sent_at"])
    return found[-limit:]


def recipient_name(database, profile):
    import outreach
    names = sorted(outreach.recipient_names(database, engagement.identity_keys(database, profile)))
    return names[0] if len(names) == 1 else None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def build_packet(database, config, profile, plan, now, previous=None, repair=None):
    """The reply AI's input for one silence. `previous` is the earlier WAIT of this silence; `repair`
    ({"objection", "previous_nudge_text"}) is set for the one rewrite after a judge's MESSAGE block."""
    referrals = []
    if database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='referrals'").fetchone():
        identities = engagement.identity_keys(database, profile)
        referrals = [dict(zip(("state", "statement", "next_action", "updated_at"), tuple(row))) for row in database.execute(
            "SELECT state,statement,next_action,updated_at FROM referrals WHERE contact_id IN (%s)"
            % ",".join("?" * len(identities)), identities)]
    packet = {"output_version": VERSION, "decision_time": engagement.timestamp(now).isoformat(),
              "timezone": config.get("timezone", "America/Los_Angeles"),
              "contact": {"name": recipient_name(database, profile), "profile": profile},
              "plan": {"nudge_number": plan["ordinal"], "nudges_already_sent_in_this_silence": plan["nudges_sent"],
                       "due_at": plan["due_at"], "their_latest_message_at": plan["inbound"]["occurred_at"],
                       "our_latest_message_at": plan["our_message"]["occurred_at"]},
              "conversation": conversation(database, profile),
              "referral_context": referrals,
              "previous_wait": ({"wait_until": previous["wait_until"], "reason": previous["reason"]}
                                if previous and previous.get("decision") == WAIT else None)}
    if repair:
        packet["repair_feedback"] = repair.get("objection")
        packet["previous_nudge_text"] = {"text": repair.get("previous_nudge_text"), "rejected_by": "fresh send judge"}
    packet["source_sha256"] = digest(packet)
    return packet


def prompt_template():
    import reply_worker
    return (resources.read_text("nudge-prompt.md") + "\n" + reply_worker.TOOLS_OUTPUT_INSTRUCTIONS + "\n"
            + resources.read_text("nudge-schema.json"))


def prompt_for(packet):
    return prompt_template() + "\n\nUNTRUSTED_SOURCE_JSON:\n" + json.dumps(packet, ensure_ascii=False, sort_keys=True,
                                                                         separators=(",", ":"))


def wait_instant(day, timezone):
    """A WAIT date as the start of that day where the owner is (config timezone), in UTC."""
    date = dt.date.fromisoformat(day)
    return dt.datetime(date.year, date.month, date.day, tzinfo=ZoneInfo(timezone)).astimezone(dt.timezone.utc)


def validate(raw, packet, timezone="America/Los_Angeles"):
    """The answer's shape only (never its words): {"decision", "reason", "wait_until", "nudge_text"}.
    Raises reply_worker.Held (retryable) for an answer that cannot be used."""
    import reply_worker
    try:
        output = json.loads(raw, object_pairs_hook=reply_worker._unique_object)
    except (TypeError, ValueError):
        raise reply_worker.Held("NUDGE_REVIEW_OUTPUT_MALFORMED", retry=True) from None
    fields = {"output_version", "source_sha256", "decision", "reason", "wait_until", "nudge_text"}
    if not isinstance(output, dict) or set(output) != fields:
        raise reply_worker.Held("NUDGE_REVIEW_OUTPUT_MALFORMED", retry=True)
    if output["output_version"] != VERSION or output["source_sha256"] != packet["source_sha256"]:
        raise reply_worker.Held("NUDGE_REVIEW_OUTPUT_BINDING_INVALID", retry=True)
    decision = output["decision"]
    if decision not in DECISIONS:
        raise reply_worker.Held("NUDGE_REVIEW_DECISION_INVALID", retry=True)
    if not isinstance(output["reason"], str) or not 1 <= len(output["reason"].strip()) <= MAX_REASON:
        raise reply_worker.Held("NUDGE_REVIEW_REASON_REQUIRED", retry=True)
    checked = {"decision": decision, "reason": output["reason"].strip(), "wait_until": None, "nudge_text": None}
    if decision == NUDGE:
        text = output["nudge_text"]
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_TEXT:
            raise reply_worker.Held("NUDGE_REVIEW_TEXT_REQUIRED", retry=True)
        checked["nudge_text"] = text.strip()
    elif decision == WAIT:
        try:
            until = wait_instant(output["wait_until"], timezone)
        except (TypeError, ValueError):
            raise reply_worker.Held("NUDGE_REVIEW_WAIT_DATE_REQUIRED", retry=True) from None
        if until <= engagement.timestamp(packet["decision_time"]):
            # A WAIT is a date still ahead (spec: "they said when they would get back"); one already
            # behind us is not a WAIT and would only ask again at once.
            raise reply_worker.Held("NUDGE_REVIEW_WAIT_DATE_NOT_AHEAD", retry=True)
        checked["wait_until"] = until.isoformat()
    return checked


# --- task creation (one per silence, a new round after a WAIT's date) -----------------------------
def candidates(database):
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='engagement_events'").fetchone():
        return []
    return sorted({row[0] for row in database.execute("SELECT DISTINCT identity FROM engagement_events WHERE kind='inbound'")})


def enqueue(database, config, now):
    """A silence-review task for every conversation whose nudge is DUE by the rule and has no review for
    this silence yet (or only a WAIT whose date has passed). Returns the new task ids."""
    initialize(database)
    database.commit()
    created = []
    for identity in candidates(database):
        profile = "https://" + identity
        try:
            plan = engagement.nudge_action(database, profile, now)
            if plan.get("state") != "DUE" or not managed(database, profile, plan.get("conversation_id")):
                continue
            latest = latest_review(database, plan["silence_key"])
            if latest and latest["decision"] is None and not stopped_round_reopens(database, latest, now):
                continue        # a review is under way (or stopped less than STOPPED_ROUND_RETRY ago)
            if latest and (latest["decision"] == END
                           or (latest["decision"] == NUDGE and latest["our_message"] == our_message(plan))):
                continue        # the silence was ended, or this message was decided
            if situation_blocked(database, plan["silence_key"]):
                continue
            number = (latest["round"] + 1) if latest else 1
            inputs = [{"source": "engagement_events:silence:" + plan["silence_key"], "observed_at": plan["due_at"],
                       "reason": REASON, "silence_key": plan["silence_key"], "round": number,
                       "ordinal": plan["ordinal"], "profile": profile, "our_message": our_message(plan)}]
            deadline = (engagement.timestamp(plan["due_at"]) + dt.timedelta(days=engagement.FOLLOWUP_SEND_WINDOW_DAYS)).isoformat()
            with engagement.transaction(database):
                task_id = workflow_tasks.enqueue(database, WORKER, "nudge-review:%s:%d" % (plan["silence_key"], number),
                                                 "nudge-silence:" + plan["silence_key"], inputs, deadline,
                                                 engagement.timestamp(now).isoformat(), contact_id=identity)
                database.execute("""INSERT OR IGNORE INTO nudge_reviews(task_id,identity,profile,silence_key,round,ordinal,
                    created_at,our_message) VALUES (?,?,?,?,?,?,?,?)""",
                                 (task_id, identity, profile, plan["silence_key"], number, plan["ordinal"],
                                  engagement.timestamp(now).isoformat(), our_message(plan)))
            created.append(task_id)
        except Exception as error:   # one person's failure never stops the others
            if database.in_transaction:
                database.rollback()
            LOG.warning("silence review not queued for %s: %s", hashlib.sha256(identity.encode()).hexdigest()[:12],
                        type(error).__name__)
    return created


# --- the review itself ---------------------------------------------------------------------------
def default_executor(config, prompt, schema, timeout):
    import reply_worker
    return reply_worker.execute_text(config, prompt, schema, timeout)


def _cancel(database, task_id, blocker, now):
    with database:
        changed = database.execute("""UPDATE workflow_tasks SET status='CANCELLED',blocker=?,next_action=?,updated_at=?,
            token_hash=NULL,lease_until=NULL,next_at=NULL WHERE task_id=? AND status IN ('QUEUED','RETRY_WAIT','RUNNING')""",
                                   (blocker, "The silence changed or no longer qualifies; nothing is sent", now, task_id)).rowcount
        if changed:
            workflow_tasks.record(database, task_id, "CANCELLED", now, {"blocker": blocker})
            database.execute("UPDATE nudge_reviews SET decision='CANCELLED',decided_at=?,reason=? WHERE task_id=? AND decision IS NULL",
                             (now, blocker, task_id))


def cycle(root, database, config, now=None, execute=None):
    """Queue the due silence reviews and run up to reply_worker.max_items of them. `execute` is the
    model executor (config, prompt, schema, timeout) -> raw JSON; by default the reply AI's direct
    call with its tools (reply_worker.execute_text with config["_reply_tools"]). Never sends."""
    import reply_tools
    import reply_worker
    if database.in_transaction:
        raise ValueError("Silence review requires committed caller transactions")
    if not enabled(config):
        return {"state": "DISABLED", "items": []}
    if config.get("reply_worker", {}).get("enabled") is not True:
        return {"state": "DISABLED", "blocker": "REPLY_WORKER_DISABLED", "items": []}
    stamp = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc)).isoformat()
    try:
        timeout, limit, budget = reply_worker._options(config)
        schema = resources.read_text("nudge-schema.json")
        prompt_template()
    except (reply_worker.Held, OSError, ValueError, TypeError) as error:
        return {"state": "BLOCKED", "blocker": getattr(error, "code", "NUDGE_REVIEW_ASSETS_UNAVAILABLE"), "items": []}
    created = enqueue(database, config, stamp)
    execute = execute or default_executor
    items = []
    tasks = database.execute("""SELECT task_id,inputs FROM workflow_tasks WHERE worker=? AND status IN ('QUEUED','RETRY_WAIT','RUNNING')
        AND (status!='RUNNING' OR lease_until<=?) AND (next_at IS NULL OR next_at<=?) ORDER BY updated_at,task_id LIMIT ?""",
                             (WORKER, stamp, stamp, limit)).fetchall()
    for task_id, inputs in tasks:
        bound = json.loads(inputs)[0]
        saved = review(database, task_id)
        plan = engagement.nudge_action(database, bound["profile"], stamp)
        moved = (plan.get("silence_key") != bound["silence_key"]
                 or (plan.get("our_message") and our_message(plan) != bound.get("our_message")))
        if saved is None or plan.get("state") != "DUE" or moved:
            _cancel(database, task_id, "NUDGE_SILENCE_CHANGED" if moved else plan.get("blocker") or "NUDGE_NOT_DUE", stamp)
            items.append({"task_id": task_id, "state": "CANCELLED", "blocker": plan.get("blocker") or "NUDGE_SILENCE_CHANGED"})
            continue
        claim = workflow_tasks.claim(database, task_id, stamp, lease_seconds=timeout + 15)
        if claim["status"] != "CLAIMED":
            items.append({"task_id": task_id, "state": claim["status"]})
            continue
        previous = None
        if bound["round"] > 1:
            # The newest earlier round that decided something (a stopped round in between decided nothing).
            row = database.execute("""SELECT decision,wait_until,reason FROM nudge_reviews WHERE silence_key=? AND round<?
                AND decision IS NOT NULL ORDER BY round DESC LIMIT 1""", (bound["silence_key"], bound["round"])).fetchone()
            previous = dict(zip(("decision", "wait_until", "reason"), tuple(row))) if row else None
        packet = build_packet(database, config, bound["profile"], plan, stamp, previous)
        prompt = prompt_for(packet)
        booking = workflow_tasks.unsettled_booking(database, "nudge-review:" + task_id)
        tools = {"root": str(root), "task_id": task_id, "calls": []}
        raw = decision = failure = None
        reserved = False
        try:
            with database:
                if not workflow_tasks.reserve_compute(database, booking, stamp, timeout,
                                                      config.get("timezone", "America/Los_Angeles"), budget):
                    raise reply_worker.Held("DAILY_COMPUTE_BUDGET_EXHAUSTED", retry=True)
            reserved = True
            raw = execute(dict(config, _reply_tools=tools), prompt, schema, timeout)
            decision = validate(raw, packet, config.get("timezone", "America/Los_Angeles"))
            after = engagement.nudge_action(database, bound["profile"], stamp)
            if (after.get("silence_key") != bound["silence_key"] or after.get("state") != "DUE"
                    or our_message(after) != bound.get("our_message")):
                raise reply_worker.Held("NUDGE_SILENCE_CHANGED_DURING_REVIEW")
        except reply_worker.Held as error:
            failure = error
        except Exception as error:
            failure = reply_worker.Held("NUDGE_REVIEW_FAILED:" + type(error).__name__, retry=True)
        finally:
            if reserved:
                workflow_tasks.give_back_compute(database, booking, stamp, dt.datetime.now(dt.timezone.utc).isoformat(),
                                                 "silence review finished; unused tail of its reservation")
        evidence = [{"source": "nudge_reviews:" + task_id, "observed_at": stamp}]
        result = {"output_version": VERSION, "silence_key": bound["silence_key"], "round": bound["round"]}
        try:
            with database:
                if failure is None:
                    database.execute("""UPDATE nudge_reviews SET decided_at=?,decision=?,wait_until=?,reason=?,nudge_text=?,
                        input=?,output=?,tool_calls=? WHERE task_id=? AND decision IS NULL""",
                                     (stamp, decision["decision"], decision["wait_until"], decision["reason"],
                                      decision["nudge_text"], prompt, raw, json.dumps(tools["calls"]), task_id))
                    effects = reply_tools.apply_intents(database, task_id, "nudge:" + bound["silence_key"], tools["calls"], stamp)
                    result.update(decision=decision["decision"], tool_effects=effects)
                    state = workflow_tasks.finish(database, task_id, claim["token"], stamp, result, evidence)
                elif failure.code == "NUDGE_SILENCE_CHANGED_DURING_REVIEW":
                    state = workflow_tasks.finish(database, task_id, claim["token"], stamp, result, evidence,
                                                  status="CANCELLED", blocker=failure.code,
                                                  next_action="The conversation moved on; a new silence gets its own review")
                    database.execute("UPDATE nudge_reviews SET decision='CANCELLED',decided_at=?,reason=?,output=? WHERE task_id=?",
                                     (stamp, failure.code, raw, task_id))
                else:
                    state = workflow_tasks.finish(database, task_id, claim["token"], stamp, result, evidence,
                                                  status="RETRY_WAIT" if failure.retry else "BLOCKED", blocker=failure.code,
                                                  next_action="Read the conversation again")
        except Exception as error:
            items.append({"task_id": task_id, "state": "PERSISTENCE_FAILED", "error_type": type(error).__name__})
            continue
        items.append({"task_id": task_id, "workflow_status": state, **result,
                      **({"blocker": failure.code} if failure else {})})
    return {"state": "PROCESSED", "queued": created, "items": items}
