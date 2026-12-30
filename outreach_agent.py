"""AI-owned outreach inspection and reconciliation over authenticated observations."""

import resources
import datetime as dt
import hashlib
import json
from pathlib import Path
import sqlite3

import application_gate
import approvals
import engagement
import linkedin_port
import model_calls
import outreach
import outreach_history
import outreach_provider
import outreach_promotion
import provider_limits
import reply_worker
import research_workflow as research
import sequence
import workflow_tasks
from orchestrator import profile_key
import text_model
import paths


VERSION = "outreach-decision-v1"


class SharedBudgetExhausted(TimeoutError):
    code = "OUTREACH_AI_SHARED_BUDGET_EXHAUSTED"

    def __init__(self, config, now):
        super().__init__(self.code)
        self.reset_at = workflow_tasks.next_day_start(now, config.get("timezone", "America/Los_Angeles"),
                                                      workflow_tasks.day_start_hour(config)).astimezone(dt.timezone.utc)


# E17 (owner, 2026-11-12): "One rewrite, then send regardless ... Type fit alone can never hold or fail a
# message", tried on the side: "the rewrite is written and judged WITHOUT being saved. It replaces the
# original only if it passes. Otherwise it is thrown away and the original goes out untouched."
TYPE_FIT_ATTEMPT = "TYPE_FIT_ATTEMPT"   # the audit row written before the one attempt a message ever gets
TYPE_FIT_AUDIT = "type-fit:"            # audit id prefix of a side judgment's records


def type_fit_attempted(database, key):
    return database.execute("SELECT 1 FROM outreach_agent_audit WHERE action_id=? AND kind=?",
                            (key, TYPE_FIT_ATTEMPT)).fetchone() is not None


def type_fit_feedback(note, **previous):
    """The judge's advisory note in the writers' repair hand-back shape (_judge_text_rejection)."""
    return [dict({"rejection_reason": note, "required_correction": None, "agent_decision": "READY"}, **previous)]


def _task_summary(database, task_id):
    task = database.execute("SELECT * FROM workflow_tasks WHERE task_id=?", (task_id,)).fetchone()
    result = json.loads(task["result"]) if task["result"] else {}
    outcome = result.get("outcome")
    if outcome not in {"SUPPRESSED", "CAPABILITY_GATED"}:
        outcome = "READY" if task["status"] == "COMPLETE" and not task["blocker"] else "HELD"
    return {"state": task["status"], "task_id": task_id,
            "outcome": outcome,
            **{field: task[field] for field in ("blocker", "next_action", "next_at", "attempts", "max_attempts", "deadline")}}


def _defer_capacity(database, task_id, now, error):
    task = database.execute("SELECT * FROM workflow_tasks WHERE task_id=?", (task_id,)).fetchone()
    if task["status"] not in {"QUEUED", "RETRY_WAIT", "EXHAUSTED"}:
        return
    state = "RETRY_WAIT"
    next_at = error.reset_at.isoformat()
    next_action = "Retry authenticated history inspection after shared capacity resets at " + next_at + "; do not send"
    if task["status"] == "EXHAUSTED" or task["attempts"] >= task["max_attempts"]:
        state, next_at = "EXHAUSTED", None
        next_action = "Inspection attempt limit exhausted; review retained failures before any new investigation; do not send"
    values = (state, error.code, next_action, next_at)
    if values == tuple(task[field] for field in ("status", "blocker", "next_action", "next_at")):
        return
    changed = database.execute("""UPDATE workflow_tasks SET status=?,blocker=?,next_action=?,next_at=?,updated_at=?
        WHERE task_id=? AND status=? AND attempts=? AND updated_at=? AND token_hash IS NULL""",
        (*values, now.isoformat(), task_id, task["status"], task["attempts"], task["updated_at"]))
    if changed.rowcount:
        workflow_tasks.record(database, task_id, "CAPACITY_DEFERRED", now.isoformat(),
            {"blocker": error.code, "reset_at": error.reset_at.isoformat(), "state": state,
             "next_at": next_at, "next_action": next_action, "attempts": task["attempts"], "deadline": task["deadline"]})


# Prompt-size bound (owner, 2026-09-23: "that 100kb seems too small and unreasonable").
# Grounded in the 52 packets this system has actually built: 6 of them (11.5%) exceeded the old
# hardcoded 100,000 bytes, and INVALID_PROOF is terminal, so roughly one inspection in nine was
# killed outright rather than retried. After removing the duplicated read log the worst real
# packet is 207,284 bytes (~51k tokens), so 400,000 leaves ~1.9x headroom over anything observed
# while still catching a genuine runaway - a raw DOM dump would be megabytes, not kilobytes.
# Configurable so it never has to be edited in code again.
def prompt_limit(config):
    limit = (config.get("outreach_agent") or {}).get("max_prompt_bytes", 400000)
    return limit if type(limit) is int and 1000 <= limit <= 4000000 else 400000


def _defer_known_capacity(database, task_id, config, now, collector_seconds=0):
    timeout = config.get("outreach_agent", {}).get("timeout_seconds", 60)
    cap = config.get("daily_compute_seconds", 10800)
    if type(timeout) is not int or not 1 <= timeout <= 600 or not timeout <= cap <= 21000:
        raise ValueError("OUTREACH_AGENT_INPUT_OR_TIME_BOUND")
    if type(collector_seconds) is not int or not 0 <= collector_seconds <= 240:
        raise ValueError("HISTORY_COLLECTOR_COMPUTE_BOUND_INVALID")
    day = workflow_tasks.budget_day(now, config.get("timezone", "America/Los_Angeles"))
    database.execute("BEGIN IMMEDIATE")
    with database:
        task = database.execute("SELECT status FROM workflow_tasks WHERE task_id=?", (task_id,)).fetchone()
        reserved = workflow_tasks.compute_used(database, day)
        if task["status"] in {"QUEUED", "RETRY_WAIT"} and reserved + timeout + collector_seconds > cap:
            _defer_capacity(database, task_id, now, SharedBudgetExhausted(config, now))
            return True
    return False


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def initialize(database):
    database.execute("""CREATE TABLE IF NOT EXISTS outreach_agent_audit (
        id TEXT PRIMARY KEY, action_id TEXT NOT NULL, phase TEXT NOT NULL,
        kind TEXT NOT NULL, observed_at TEXT NOT NULL, record TEXT NOT NULL)""")
    initialize_reuse(database)
    # E6.T4: the Approvals page reads one action's DECISION rows (the judge's verdict on a card).
    database.execute("CREATE INDEX IF NOT EXISTS outreach_agent_audit_action ON outreach_agent_audit(action_id, kind)")
    for operation in ("UPDATE", "DELETE"):
        database.execute(f"CREATE TRIGGER IF NOT EXISTS outreach_agent_no_{operation.lower()} BEFORE {operation} ON outreach_agent_audit BEGIN SELECT RAISE(ABORT,'Immutable outreach agent evidence'); END")


def audit(database, action_id, phase, kind, observed_at, record):
    identifier = digest([action_id, phase, kind, record])
    with database:
        database.execute("INSERT OR IGNORE INTO outreach_agent_audit VALUES (?,?,?,?,?,?)",
                         (identifier, action_id, phase, kind, observed_at, encoded(record)))
    return identifier


def _give_back(database, booking, started, repairs, outcome):
    """Settle a judgment's or composition's main booking and its repair turns, however it ended.

    Owner T2, 2026-11-19: completed, failed or interrupted, each booking's measured unused tail
    goes back at once; a call that hit its timeout credits ~0. Repair turns of a completed call
    were settled since 2026-10-02 (booked at the full timeout, 6 x 600 s on 09-29..10-02). Never
    raises and never changes the outcome.
    """
    if booking:
        workflow_tasks.give_back_compute(database, booking, started, outreach_provider._now(),
                                         outcome + "; unused tail of its reservation")
    for repair, repair_started in repairs:
        workflow_tasks.give_back_compute(database, repair, repair_started, outreach_provider._now(),
                                         outcome + " (repair turn); unused tail of its reservation")


def _direct_proof(action, config, now):
    contexts = config.get("outreach_promotion_contexts", {})
    if not isinstance(contexts, dict):
        return {}
    context = {}
    identity = profile_key(action["profile"])
    for key, value in contexts.items():
        try:
            if key == identity or profile_key(key) == identity:
                context = value
                break
        except (ValueError, TypeError):
            continue
    proof = context.get("proof", {}) if isinstance(context, dict) else {}
    if not isinstance(proof, dict):
        return {}
    if (proof.get("identity") != profile_key(action["profile"])
            or proof.get("sender_id") != config.get("sender_id") or not proof.get("evidence")
            or not outreach._fresh(proof.get("checked_at"), now, config.get("outreach_history_max_age_seconds", 3600))):
        return {}
    return proof


def _validate(raw, packet):
    output = json.loads(raw, object_pairs_hook=reply_worker._unique_object)
    fields = {"output_version", "source_sha256", "decision", "reason", "next_action", "findings",
              "conversation_id", "receipt_observation", "receipt_message"}
    if not isinstance(output, dict) or set(output) != fields | {"route"} or output["output_version"] != VERSION or output["source_sha256"] != digest(packet):
        raise ValueError("OUTREACH_DECISION_BINDING_INVALID")
    # Owner, 2026-10-23: "a judge must give an answer. leaving things blank introduces ambiguity."
    # The route and every finding are answered; a blank goes back to the judge as a repair turn.
    if output["route"] not in {"EXISTING_THREAD", "INVITATION"}:
        raise ValueError("OUTREACH_ROUTE_MUST_BE_ANSWERED: route is INVITATION or EXISTING_THREAD")
    if output["decision"] not in {"READY", "BLOCKED", "UNKNOWN", "SENT", "NOT_SENT"}:
        raise ValueError("OUTREACH_DECISION_INVALID")
    for field in ("reason", "next_action"):
        if not isinstance(output[field], str) or not 1 <= len(output[field].strip()) <= 700:
            raise ValueError("OUTREACH_DECISION_EXPLANATION_REQUIRED")
    findings = output["findings"]
    if not isinstance(findings, dict) or set(findings) != {"prior_outreach", "has_reply", "negative_reply", "opt_out"}:
        raise ValueError("OUTREACH_FINDINGS_INVALID")
    if any(type(value) is not bool for value in findings.values()):
        raise ValueError("OUTREACH_FINDINGS_MUST_BE_ANSWERED: each finding is true or false, never null")
    if output["conversation_id"] is not None and (not isinstance(output["conversation_id"], str) or not output["conversation_id"]):
        raise ValueError("OUTREACH_THREAD_INVALID")
    for field in ("receipt_observation", "receipt_message"):
        if output[field] is not None and (type(output[field]) is not int or output[field] < 0):
            raise ValueError("OUTREACH_RECEIPT_REFERENCE_INVALID")
    return output


# Pre-send judge of a first note (INITIAL, FIRST_MESSAGE, PREPARE_CAMPAIGN and, in this product, the
# Unipile INVITE at INSPECTION: every purpose `_judge` treats as `initial`), owner
# 2026-10-13 ("Yes" to low reasoning for the simple yes/no judges): with config["text_model"] set
# and no injected executor it is one OpenRouter chat-completions call (text_model.complete) with
# reasoning effort "low" and a bounded max_tokens, not `codex exec`, which did not pass the effort
# through. Same prompt, schema (in a system message and as the strict response format codex's
# --output-schema sent), validation, repair turns, compute booking and
# settlement, timeout and attempt counting; a failure is the same retryable Held the codex run
# raises, carrying the HTTP status (never the key) as its executor record.
DIRECT_ROUTE = "openrouter_chat_completions"
DIRECT_EFFORT = "low"
DIRECT_MAX_TOKENS = 4000
# Only providers that honour response_format (require_parameters), cheapest first.
DIRECT_PROVIDER = {"sort": "price", "require_parameters": True}


# Judgment reuse (C1, owner-approved cost cut, 2026-10-22). The pre-send judge of a first note ran
# about 5 times per invitation sent: the draft-inspection worker's result is good for an hour
# (outreach_history_max_age_seconds), so a draft waiting on pacing, a campaign hand-off or a hold
# was judged again every hour; a held outcome (RETRY_WAIT) was judged again on the next cycle; then
# the dispatcher's send-time inspection and the campaign hand-off judged it once more each. Every
# provider read still runs each time and every gate reads the proof built from that fresh read;
# only the model's verdict is reused, and only when its inputs are identical: the packet with its
# clock fields removed (the draft text, recipient and action, the provider observation, the local
# history proof) plus the prompt, schema and output version. A changed draft, a changed provider
# snapshot or a new prompt is a new key and a fresh judgment; a verdict older than
# JUDGMENT_REUSE_SECONDS (config outreach_agent.judgment_reuse_seconds) is judged again.
JUDGMENT_REUSE_SECONDS = 86400
# Clock fields of a read or proof: they change on every read without changing what it shows.
VOLATILE_KEYS = {"elapsed_seconds", "duration_seconds", "original_raw_sha256", "action_sha256"}


def _stable(value):
    if isinstance(value, dict):
        return {key: _stable(item) for key, item in value.items()
                if not (isinstance(key, str) and (key.endswith("_at") or key in VOLATILE_KEYS))}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def judgment_key(packet, template, schema):
    return digest({"version": VERSION, "prompt_sha256": reply_worker.sha(template),
                   "schema_sha256": reply_worker.sha(schema), "packet": _stable(packet)})


def initialize_reuse(database):
    database.execute("""CREATE TABLE IF NOT EXISTS outreach_judgment_reuse (
        reuse_key TEXT PRIMARY KEY, judged_at TEXT NOT NULL, decision_id TEXT NOT NULL,
        decision TEXT NOT NULL)""")


def reusable_judgment(database, key, now, config):
    """The saved verdict for exactly these inputs, while younger than the reuse bound, else None."""
    limit = config.get("outreach_agent", {}).get("judgment_reuse_seconds", JUDGMENT_REUSE_SECONDS)
    if type(limit) is not int or limit <= 0:
        return None
    row = database.execute("SELECT judged_at,decision_id,decision FROM outreach_judgment_reuse WHERE reuse_key=?",
                           (key,)).fetchone()
    if row is None:
        return None
    age = (now - engagement.timestamp(row[0])).total_seconds()
    if not 0 <= age <= limit:
        return None
    return {"judged_at": row[0], "decision_id": row[1], "decision": json.loads(row[2])}


def _direct_execute(config, prompt, schema, timeout, calls, *, name="outreach_decision", effort=DIRECT_EFFORT,
                    max_tokens=DIRECT_MAX_TOKENS, worker=None):
    """The text workers' contract (text of the model's JSON answer, or a Held) over text_model.complete.

    `name`, `effort` and `max_tokens` let note composition (C2, 2026-10-22) use the same call;
    since 2026-10-27 every text worker does (reply_worker.execute_text). `worker` names the
    model_calls row (default: this call's caller)."""
    system = "Return only one JSON object, with no other text, that matches this JSON Schema:\n" + schema
    # The strict schema codex sent with --output-schema: without it GLM's reason and
    # next_action run past their 700 characters (a third of the codex answers were cut at
    # exactly 700) and _validate refuses the answer.
    answer = _direct_call(config, calls, prompt=prompt, system=system, effort=effort, max_tokens=max_tokens,
                          timeout=timeout, response_format=strict_format(name, schema),
                          worker=worker or model_calls.caller())
    return json_text(answer["content"])


def strict_format(name, schema):
    return {"type": "json_schema", "json_schema": {"name": name, "strict": True, "schema": json.loads(schema)}}


def _direct_call(config, calls, *, prompt=None, timeout, **named):
    """One text_model.complete call (price routing among providers that honour every parameter); a
    failure is the retryable Held a codex run raised, carrying the HTTP status (never the key) as its
    executor record, chained to the error so a provider wait (402 out of credit, 429) stays a wait."""
    started = dt.datetime.now(dt.timezone.utc)

    def failed(code, error, retry=True):
        held = reply_worker.Held(code, retry=retry)
        held.executor = {"route": DIRECT_ROUTE, "http_status": getattr(error, "status", None),
                         "duration_seconds": round((dt.datetime.now(dt.timezone.utc) - started).total_seconds(), 1),
                         # A TextModelError's record is key-free; any other error is named only (its
                         # text may hold a path or URL).
                         "error": error.record() if isinstance(error, text_model.TextModelError)
                         else type(error).__name__}
        calls.append({"failure": held.executor})
        return held

    if text_model.settings(config) is None:   # no text model configured: nothing to call (no Codex fallback)
        raise failed("SUBSCRIPTION_EXECUTOR_UNAVAILABLE", ValueError("TEXT_MODEL_NOT_CONFIGURED"), retry=False)
    try:
        answer = text_model.complete(config, prompt, timeout=timeout, provider=DIRECT_PROVIDER, **named)
    except TimeoutError as error:
        raise failed("CLASSIFICATION_TIMEOUT", error) from error
    except text_model.TextModelError as error:
        raise failed("SUBSCRIPTION_EXECUTOR_FAILED", error) from error
    except OSError as error:  # the key file could not be read
        raise failed("SUBSCRIPTION_EXECUTOR_UNAVAILABLE", error, retry=False) from None
    calls.append({"usage": answer["usage"], "finish_reason": answer["finish_reason"], "model": answer["model"]})
    return answer


def json_text(content):
    """The model's JSON answer as text: as given when it parses, else the JSON object inside it, else
    the text itself (_validate refuses it and a repair turn shows the model its answer)."""
    try:
        json.loads(content)
        return content
    except ValueError:
        pass
    try:
        return json.dumps(text_model.json_object(content))
    except ValueError:
        return content


class Adapter(outreach.HeyReachActionAdapter):
    def __init__(self, root, database, config, client, execute=None, *, history_collector=None, port=None,
                 port_drafts=False):
        self.root = Path(root)
        self.database = database
        self.config = config
        self.provider = outreach_provider.Provider(database, config, client)
        # Every text call is a direct OpenRouter call (owner, 2026-10-27); `execute` is injected by tests
        # and manual tools only.
        self.execute = execute or reply_worker.text_executor("outreach_decision")
        self.injected_execute = execute is not None
        self.history_collector = history_collector
        self.active_action = None
        # E3.T3: `port_drafts` (prepare_drafts with config["linkedin_provider"] == "unipile") reads every
        # draft inspection through the port; otherwise only an INVITE or a Unipile INITIAL/FIRST_MESSAGE is.
        self.port_drafts = port_drafts
        initialize(database)
        database.commit()
        super().__init__(self._transport, self.inspect, self.reconcile, port=port)

    def text_execute(self, name, calls=None, **named):
        """The injected executor, else a direct OpenRouter call named `name` (owner, 2026-10-27)."""
        return self.execute if self.injected_execute else reply_worker.text_executor(name, calls, **named)

    # --- the Unipile path (E3.T3): the same judgment, proof and final checks over the LinkedInPort ---
    def _port_read(self, action):
        return self.port is not None and (action.get("purpose") == sequence.INVITE
                                          or action.get("provider") == sequence.SOURCE or self.port_drafts)

    def _port_message(self, action):
        return (self.port is not None and action.get("purpose") in {"INITIAL", "FIRST_MESSAGE"}
                and action.get("provider") == sequence.SOURCE)

    def _port_observation(self, action):
        """The pre-send read over the port, in place of Provider.collect: the profile (connection
        distance, pending or received invitation) and the account and the person's chats with their
        messages (followup_execution.port_observation). A read that cannot decide raises."""
        import followup_execution
        person = self.port.lookup(action["profile"])
        observation = followup_execution.port_observation(self.port, action["profile"])
        observation["person"] = {"provider_id": person.provider_id, "network_distance": person.network_distance,
                                 "pending_invitation": person.pending_invitation,
                                 "invitation_received": sequence.received_invitation(person),
                                 "raw": sequence._jsonable(person.raw)}
        observation["operation_capabilities"] = {
            "INVITATION": {"supported": True, "operations": ["send_invitation"]},
            # A message over the port: INITIAL into the person's existing chat (as HeyReach's existing-thread
            # route), FIRST_MESSAGE into the chat or by start_chat when there is none.
            "EXISTING_THREAD": {"supported": self._port_message(action), "operations": ["send_message", "start_chat"]},
            "permission": "EXISTING_ACCOUNT_PROVIDER_ENFORCED_AT_REQUEST", "remaining_quota": "UNKNOWN_PROVIDER_ENFORCED"}
        return observation

    def judgment_context(self, action, config, now):
        return {}

    def judge_assets(self, action):
        """(prompt, schema, validator) of the send judge for this action: the shared ones. A subclass may
        answer its own purpose's (nudge_execution.Adapter: the same prompt, the schema plus block_about)."""
        return resources.read_text("outreach-agent-prompt.md"), resources.read_text("outreach-agent-schema.json"), _validate

    def collect(self, action, phase, claim=None, **named):
        """The provider read the judge sees: the port read on the Unipile path (reply_execution reads a
        Unipile REPLY over the port itself), else Provider.collect."""
        if self._port_read(action):
            return self._port_observation(action)
        return self.provider.collect(action, phase, claim, **named)

    def judgment_observation(self, action, observation):
        """Bound model context for new-contact inspection; unrelated network entries are not evidence.

        get_my_network_for_sender returns up to 100 unrelated connections (~70 KB twice over as
        raw/result), which pushed the packet past the 100 KB prompt bound
        (OUTREACH_AGENT_INPUT_OR_TIME_BOUND) on every inspection. Entries that could be the
        recipient (identity key or alias, the verified lead's LinkedIn id, or the lead's exact name)
        are kept, so positive history still reaches the AI; the original count and hash are kept.
        """
        if action.get("purpose") not in {"INITIAL", "FIRST_MESSAGE", "PREPARE_CAMPAIGN", "INVITE"}:
            return observation
        trimmed = json.loads(json.dumps(observation))
        try:
            identities = engagement.identity_keys(self.database, action["profile"])
        except (ValueError, TypeError, KeyError):
            identities = set()
        lead_ids, names = set(), set()
        for read in trimmed.get("observations", []):
            raw = read.get("raw")
            if read.get("operation") == "get_lead" and read.get("identity_matches") is True and isinstance(raw, dict):
                if raw.get("linkedin_id"):
                    lead_ids.add(str(raw["linkedin_id"]))
                name = " ".join(str(raw.get(field) or "").strip().lower() for field in ("firstName", "lastName")).strip()
                if " " in name:
                    names.add(name)

        def related(item):
            if not isinstance(item, dict):
                return True
            try:
                if profile_key(item.get("profileUrl")) in identities:
                    return True
            except (ValueError, TypeError, AttributeError):
                pass
            name = " ".join(str(item.get(field) or "").strip().lower() for field in ("firstName", "lastName")).strip()
            return str(item.get("linkedin_id") or "") in lead_ids or name in names

        for read in trimmed.get("observations", []):
            raw = read.get("raw")
            if read.get("operation") == "get_my_network_for_sender" and isinstance(raw, dict) and isinstance(raw.get("items"), list):
                read["original_item_count"] = len(raw["items"])
                read["original_raw_sha256"] = digest(raw)
                raw["items"] = [item for item in raw["items"] if related(item)]
                read["judgment_window"] = "only entries matching the recipient identity, verified lead id or name; unrelated connections omitted"
            if "result" in read:
                read["result"] = raw
        # The model-facing packet carries the read log ONCE (owner, 2026-09-23). The provider
        # envelope exposes it as both `observations` and `reads`; re-applying that alias here
        # sent the whole log twice to the model. It was 145,644 bytes in the largest
        # inspection packets, 41%% of the payload, and it is what pushed Robin Vale (903
        # bytes over) and Sasha Lind past the prompt bound. No prompt, schema or consumer
        # refers to the packet's `reads`; every reader in these modules uses `observations`.
        trimmed.pop("reads", None)
        return trimmed

    def _type_fit_rewrite(self, action):
        """True when this action's text is the saved rewrite a type-fit note bought (E17): its research
        draft version says so. Anything unreadable is False, so the packet stays as it always was."""
        source = action.get("source") if isinstance(action.get("source"), dict) else {}
        if source.get("kind") != outreach_promotion.SOURCE_KIND:
            return False
        try:
            row = self.database.execute("SELECT payload FROM rw_drafts WHERE identity=? AND version=? AND content_hash=?",
                                        (source.get("identity"), source.get("version"), source.get("content_hash"))).fetchone()
            return bool(row) and json.loads(row[0])["composition"].get("type_fit_rewrite") is True
        except (sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            return False

    def type_fit_note(self, action):
        """The advisory note of the READY decision `inspect` last reached on exactly this action, else None."""
        judged = getattr(self, "_judged", None)
        return approvals.type_fit_note(judged[1]) if judged and judged[0] == digest(action) else None

    def _judge(self, action, phase, config, claim=None, request=None, *, type_fit_rewrite=False):
        """`type_fit_rewrite`: the text is a type-fit rewrite judged on the side, before it is saved
        (type_fit_turn). Its records go under their own audit id, so a rewrite that is thrown away never
        shows as the verdict on the message that goes out."""
        initial = action.get("purpose") in {"INITIAL", "FIRST_MESSAGE", "PREPARE_CAMPAIGN", "INVITE"}
        audit_id = (TYPE_FIT_AUDIT if type_fit_rewrite else "") + action["action_id"]
        observation = self.judgment_observation(action, self.collect(
            action, phase, claim, new_contact_history=initial and phase == "INSPECTION"))
        now = engagement.timestamp(observation["finished_at"])
        # History comes from our own records now (owner, 2026-09-29: the LinkedIn browser check is
        # removed); no browser read, no cache of one, no compute booked for it.
        history = (outreach_history.collect(self.database, config, action, now)
                   if initial and phase == "INSPECTION" else None)
        if history is not None:
            observation["history_collection"] = history
        packet = {"action": action, "action_sha256": digest(action), "phase": phase,
                  "claim": dict(claim) if claim is not None else None, "request": request, "observation": observation,
                  "direct_history": history["proof"] if history is not None else {} if initial else _direct_proof(action, config, now),
                  # Who this person is to the role (E17), named as the compose packet names it, for the
                  # judge's advisory type-fit note only. Never a gate: "UNKNOWN" when research recorded
                  # no label or it cannot be read. The note buys one rewrite on the side (type_fit_turn).
                  **({"recipient": {"contact_type": reply_worker.recipient_contact_type(
                      self.database, [action.get("profile")])}} if initial and phase == "INSPECTION" else {}),
                  # This text is the one rewrite a type-fit note bought: the judge raises type fit no more.
                  **({"type_fit_rewrite": True} if initial and phase == "INSPECTION"
                     and (type_fit_rewrite or self._type_fit_rewrite(action)) else {}),
                  **self.judgment_context(action, config, now)}
        template, schema, validate = self.judge_assets(action)
        source_hash = digest(packet)
        prompt = template + "\n\nUNTRUSTED_SOURCE_JSON:\n" + encoded({"source_sha256": source_hash, **packet})
        provenance = {"model": text_model.model(config), "executable": config["codex"], "auth": text_model.auth(config),
                      "prompt_sha256": reply_worker.sha(template), "schema_sha256": reply_worker.sha(schema)}
        # The pre-send judge of a first note is a direct low-reasoning call (owner, 2026-10-13), and so is
        # every other phase and repair turn (owner, 2026-10-27: no Codex for text work).
        direct = not self.injected_execute
        calls = []
        execute = reply_worker.text_executor("outreach_decision", calls) if direct else self.execute
        execute = model_calls.bound(execute, "outreach-send-judge" if initial and phase == "INSPECTION"
                                    else "outreach-judge", profile_key(action["profile"]))
        if direct:
            provenance = dict(provenance, executable=None, route=DIRECT_ROUTE, reasoning_effort=DIRECT_EFFORT,
                              max_tokens=DIRECT_MAX_TOKENS)
        # The approved route (owner, 2026-10-22: "the approval should be enough"): an owner approval of
        # this exact payload stands in for the send judge. The reads above ran as always; no compute is
        # booked and no model is called. Reconciliation judgments are unchanged.
        approved = approvals.approval_for(self.database, action) if phase == "INSPECTION" else None
        if approved is not None:
            provenance = {"route": "OWNER_APPROVAL", "decision_source": "OWNER_APPROVAL:" + approved["record_id"]}
        reference = audit(self.database, audit_id, phase, "OBSERVATION", now.isoformat(),
                          {"packet": packet, "source_sha256": source_hash, "provenance": provenance})
        if approved is not None:
            decision = approvals.decision(action, approved)
            audit(self.database, audit_id, phase, "DECISION", now.isoformat(),
                  {"observation_id": reference, "decision": decision, "decision_source": decision["decision_source"]})
            return observation, packet["direct_history"], decision, reference
        reuse_key = judgment_key(packet, template, schema) if initial and phase == "INSPECTION" else None
        cached = reusable_judgment(self.database, reuse_key, now, config) if reuse_key else None
        if cached is not None:
            # The same inputs were judged already: no compute booked, no model called (C1).
            audit(self.database, audit_id, phase, "DECISION", now.isoformat(),
                  {"observation_id": reference, "decision": cached["decision"], "route": "REUSED",
                   "reuse_key": reuse_key, "reused_from": cached["decision_id"], "judged_at": cached["judged_at"]})
            return observation, packet["direct_history"], cached["decision"], reference
        settings = config.get("outreach_agent", {})
        timeout = settings.get("timeout_seconds", 60)
        if type(timeout) is not int or not 1 <= timeout <= 600 or len(prompt.encode()) > prompt_limit(config):
            raise ValueError("OUTREACH_AGENT_INPUT_OR_TIME_BOUND")
        # A retry that would reuse an already refunded booking books a numbered successor (owner T2, 2026-11-19).
        booking, repairs, booked = workflow_tasks.unsettled_booking(self.database, "outreach-ai:" + reference), [], False
        try:
            with self.database:
                if not workflow_tasks.reserve_compute(self.database, booking, now.isoformat(), timeout,
                        config.get("timezone", "America/Los_Angeles"), config.get("daily_compute_seconds", 10800)):
                    raise SharedBudgetExhausted(config, now)
            booked = True
            raw = execute(config, prompt, schema, timeout)
            def _record(turn, reason):
                audit(self.database, audit_id, phase, "DECISION_REPAIR", now.isoformat(),
                      {"observation_id": reference, "turn": turn, "rejection_reason": reason})

            def _reserve(turn):
                repair = workflow_tasks.unsettled_booking(self.database, "outreach-ai-repair:" + reference + ":" + str(turn))
                repairs.append((repair, outreach_provider._now()))
                with self.database:
                    return bool(workflow_tasks.reserve_compute(
                        self.database, repair, now.isoformat(),
                        timeout, config.get("timezone", "America/Los_Angeles"),
                        config.get("daily_compute_seconds", 10800)))

            decision, packet = _output_with_repair_turns(
                execute, config, template, schema, timeout, packet, raw, validate,
                record=_record, reserve=_reserve)
            current = self.database.execute("SELECT payload FROM outreach_actions WHERE action_id=?", (action["action_id"],)).fetchone()
            if current and json.loads(current[0]) != action:
                raise ValueError("OUTREACH_ACTION_CHANGED_DURING_INVESTIGATION")
            decision_id = audit(self.database, audit_id, phase, "DECISION", now.isoformat(),
                  {"observation_id": reference, "output": raw, "output_sha256": reply_worker.sha(raw), "decision": decision,
                   **({"reuse_key": reuse_key} if reuse_key else {}),
                   **({"route": DIRECT_ROUTE, "reasoning_effort": DIRECT_EFFORT, "max_tokens": DIRECT_MAX_TOKENS,
                       "calls": calls} if direct else {})})
            if reuse_key:
                with self.database:
                    self.database.execute("INSERT OR REPLACE INTO outreach_judgment_reuse VALUES (?,?,?,?)",
                                          (reuse_key, now.isoformat(), decision_id, encoded(decision)))
            _give_back(self.database, booking if booked else None, now.isoformat(), repairs, "outreach judgment completed")
            return observation, packet["direct_history"], decision, reference
        except BaseException as error:
            # Failed or interrupted: the main booking and every repair turn give back their unused
            # tail too (owner T2, 2026-11-19; until then a failed call kept its whole booking).
            _give_back(self.database, booking if booked else None, now.isoformat(), repairs,
                       "outreach judgment ended " + type(error).__name__)
            if not isinstance(error, Exception):
                raise
            audit(self.database, audit_id, phase, "FAILURE", now.isoformat(),
                  {"observation_id": reference, "error_type": type(error).__name__,
                   "code": getattr(error, "code", None), "error": str(error)[:300],
                   **({"next_at": error.reset_at.isoformat()} if isinstance(error, SharedBudgetExhausted) else {}),
                   **({"executor": reply_worker.executor_detail(error)} if reply_worker.executor_detail(error) else {})})
            if isinstance(error, reply_worker.Held) and error.retry:
                # A provider wait (usage limit, OpenRouter out of credit) stays chained, so the
                # callers' provider_limits.wait_of sees a wait, not a failed try (2026-10-23).
                raise TimeoutError("OUTREACH_AI_TRANSIENT_FAILURE") from (
                    error if provider_limits.wait_of(error) else None)
            raise

    def inspect(self, action, config, *, type_fit_rewrite=False):
        # The ordinary call is exactly what it always was; only a side judgment passes the option.
        observation, direct, decision, reference = self._judge(
            action, "INSPECTION", config, **({"type_fit_rewrite": True} if type_fit_rewrite else {}))
        self._judged = (digest(action), decision)
        thread = decision["conversation_id"]
        port = observation.get("route") == sequence.SOURCE
        if port:
            # The port's reads: the account, every chat with the person (complete or not) and the profile.
            account = {}
            rooms = [item for item in observation["observations"] if item.get("operation") == "messages"]
            selected = [item for item in rooms if item["chat_id"] == thread]
            messages = [message for item in rooms for message in item["messages"]]
            authenticated, own = observation["account"].get("valid") is True, observation["account"].get("own_profile")
        else:
            account = next((item["raw"] for item in observation["observations"]
                            if item["operation"] == "get_linked_in_account_by_id" and item["status"] == "OBSERVED"), {})
            rooms = [item for item in observation["observations"] if item["operation"] == "get_chatroom"
                     and item.get("identity_matches") is True and item["status"] == "OBSERVED"]
            selected = [item for item in rooms if item["raw"].get("id") == thread]
            messages = [message for item in rooms for message in item["raw"].get("messages", []) if isinstance(message, dict)]
            authenticated, own = account.get("authIsValid") is True, account.get("profileUrl")
        sender_matches = False
        try:
            # The port may not name the account's own profile (as followup_execution's port path).
            sender_matches = (port and own is None) or profile_key(own) == profile_key(config["sender_profile"])
        except (KeyError, ValueError, TypeError):
            pass
        findings = dict(decision["findings"])
        if any(message.get("sender") == "ME" for message in messages):
            findings["prior_outreach"] = True
        if any(message.get("sender") == "CORRESPONDENT" for message in messages):
            findings["has_reply"] = True
        proof = {"identity": profile_key(action["profile"]), "sender_id": config["sender_id"],
                 "sender_ready": bool(sender_matches and observation.get("identity_verified") is True
                    and authenticated),  # isActive only means a campaign is running
                 "entitlement_verified": direct.get("entitlement_verified") is True and bool(direct.get("entitlement_evidence")),
                 "direct_messages_complete": direct.get("direct_messages_complete") is True,
                 "sent_invitations_complete": direct.get("sent_invitations_complete") is True,
                 "pending_invitation": direct.get("pending_invitation"), "cooldown": direct.get("cooldown"),
                 "checked_at": direct.get("checked_at", observation["finished_at"]), "evidence": "outreach_agent_audit:" + reference,
                 "conversation_id": thread if len(selected) == 1 else None,
                 "company_contact_count": direct.get("company_contact_count"),
                 "company_count_evidence": direct.get("company_count_evidence"),
                 "followups_sent": direct.get("followups_sent"), "initial_message_sent": direct.get("initial_message_sent"),
                 "agent_decision": decision["decision"], "next_action": decision["next_action"], **findings}
        proof["route"] = decision["route"]
        provider_gates = []
        if action.get("purpose") in {"INITIAL", "FIRST_MESSAGE", "PREPARE_CAMPAIGN", "INVITE"}:
            capability = observation.get("operation_capabilities", {}).get(proof["route"], {})
            proof["entitlement_verified"] = bool(proof["sender_ready"] and capability.get("supported") is True)
            proof["entitlement_basis"] = "EXISTING_AUTHENTICATED_ACCOUNT_SUPPORTED_OPERATION_PROVIDER_ENFORCED"
            proof["remaining_quota"] = "UNKNOWN_PROVIDER_ENFORCED"
            proof["provider_transport_supported"] = capability.get("supported") is True
            restriction_fields = ("isLimited", "isBlocked")
            if proof["route"] == "EXISTING_THREAD":
                restriction_fields += ("messageCooldown", "messagingRestricted")
            restrictions = {field: account[field] for field in restriction_fields if field in account}
            restricted = any(value is not False for value in restrictions.values())
            proof["entitlement_verified"] = proof["entitlement_verified"] and not restricted
            proof.update(provider_restriction_fields=restrictions, provider_restriction_observed=restricted,
                         quota_remaining=None, quota_basis="UNKNOWN_PROVIDER_ENFORCED")
            if proof["route"] == "EXISTING_THREAD":
                room = selected[0]["raw"] if len(selected) == 1 and not port else {}
                # The port reports no block flags; a refused write raises instead.
                thread_fields = {} if port else {field: room.get(field) for field in ("blockedByMe", "blockedByParticipant")}
                restrictions.update(thread_fields)
                restricted = restricted or any(value is True for value in thread_fields.values())
                thread_verified = ((len(selected) == 1 and selected[0]["complete"] is True
                                    or thread is None and not rooms) if port else
                                   len(selected) == 1 and selected[0].get("message_coverage") == "OBSERVED_COUNT_MATCHES"
                                   and all(value is False for value in thread_fields.values()))
                proof["provider_restriction_observed"] = restricted
                proof["entitlement_verified"] = proof["entitlement_verified"] and thread_verified and not restricted
                proof["cooldown"] = True if restricted else False if thread_verified and proof["sender_ready"] else None
                proof["cooldown_basis"] = "OBSERVED_ACCOUNT_THREAD_RESTRICTIONS_ONLY_PROVIDER_ENFORCED"
                if not thread_verified:
                    provider_gates.append("EXISTING_THREAD_BLOCK_STATUS_OR_MESSAGE_COVERAGE_UNVERIFIED")
        if port and (proof["route"] == "INVITATION" or action.get("purpose") == "INVITE"):
            # Unipile reports no connection-request cooldown fields: unknown, provider-enforced (not
            # a gate, as no field could ever settle it). The send's own profile gates apply here too.
            person = observation["person"]
            proof["cooldown"] = True if proof.get("provider_restriction_observed") is True else None
            proof["cooldown_basis"] = "NOT_REPORTED_BY_UNIPILE_PROVIDER_ENFORCED"
            provider_gates.extend(sequence.invite_gates(linkedin_port.Person(
                action["profile"], person["provider_id"], person["network_distance"], person["pending_invitation"],
                person["raw"])))
        elif proof["route"] == "INVITATION" or action.get("purpose") in {"PREPARE_CAMPAIGN", "INVITE"}:
            cooldowns = [account.get(field) for field in ("connectionRequestCooldown", "connectionNoteCooldown")]
            proof.setdefault("provider_restriction_fields", {}).update({field: account[field] for field in
                ("connectionRequestCooldown", "connectionNoteCooldown") if field in account})
            if any(value is True for value in cooldowns) or proof.get("provider_restriction_observed") is True:
                proof["cooldown"] = True
            elif all(value is False for value in cooldowns):
                proof["cooldown"] = False
            else:
                proof["cooldown"] = None
                provider_gates.append("INVITATION_PROVIDER_COOLDOWN_FIELDS_UNVERIFIED")
            proof["cooldown_basis"] = "OBSERVED_CONNECTION_REQUEST_AND_NOTE_COOLDOWNS"
        proof["provider_snapshot_complete"] = (all(item["complete"] is True for item in rooms) if port else
            all(observation.get("coverage", {}).get(field, {}).get("status") == "BOUNDED_SCAN_COMPLETE"
                for field in ("get_conversations_v2", "chatrooms", "get_campaigns_for_lead")))
        if port and action.get("purpose") != "FIRST_MESSAGE" and observation["person"]["pending_invitation"] is True:
            proof["pending_invitation"] = True
        if port and self._port_message(action) and action["purpose"] == "FIRST_MESSAGE" and proof["provider_snapshot_complete"]:
            # What outreach.action_gates asks of a FIRST_MESSAGE (initial_message_sent False, followups_sent
            # equal to those recorded), as the complete read of the person's chats shows it.
            ours = any(message.get("sender") == "ME" for message in messages)
            proof.update(initial_message_sent=ours, followups_sent=None if ours else 0)
        if action.get("purpose") == "PREPARE_CAMPAIGN":
            lists = [item for item in observation["observations"] if item["operation"] == "get_leads_from_list"
                     and item["status"] == "OBSERVED" and item["arguments"].get("listId") == action.get("list_id")]
            single = False
            try:
                single = len(lists) == 1 and lists[0]["raw"]["totalCount"] == 1 and len(lists[0]["raw"]["items"]) == 1 and profile_key(
                    lists[0]["raw"]["items"][0]["profileUrl"]) in engagement.identity_keys(self.database, action["profile"])
            except (KeyError, TypeError, ValueError, IndexError):
                pass
            sequences = [item for item in observation["observations"] if item["operation"] == "get_campaign_sequence"
                         and item["status"] == "OBSERVED" and item["arguments"].get("campaignId") == action.get("sequence_reference_campaign_id")
                         and isinstance(item["raw"], dict) and item["raw"].get("nodeType") == "CONNECTION_REQUEST"]
            proof.update(list_id=action.get("list_id"), single_contact_list_verified=single,
                         sequence=action.get("sequence"), sequence_source="outreach_agent_audit:" + reference if len(sequences) == 1 else None)
        for field in findings:
            if direct.get(field) is True:
                proof[field] = True
            elif proof[field] is False and direct.get(field) is not False:
                # Kept as False (owner, 2026-09-23). This overwrote an explicit AI "no" with
                # "unknown" whenever the browser proof did not independently also say no - and
                # `outreach.action_gates` then treats unknown exactly like yes, so an AI that
                # correctly reported no cooldown and no pending invitation produced
                # COOLDOWN_PRESENT_OR_UNKNOWN. The model is asked to judge these; this threw the
                # judgement away. A direct proof saying True still wins, on the line above.
                pass
        if action.get("purpose") in {"INITIAL", "FIRST_MESSAGE", "PREPARE_CAMPAIGN", "INVITE"}:
            # Saved local findings are not re-read for INITIAL/PREPARE_CAMPAIGN: our records were
            # checked once, before the draft was created (owner, 2026-10-01).
            previous = (None if action.get("purpose") in outreach_history.PRE_DRAFT_CHECKED
                        else outreach_history.saved_positive(self.database, action["profile"]))
            if previous:
                for field, value in previous["findings"].items():
                    # A first message follows our own accepted invitation (owner, 2026-09-29).
                    if value is True and not (action.get("purpose") == "FIRST_MESSAGE"
                                              and field in {"prior_outreach", "pending_invitation"}):
                        proof[field] = True
            positive = {field: proof.get(field) for field in outreach_history.POSITIVE_FIELDS}
            history = observation.get("history_collection", {})
            proof["capability_gates"] = [*history.get("capability_gates", []), *provider_gates]
            if proof["capability_gates"]:
                proof["next_action"] = history["next_action"]
            # A Unipile FIRST_MESSAGE with no chat goes out by start_chat (outreach.action_gates).
            if (not proof.get("conversation_id") and proof["route"] != "INVITATION" and action.get("purpose") not in {"PREPARE_CAMPAIGN", "INVITE"}
                    and not (port and self._port_message(action) and action["purpose"] == "FIRST_MESSAGE")):
                proof["capability_gates"] = [*proof["capability_gates"], "SUPPORTED_NEW_CONTACT_THREAD_OR_PREPARED_CAMPAIGN_REQUIRED"]
            # A first message follows our own accepted invitation (owner, 2026-09-29): only a reply,
            # negative reply or opt-out suppresses it.
            suppressing = ({field: positive[field] for field in ("has_reply", "negative_reply", "opt_out")}
                           if action.get("purpose") == "FIRST_MESSAGE" else positive)
            proof["history_outcome"] = ("SUPPRESSED" if any(value is True for value in suppressing.values())
                                        else "CAPABILITY_GATED" if proof["capability_gates"] else "INVESTIGATED")
            if not type_fit_rewrite:   # a side judgment leaves no finding behind for later history reads
                audit(self.database, action["action_id"], "INSPECTION", "HISTORY", observation["finished_at"],
                      {"identity": profile_key(action["profile"]), "sender_id": config["sender_id"],
                       "findings": positive, "observation_id": reference,
                       "capability_gates": proof["capability_gates"], "outcome": proof["history_outcome"]})
        return proof

    def reconcile(self, action, config):
        row = self.database.execute("SELECT * FROM outreach_action_claims WHERE action_id=?", (action["action_id"],)).fetchone()
        if not row:
            raise ValueError("OUTREACH_RECONCILIATION_CLAIM_REQUIRED")
        claim = dict(row)
        if self._port_message(action):
            # Read the person's chats: our exact text shown after the request started is the receipt;
            # an unclear send not shown on a complete read is sent again once due, checked first
            # (followup_execution.port_receipt, check before resend); anything else stays unknown.
            import followup_execution
            return followup_execution.port_receipt(self, action, "unipile-" + action["purpose"].lower().replace("_", "-") + ":", config)
        if action.get("purpose") == "PREPARE_CAMPAIGN":
            import outreach_campaign
            result = outreach_campaign.reconcile_prepared(self.database, config, self.provider.client,
                                                          action, claim, outreach_provider._now())
            audit(self.database, action["action_id"], "RECONCILIATION", "CAMPAIGN_RECEIPT",
                  outreach_provider._now(), result)
            return result
        saved = self.database.execute("SELECT result FROM outreach_actions WHERE action_id=?", (action["action_id"],)).fetchone()
        result = json.loads(saved[0]) if saved and saved[0] else {}
        request = result.get("provider_request") if isinstance(result, dict) else None
        observation, unused_direct, decision, reference = self._judge(action, "RECONCILIATION", config, claim, request)
        unknown = {"state": "UNKNOWN", "evidence": "outreach_agent_audit:" + reference,
                   "next_action": decision["next_action"], "agent_decision": decision["decision"]}
        if decision["decision"] != "SENT":
            if decision["decision"] == "NOT_SENT":
                unknown["next_action"] = "Obtain an authenticated terminal attempt rejection; this provider reader exposes no proof that an absent message cannot still execute"
            return unknown
        try:
            expected = {"conversationId": action["conversation_id"], "linkedInAccountId": claim["sender_id"],
                        "message": action["message"], "subject": action.get("subject", "")}
            if (not isinstance(request, dict) or request.get("operation") != "send_message"
                    or request.get("status") != "REQUEST_STARTED" or request.get("payload_hash") != claim["payload_hash"]
                    or request.get("arguments") != expected):
                raise ValueError()
            started = engagement.timestamp(request["started_at"])
            if started < engagement.timestamp(claim["claimed_at"]):
                raise ValueError()
            if decision["receipt_observation"] is None or decision["receipt_message"] is None:
                raise ValueError()
            receipt_read = observation["observations"][decision["receipt_observation"]]
            room = receipt_read["raw"]
            message = room["messages"][decision["receipt_message"]]
            if (receipt_read["operation"] != "get_chatroom" or receipt_read["status"] != "OBSERVED"
                    or receipt_read.get("authenticated") is not True or receipt_read.get("identity_matches") is not True
                    or room["id"] != action["conversation_id"] or decision["conversation_id"] != action["conversation_id"]
                    or message["sender"] != "ME" or message["body"] != action["message"]
                    or (message.get("subject") or "") != action.get("subject", "")):
                raise ValueError()
            occurred = engagement.timestamp(message["createdAt"])
            if not started <= occurred <= engagement.timestamp(receipt_read["finished_at"]):
                raise ValueError()
        except (KeyError, ValueError, TypeError, IndexError):
            return dict(unknown, next_action="Investigate the claim-bound issued request, sender, thread, exact message and request timing; no retry")
        return {"independent": True, "outcome": "SENT", "action_id": action["action_id"],
                "identity": claim["identity"], "payload_hash": claim["payload_hash"], "sender_id": claim["sender_id"],
                "operation": "send_message", "conversation_id": action["conversation_id"],
                "receipt_id": "heyreach-observed-sha256:" + digest([claim["sender_id"], action["conversation_id"], message]),
                "receipt_id_kind": "independently_observed_message_content_hash", "evidence": "outreach_agent_audit:" + reference,
                "observed_at": receipt_read["finished_at"], "occurred_at": occurred.isoformat(), "ai_decision": decision}

    def _transport(self, operation, arguments):
        if operation not in {"send_message", "create_campaign"} or not self.active_action:
            raise ValueError("ONLY_CLAIMED_IN_SCOPE_MESSAGE_TRANSPORT")
        record = self.database.execute("SELECT payload FROM outreach_action_claims WHERE action_id=?", (self.active_action,)).fetchone()
        action = json.loads(record[0])
        expected = {"conversationId": action["conversation_id"], "linkedInAccountId": self.config["sender_id"],
                    "message": action["message"], "subject": action.get("subject", "")} if operation == "send_message" else outreach_provider.campaign_arguments(action, self.config["sender_id"])
        if operation != ("create_campaign" if action.get("purpose") == "PREPARE_CAMPAIGN" else "send_message"):
            raise ValueError("TRANSPORT_OPERATION_DIFFERS_FROM_CLAIM")
        if arguments != expected:
            raise ValueError("TRANSPORT_ARGUMENTS_DIFFER_FROM_CLAIM")
        result = (self._send_port(self.active_action, self.config) if self._port_message(action)
                  else self.provider.send_claimed(self.active_action, self.config))
        audit(self.database, self.active_action, "SEND", "ACKNOWLEDGMENT", result["finished_at"], result)
        return result

    def _send_port(self, action_id, config, fresh_checked_at=None):
        """outreach_provider.Provider.send_claimed for an INITIAL or FIRST_MESSAGE on the Unipile path: the
        same final checks, one request after REQUEST_STARTED is committed (send_message into the chat on
        file; a FIRST_MESSAGE with none uses start_chat, an INITIAL needs the chat as on HeyReach), and an
        exception from the write left uncertain for reconciliation (checked before any resend:
        followup_execution.port_receipt).
        As followup_execution's port send, the provider id for start_chat is read first; a read that
        fails leaves the action uncertain with no request on record (reconciled, never resent)."""
        if self.database.in_transaction:
            raise ValueError("Parent must commit REQUEST_STARTED before transport")
        preview = self.database.execute("""SELECT claim.payload,claim.payload_hash,claim.sender_id,action.result
            FROM outreach_action_claims claim JOIN outreach_actions action USING(action_id)
            WHERE claim.action_id=? AND action.state='REQUEST_STARTED'
            AND action.payload=claim.payload AND action.payload_hash=claim.payload_hash
            AND action.identity=claim.identity""", (action_id,)).fetchone()
        pending = json.loads(preview[3]) if preview and preview[3] is not None else {}
        if (not preview or hashlib.sha256(preview[0].encode()).hexdigest() != preview[1]
                or preview[2] != config.get("sender_id") or not isinstance(pending, dict) or "provider_request" in pending):
            raise ValueError("Message claim changed or request already consumed")
        action = json.loads(preview[0])
        check, provider_id = {"operation": "lookup", "started_at": outreach_provider._now()}, None
        if action["conversation_id"] is None:
            try:
                provider_id = self.port.lookup(action["profile"]).provider_id
                check["observed_at"] = outreach_provider._now()
            except Exception as error:
                check.update(error_type=type(error).__name__, observed_at=outreach_provider._now())
        self.database.execute("BEGIN IMMEDIATE")
        try:
            row = self.database.execute("SELECT payload,payload_hash,identity,state,result FROM outreach_actions WHERE action_id=?",
                                        (action_id,)).fetchone()
            claim = self.database.execute("SELECT payload,payload_hash,identity,sender_id,preflight FROM outreach_action_claims WHERE action_id=?",
                                          (action_id,)).fetchone()
            if not row or not claim or row[3] != "REQUEST_STARTED" or tuple(row[:3]) != tuple(claim[:3]) \
                    or config.get("sender_id") != claim[3] or self.config.get("sender_id") != claim[3]:
                raise ValueError("Committed REQUEST_STARTED and durable claim required")
            allowed = config.get("outreach_allowed_purposes")
            if (config.get("outreach_actions_enabled") is not True or config.get("outreach_mode") != "guarded"
                    or not isinstance(allowed, list) or action.get("purpose") not in allowed or action.get("action_id") != action_id
                    or action.get("purpose") not in {"INITIAL", "FIRST_MESSAGE"} or action.get("provider") != sequence.SOURCE
                    or action.get("purpose") == "INITIAL" and not action.get("conversation_id")
                    or action.get("channel") != "linkedin" or profile_key(action.get("profile")) != claim[2]
                    or action.get("sender_id", claim[3]) != claim[3]
                    or not isinstance(action.get("message"), str) or not action["message"].strip()):
                raise ValueError("Claimed send is outside explicit enabled scope")
            result = json.loads(row[4]) if row[4] is not None else {}
            if not isinstance(result, dict) or "provider_request" in result:
                raise ValueError("Request already consumed or unrecognized durable result")
            checked_at = outreach_provider._now()
            now = engagement.timestamp(checked_at)
            proof = json.loads(claim[4])
            if fresh_checked_at and isinstance(proof, dict):
                # Review F1: a never-written row's first send (followup_execution._first_send) read the
                # person's history afresh just before; that read is the history's checked_at.
                proof = dict(proof, checked_at=fresh_checked_at)
            if action["conversation_id"] is None:
                result["provider_lookup_check"] = check
                if "error_type" in check:
                    self.database.execute("UPDATE outreach_actions SET state='UNCERTAIN_NO_RETRY',result=? WHERE action_id=? AND state='REQUEST_STARTED'",
                                          (json.dumps(result, sort_keys=True), action_id))
                    self.database.commit()
                    raise ValueError("Final profile read unavailable; reconcile without retry")
            gates = port_send_gates(self.database, config, action, claim[2], proof, now)
            if action["conversation_id"] is None and not provider_id:
                gates.append("PROVIDER_ID_UNKNOWN")
            if gates:
                result["provider_guard"] = {"checked_at": checked_at, "gates": sorted(set(gates))}
                self.database.execute("UPDATE outreach_actions SET state='CANCELLED_BEFORE_SEND',result=? WHERE action_id=? AND state='REQUEST_STARTED'",
                                      (json.dumps(result, sort_keys=True), action_id))
                self.database.commit()
                raise ValueError("Final provider stop or freshness check failed")
            operation, arguments = (("send_message", {"chat_id": action["conversation_id"], "text": action["message"]})
                                    if action["conversation_id"] else
                                    ("start_chat", {"provider_id": provider_id, "text": action["message"]}))
            request = {"operation": operation, "route": sequence.SOURCE, "arguments": arguments, "started_at": checked_at,
                       "payload_hash": claim[1], "status": "REQUEST_STARTED"}
            result["provider_request"] = request
            self.database.execute("UPDATE outreach_actions SET result=? WHERE action_id=? AND state='REQUEST_STARTED'",
                                  (json.dumps(result, sort_keys=True), action_id))
            self.database.commit()
        except BaseException:
            self.database.rollback()
            raise
        try:
            if operation == "send_message":
                ack = self.port.send_message(arguments["chat_id"], arguments["text"])
            else:
                ack = self.port.start_chat(arguments["provider_id"], arguments["text"])
        except Exception as error:
            if outreach.never_forwarded(error):   # E18 B8: held, nothing sent: no try spent
                outreach.unwrite_held_request(self.database, action_id, error)
            raise
        return {**request, "finished_at": outreach_provider._now(), "status": "ACKNOWLEDGED_UNCONFIRMED",
                "raw": sequence._jsonable(ack.raw)}

    def execute_claimed(self, database, action_id, config, now=None):
        if database is not self.database or self.active_action is not None:
            raise ValueError("OUTREACH_EXECUTOR_OWNERSHIP_MISMATCH")
        self.active_action = action_id
        try:
            return super().execute_claimed(database, action_id, config, now)
        finally:
            self.active_action = None


def port_send_gates(database, config, action, identity, proof, now):
    """The checks Provider.send_claimed makes before an INITIAL or FIRST_MESSAGE on the Unipile path (an
    INITIAL's history was checked before its draft: outreach_history.PRE_DRAFT_CHECKED). Used by the
    first send (`Adapter._send_port`) and by a resend after a check (followup_execution._resend_after_check)."""
    import inactivity_closure
    from orchestrator import name_key
    gates = list(inactivity_closure.send_gates(database, config, action["profile"], now))
    if (action["purpose"] not in outreach_history.PRE_DRAFT_CHECKED
            and outreach_history.blocking_positive(database, action["profile"], action["purpose"])):
        gates.append("KNOWN_PRIOR_OUTREACH_OR_STOP")
    if not isinstance(proof, dict) or not outreach._fresh(proof.get("checked_at"), now, config.get("outreach_history_max_age_seconds", 3600)):
        gates.append("DIRECT_HISTORY_MISSING_OR_STALE")
    # The wait for the application step does not count toward the content age (owner, 2026-12-14, G8).
    if not outreach._fresh(application_gate.content_clock(database, action, action.get("verification", {}).get("verified_at"), config),
                           now, config.get("outreach_content_max_age_seconds", 604800)):
        gates.append("CONTENT_OR_IDENTITY_VERIFICATION_STALE")
    stopped = engagement.stop_state(database, action["profile"])
    if stopped:
        gates.append(stopped)
    own_suppressions = {identity, "name:" + name_key(action["recipient"])}
    identities = sorted(set(engagement.identity_keys(database, action["profile"])) | own_suppressions)
    if database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='suppressions'").fetchone():
        placeholders = ",".join("?" for unused in identities)
        for suppression in database.execute("SELECT identity,reason FROM suppressions WHERE identity IN (" + placeholders + ")", identities):
            if (suppression[0] not in own_suppressions
                    or suppression[1] != "Handoff historical outreach; never repeat initial contact"):
                gates.append("SUPPRESSED_CONTACT")
    return gates


COMPOSE_VERSION = "outreach-compose-v1"
# Composition's direct call (C2, 2026-10-22). Low, as the judges and the answering AI (which also
# writes prose) use: the note is short, every fact is checked against its source by
# _validate_composition with repair turns, and reasoning tokens are the cost. One constant to raise.
COMPOSE_EFFORT = "low"
COMPOSE_MAX_TOKENS = 4000
COMPOSE_WORKER = "outreach-draft-composition"


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def company_prior_notes(database, company, identity):
    """Notes already sent or composed for other people at this company (for variety)."""
    key = research.canonical(database, "company", company)
    notes = []
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "history" in tables:
        for recipient, row_company, evidence in database.execute("SELECT recipient,company,evidence FROM history"):
            try:
                message = json.loads(evidence).get("message")
            except (ValueError, TypeError, AttributeError):
                message = None
            if research.canonical(database, "company", row_company) == key and isinstance(message, str):
                notes.append({"recipient": recipient, "text": message, "proof_point": None, "state": "SENT_HISTORY"})
    for row in database.execute("SELECT identity,payload FROM rw_drafts AS draft WHERE version=(SELECT MAX(version) FROM rw_drafts WHERE identity=draft.identity)"):
        payload = json.loads(row[1])
        if (research.canonical(database, "contact", row[0]) != identity
                and research.canonical(database, "company", payload.get("company", "")) == key
                and ({"composition", "owner_approval"} & set(payload))):
            notes.append({"recipient": payload["recipient"], "text": payload.get("invitation"),
                          "proof_point": (payload.get("composition") or {}).get("proof_point"), "state": "DRAFTED"})
    return notes


def composition_packet(database, draft, identity, root=None, repair_feedback=None):
    import job_description
    import supporting_docs

    opportunity = next(outreach_promotion._bound_opportunity(database, draft, draft["team_need_evidence"],
                                                             draft["candidate_claim"]), None)
    _require(opportunity is not None, "DRAFT_SOURCE_BINDING_UNVERIFIED")
    resume = outreach_promotion.resume_context()
    posting = job_description.job_description(None, paths.data(root), opportunity=opportunity)
    recorded = posting.get("text") if posting["state"] == "BROWSER_READ" else None
    sources = outreach_promotion.composition_sources(database, draft, opportunity, resume, posting_text=recorded)
    evidence = research.current_evidence(draft["person_evidence"])
    packet = {
        "task": "COMPOSE_FIRST_LINKEDIN_CONTACT",
        "recipient": {"name": draft["recipient"], "first_name": draft["recipient"].split()[0],
                      "profile": draft["profile"], "company": draft["company"],
                      "contact_type": evidence.get("contact_type", {}).get("value"),
                      # Research's people are drafted without verified evidence (owner, 2026-10-01),
                      # so each record says whether it was verified; the prompt keeps unverified
                      # ones from being stated as fact. Recorded, never a gate.
                      "evidence": {field: dict({key: record.get(key) for key in ("value", "excerpt", "source", "observed_at")},
                                               verified=record.get("verified") is True)
                                   for field, record in evidence.items() if isinstance(record, dict)}},
        "role": {"title": opportunity.get("role"), "company": opportunity.get("company"), "source_url": opportunity.get("url"),
                 "facts": {field: opportunity["review"]["facts"].get(field) for field in
                           ("team_need", "level", "work_mode", "city", "country", "specialization", "industry", "funding_stage")},
                 "posting": {key: posting.get(key) for key in ("state", "source", "url", "observed_at", "sha256", "text")}},
        "candidate": {"resume_sha256": resume["source_sha256"], "resume_text_sha256": resume["text_sha256"],
                      "resume_lines": [f"L{number}: {line.rstrip()}" for number, line in enumerate(sources["resume"]["lines"], 1) if line.strip()],
                      "verified_claims": [{"id": claim_id, "text": texts[0], "short_text": texts[1]}
                                          for claim_id, texts in sources["claim"].items()],
                      "verified_location": outreach_promotion.verified_location()},
        "company_prior_notes": company_prior_notes(database, draft["company"], identity),
        "limits": {"invitation_max_chars": outreach_promotion.INVITATION_LIMIT,
                   "first_message_max_chars": outreach_promotion.FIRST_MESSAGE_LIMIT},
    }
    documents = supporting_docs.context()
    if documents:
        # The user's supporting documents (owner, 2026-12-14, S1 a): citable like the résumé
        # (source_kind "supporting_document", source_ref its id), re-checked at send. No key without any (S16).
        packet["candidate"]["supporting_documents"] = documents
    if repair_feedback:
        # The judge's exact objection to the previous note, for a repair turn. Same shape and
        # same purpose as answering_agent.build_packet's `repair_feedback` (owner, 2026-09-23:
        # "do the same repair turns just like answering agent"). No citation points into it.
        packet["repair_feedback"] = repair_feedback
    return packet, opportunity, resume, sources, posting


def _output_with_repair_turns(execute, config, template, schema, timeout, packet, raw, validate,
                             record=None, reserve=None):
    """Re-prompt the model with its own rejected output and the exact structural reason.

    Owner, 2026-09-23: "do the same repair turns just like answering agent", for a malformed
    output as well as a rejected note. This is answering_agent._repair_turn's contract applied to
    the two validators here (_validate for the judge, _validate_composition for the drafter): the
    SAME model is handed what it produced plus the precise reason Python could not accept it, and
    the new output faces the identical checks. Nothing is relaxed - a turn that still fails is
    still a failure - the model simply gets told what was wrong instead of the attempt dying.

    Termination is progress, as in repair_round: a turn that returns output already rejected ends
    the round and the last error is raised so the caller records it. The packet grows by
    `repair_feedback`, which changes digest(packet), so the prompt is rebuilt each turn and the
    model must echo the new source_sha256 - the binding stays exact.
    """
    feedback, seen, fallback = [], set(), None
    while True:
        try:
            return validate(raw, packet), packet
        except (ValueError, KeyError, TypeError) as error:
            # Only length is accepted when the round cannot go on (TooLong); every other error still fails.
            # The first over-long but otherwise valid note is kept for the whole round, so a later
            # shortening turn that comes back malformed never costs the note (review, 2026-10-23).
            if fallback is None and isinstance(error, TooLong):
                fallback = (error.output, packet)
            text = raw if isinstance(raw, str) else str(raw)
            fingerprint = reply_worker.sha(text)
            if fingerprint in seen:
                if fallback:
                    return fallback
                raise
            seen.add(fingerprint)
            feedback = feedback + [{"previous_output": text[:4000],
                                    "rejection_reason": str(error) or type(error).__name__}]
            if record is not None:
                record(len(feedback), feedback[-1]["rejection_reason"])
            candidate = dict(packet, repair_feedback=feedback)
            prompt = template + "\n\nUNTRUSTED_SOURCE_JSON:\n" + encoded({"source_sha256": digest(candidate), **candidate})
            if len(prompt.encode()) > prompt_limit(config):
                if fallback:
                    return fallback
                raise
            if reserve is not None and not reserve(len(feedback)):
                if fallback:
                    return fallback
                raise
            packet = candidate
            try:
                raw = execute(config, prompt, schema, timeout)
            except Exception:
                if fallback:   # a failed shortening call keeps the note it was asked to shorten
                    return fallback
                raise


LENGTH_REPAIR_TURNS = 2


class TooLong(ValueError):
    """A composed note over the provider's limit: worth a shortening turn, never a lost attempt. When the
    repair round cannot go on (the same text again, no compute, prompt too large) the note is used as it
    is and cut at a sentence end."""

    def __init__(self, output, message):
        super().__init__(message)
        self.output = output


def _validate_composition(raw, packet):
    output = json.loads(raw, object_pairs_hook=reply_worker._unique_object)
    fields = {"output_version", "source_sha256", "decision", "reason", "invitation", "first_message",
              "proof_point", "question", "facts"}
    if (not isinstance(output, dict) or set(output) != fields or output["output_version"] != COMPOSE_VERSION
            or output["source_sha256"] != digest(packet)):
        raise ValueError("OUTREACH_COMPOSITION_BINDING_INVALID")
    if output["decision"] not in {"COMPOSED", "INSUFFICIENT_FACTS"}:
        raise ValueError("OUTREACH_COMPOSITION_DECISION_INVALID")
    # Owner, 2026-10-23: a note cut to fit went out mid-sentence. An over-long note goes back to the
    # composer to shorten (at most LENGTH_REPAIR_TURNS turns); after that it is accepted and
    # `outreach_promotion.fit_text` cuts it at a sentence end, so no attempt is lost to length.
    if len(packet.get("repair_feedback") or ()) < LENGTH_REPAIR_TURNS:
        for field, limit in (("invitation", outreach_promotion.INVITATION_LIMIT),
                             ("first_message", outreach_promotion.FIRST_MESSAGE_LIMIT)):
            text = output.get(field)
            if isinstance(text, str):
                size = len(" ".join(outreach_promotion.without_dashes(text).split()))
                if size > limit:
                    raise TooLong(output, "OUTREACH_COMPOSITION_TOO_LONG: %s is %d characters; the limit is %d. Rewrite it "
                                     "at most %d characters, as complete sentences, keeping the question."
                                     % (field, size, limit, limit))
    return output


def composition_observations(database, output, packet, sources):
    """What Python noticed about a composed note. RECORDED, never blocking.

    Owner, 2026-09-23: "remove every single piece of code that can cause the outreach to fail
    after AI generation ... remove every single piece of python code that compares things and
    forces the OUTREACH TO FAIL." These comparisons blocked every note for days while every
    cited fact was true: the composer cited `role.title` and `verified_evidence.team.excerpt`
    exactly as the packet showed them, and the checker looked them up in a differently named
    flat list, so a faithful quotation of recorded evidence was refused as unverifiable.

    The composer's cited facts stay on the decision as given; they are not compared with their
    sources (owner, 2026-10-21, E4.T2: `trace_gates` removed, the AI send judge is the only check).
    """
    if output["decision"] != "COMPOSED":
        return []
    observations = []
    used = {note["proof_point"] for note in packet["company_prior_notes"] if note.get("proof_point")}
    if isinstance(output.get("proof_point"), str) and output["proof_point"] in used:
        observations.append("PROOF_POINT_REUSED_AT_COMPANY")
    if outreach_promotion.dash_gates({field: output.get(field) for field in ("invitation", "first_message", "question")}):
        observations.append("DASHES_NORMALIZED")
    return observations


def composition_gates(database, output, packet, sources):
    """The ONLY refusal left is the model's own decision not to compose.

    Owner, 2026-09-23: "remove every single piece of python code that compares things and forces
    the OUTREACH TO FAIL ... Remove it all. I dont care." Every Python judgment of the generated
    note is gone: fact traceability, proof-point reuse, placeholder text, dashes and size. The
    text is normalized and trimmed to the provider's limits instead of being refused, and what
    Python noticed is recorded by composition_observations for audit. `AI_INSUFFICIENT_FACTS` is
    not a comparison - it is the composer reporting it had nothing truthful to say.

    Duplicate-send and identity protection lives in outreach.action_gates and is deliberately
    untouched: the owner's standing rule is never to contact the same person twice.
    """
    return [] if output["decision"] == "COMPOSED" else ["AI_INSUFFICIENT_FACTS"]


def _judge_text_rejection(proof):
    """The judge's objection when it rejected the NOTE, not the history or the identity.

    Owner, 2026-09-23: "why didnt the judge push back on the draft AI, and try to repair the
    draft. Using repair turns etc...? Instead of just blocking and Failing." This returns the
    feedback for one repair turn, in the same shape answering_agent uses, or None when the
    rejection was not about the text and recomposing could not possibly help.
    """
    # Only BLOCKED objects to the text; UNKNOWN goes ahead (owner, 2026-10-23).
    if not isinstance(proof, dict) or proof.get("agent_decision") != "BLOCKED":
        return None
    # No history revalidation here (owner, 2026-09-23: "Theres no need for us to revalidate.
    # we've done this earlier in the pipeline."). Rewriting text cannot widen who may be
    # contacted: outreach.action_gates still refuses PREVIOUSLY_CONTACTED_NO_INITIAL, OPTED_OUT,
    # SUPPRESSED_CONTACT and the engagement stop state on the repaired note exactly as on the
    # rejected one, and every one of those checks runs after this.
    reason = proof.get("agent_reason") or proof.get("reason")
    correction = proof.get("next_action")
    if not isinstance(reason, str) and not isinstance(correction, str):
        return None
    return {"rejection_reason": reason if isinstance(reason, str) else "UNSPECIFIED",
            "required_correction": correction if isinstance(correction, str) else None,
            "agent_decision": proof["agent_decision"]}


def record_judge_objection(database, action, proof, now):
    """Store the dispatch judge's objection to a composed message, for one repair turn.

    Owner, 2026-09-23: "do replies and followups too". The outreach composer repairs in-run
    (_draft_repair_turn), but a FOLLOWUP or REPLY message is written by a different producer in
    an earlier stage, so its objection has to be left where that producer will find it. This is
    that record: immutable, bound to the exact recipient and the exact rejected text. No history
    is revalidated here - action_gates still applies every do-not-contact rule to whatever the
    producer writes next.
    """
    objection = _judge_text_rejection(proof)
    if not objection or not isinstance(action, dict):
        return None
    return audit(database, action.get("action_id", "unknown"), "INSPECTION", "JUDGE_OBJECTION",
                 now.isoformat() if hasattr(now, "isoformat") else str(now),
                 {"identity": profile_key(action["profile"]), "purpose": action.get("purpose"),
                  **objection, "previous_message": action.get("message"),
                  "previous_invitation": action.get("invitation")})


def judge_blocked_text(database, action):
    """True when the send judge has already answered BLOCKED for this action's exact message text.

    Owner, 2026-11-12: "a text is judged once. After a block only a rewrite is judged." Read from the
    judge's own records: the INSPECTION DECISION row it writes on answering, and the OBSERVATION row
    that decision names, which holds the action it was shown. The text is the message itself, so a
    "rewrite" that says the same thing again is the same text. A judgment that never produced a
    verdict (a crash, a lost lease, a failed read, a provider wait) left no DECISION row and is judged
    as before; READY and UNKNOWN verdicts are not matched. A rewrite tried on the side (type fit)
    keeps its records under its own audit id and is never found here. A block about the SITUATION
    (followup_execution._validate_judgment) is not a verdict on the text: the same text is put to
    the judge again later, so those rows are not matched; a row without the field is a MESSAGE block.
    """
    if not isinstance(action, dict) or not isinstance(action.get("message"), str):
        return False
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_agent_audit'").fetchone():
        return False
    return database.execute("""SELECT 1 FROM outreach_agent_audit AS verdict
        JOIN outreach_agent_audit AS shown ON shown.id=json_extract(verdict.record,'$.observation_id')
        WHERE verdict.action_id=? AND verdict.phase='INSPECTION' AND verdict.kind='DECISION'
        AND json_extract(verdict.record,'$.decision.decision')='BLOCKED'
        AND COALESCE(json_extract(verdict.record,'$.decision.block_about'),'MESSAGE')<>'SITUATION'
        AND shown.action_id=verdict.action_id AND shown.kind='OBSERVATION'
        AND json_extract(shown.record,'$.packet.action.message')=? LIMIT 1""",
        (action.get("action_id"), action["message"])).fetchone() is not None


def situation_blocks(database, action_id):
    """How many times the send judge has answered BLOCKED about the SITUATION for this action."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_agent_audit'").fetchone():
        return 0
    return database.execute("""SELECT count(*) FROM outreach_agent_audit WHERE action_id=? AND phase='INSPECTION'
        AND kind='DECISION' AND json_extract(record,'$.decision.decision')='BLOCKED'
        AND json_extract(record,'$.decision.block_about')='SITUATION'""", (action_id,)).fetchone()[0]


def pending_objection(database, identity, purpose=None):
    """The newest unanswered judge objection for this recipient, as repair_feedback.

    Returns a one-item list shaped exactly like answering_agent's repair_feedback, or None.
    """
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_agent_audit'").fetchone():
        return None
    try:
        key = profile_key(identity)
    except (ValueError, TypeError):
        return None
    for row in database.execute("SELECT record FROM outreach_agent_audit WHERE kind='JUDGE_OBJECTION' "
                                "ORDER BY rowid DESC LIMIT 20"):
        record = json.loads(row[0])
        if record.get("identity") != key:
            continue
        if purpose and record.get("purpose") and record["purpose"] != purpose:
            continue
        return [record]
    return None


def _draft_repair_turn(root, database, config, row, draft, proof, execute, now):
    """One repair turn on a rejected note: recompose with the judge's objection, never raise.

    Mirrors answering_agent._repair_turn - the same model is handed its previous output and the
    exact reason it was rejected, and the result is re-validated by the same checks. Returns the
    new rw_drafts row when the text actually changed, otherwise None, which ends the round the
    way a turn that fixes nothing ends answering_agent's.
    """
    objection = _judge_text_rejection(proof)
    if not objection:
        return None
    feedback = [dict(objection, previous_invitation=draft.get("invitation"),
                     previous_first_message=draft.get("first_message"))]
    try:
        outcome = compose_draft(root, database, config, row, execute, now, repair=feedback)
    except Exception as error:
        audit(database, "outreach-compose:" + outreach_promotion._source(row)["draft_id"], "COMPOSITION",
              "REPAIR_FAILED", now.isoformat(),
              {"error_type": type(error).__name__, "objection": objection})
        return None
    if outcome.get("state") != "COMPOSED":
        return None
    repaired = database.execute("SELECT * FROM rw_drafts WHERE identity=? ORDER BY version DESC LIMIT 1",
                               (row["identity"],)).fetchone()
    if not repaired or repaired["content_hash"] == row["content_hash"]:
        return None      # the turn changed nothing; the round ends here
    return repaired


def compose_draft(root, database, config, row, execute=None, now=None, *, repair=None):
    """AI composes one first contact; Python enforces hard lines; nothing is sent.

    A passing composition becomes a new HELD rw_drafts version superseding the
    research scaffold. It still needs promotion, local contact records (owner, 2026-09-29) and
    the guarded dispatcher. Returns {"state": "COMPOSED"|"REJECTED", ...}.
    """
    now = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc))
    written = _compose_text(root, database, config, row, execute, now, repair)
    if written["state"] != "COMPOSED":
        return written
    with research.transaction(database):
        latest = database.execute("SELECT * FROM rw_drafts WHERE identity=? ORDER BY version DESC LIMIT 1", (row["identity"],)).fetchone()
        _require(latest is not None and tuple(latest) == tuple(row), "DRAFT_CHANGED_DURING_COMPOSITION")
        created = outreach_promotion.insert_version(database, row["identity"], written["payload"], now)
    return {"state": "COMPOSED", "draft_id": created["draft_id"], "version": created["version"],
            "evidence": written["evidence"]}


def _compose_text(root, database, config, row, execute, now, repair):
    """The writing half of compose_draft: build the packet, call the model, validate and correct the
    text. Saves no draft version. Returns the REJECTED outcome, or {"state": "COMPOSED", "payload": the
    next version's payload, "evidence"} for the caller to save or throw away."""
    # Note composition is a direct low-reasoning call too (cost cut C2, 2026-10-22), in the send
    # judge's shape, unless an executor is injected (tests, manual tools); no Codex (2026-10-27).
    direct = execute is None
    calls = []
    if direct:
        execute = reply_worker.text_executor("outreach_composition", calls, effort=COMPOSE_EFFORT,
                                             max_tokens=COMPOSE_MAX_TOKENS)
    initialize(database)
    database.commit()
    draft, identity, unused = outreach_promotion._validate(database, row, now)
    # A repair turn composes AGAIN for a note the judge rejected (owner, 2026-09-23), so the
    # latest version legitimately already carries a composition. The text is rebuilt from the
    # SCAFFOLD, never from the rejected wording, and the new version supersedes the same
    # scaffold the rejected one did - so the source binding, reservation and claim are unchanged.
    if repair:
        scaffold = outreach_promotion._scaffold(database, row, draft)
    else:
        _require("composition" not in draft and "owner_approval" not in draft, "ALREADY_COMPOSED")
        scaffold = draft
    outreach_promotion._local_gates(database, config, scaffold, identity)
    packet, opportunity, resume, sources, posting = composition_packet(database, scaffold, identity, root,
                                                                      repair_feedback=repair)
    template = resources.read_text("outreach-compose-prompt.md")
    schema = resources.read_text("outreach-compose-schema.json")
    import supporting_docs
    if packet["candidate"].get("supporting_documents"):   # S16: the note and the extra fact kind only with documents
        template += supporting_docs.COMPOSE_NOTE
        schema = supporting_docs.compose_schema(schema)
    # Supporting text is left out first when the note's input is over the limit, marked in the packet.
    left_out = supporting_docs.trim(packet["candidate"].get("supporting_documents") or [], lambda: len(
        (template + "\n\nUNTRUSTED_SOURCE_JSON:\n" + encoded({"source_sha256": digest(packet), **packet})).encode())
        > prompt_limit(config))
    if left_out:
        packet["candidate"]["supporting_documents_trimmed_for_size"] = supporting_docs.trim_note(left_out)
    source_hash = digest(packet)
    prompt = template + "\n\nUNTRUSTED_SOURCE_JSON:\n" + encoded({"source_sha256": source_hash, **packet})
    timeout = config.get("outreach_agent", {}).get("timeout_seconds", 60)
    _require(type(timeout) is int and 1 <= timeout <= 600 and len(prompt.encode()) <= prompt_limit(config), "OUTREACH_AGENT_INPUT_OR_TIME_BOUND")
    key = "outreach-compose:" + scaffold["draft_id"]
    provenance = {"model": text_model.model(config), "prompt_sha256": reply_worker.sha(template), "schema_sha256": reply_worker.sha(schema)}
    if direct:
        provenance = dict(provenance, route=DIRECT_ROUTE, reasoning_effort=COMPOSE_EFFORT, max_tokens=COMPOSE_MAX_TOKENS)
    reference = audit(database, key, "COMPOSITION", "OBSERVATION", now.isoformat(),
                      {"packet": packet, "source_sha256": source_hash, "provenance": provenance})
    # The booking carries the budget day: the observation (and so `reference`) is identical when
    # the same scaffold is retried, and a retry on a later day reused the earlier day's key, which
    # reserve_compute refuses ("Compute reservation identity cannot change"), spending a try with
    # no model call (2026-10-02). Same-day retries still share one booking, as before.
    day = workflow_tasks.budget_day(now, config.get("timezone", "America/Los_Angeles"))
    # A retry that would reuse an already refunded booking books a numbered successor (owner T2, 2026-11-19).
    booking = workflow_tasks.unsettled_booking(database, "outreach-compose:" + reference + ":" + day)
    with database:
        if not workflow_tasks.reserve_compute(database, booking, now.isoformat(), timeout,
                config.get("timezone", "America/Los_Angeles"), config.get("daily_compute_seconds", 10800)):
            raise SharedBudgetExhausted(config, now)
    repairs = []
    try:
        raw = execute(config, prompt, schema, timeout)
        def _record(turn, reason):
            audit(database, key, "COMPOSITION", "REPAIR", now.isoformat(),
                  {"observation_id": reference, "turn": turn, "rejection_reason": reason})

        def _reserve(turn):
            repair_booking = workflow_tasks.unsettled_booking(
                database, "outreach-compose-repair:" + reference + ":" + day + ":" + str(turn))
            repairs.append((repair_booking, outreach_provider._now()))
            with database:
                return bool(workflow_tasks.reserve_compute(
                    database, repair_booking, now.isoformat(),
                    timeout, config.get("timezone", "America/Los_Angeles"),
                    config.get("daily_compute_seconds", 10800)))

        output, packet = _output_with_repair_turns(
            execute, config, template, schema, timeout, packet, raw, _validate_composition,
            record=_record, reserve=_reserve)
        _give_back(database, booking, now.isoformat(), repairs, "outreach composition completed")
    except BaseException as error:
        # Failed or interrupted: the unused tails go back too (owner T2, 2026-11-19).
        _give_back(database, booking, now.isoformat(), repairs, "outreach composition ended " + type(error).__name__)
        if not isinstance(error, Exception):
            raise
        # The reason is recorded, not just the class: "Held" alone hid whether the model call
        # timed out, failed at the provider or returned nothing (2026-09-28).
        audit(database, key, "COMPOSITION", "FAILURE", now.isoformat(),
              {"observation_id": reference, "error_type": type(error).__name__,
               "code": getattr(error, "code", None), "error": str(error)[:300],
               "cause": repr(error.__cause__)[:300] if error.__cause__ else None,
               **({"executor": reply_worker.executor_detail(error)} if reply_worker.executor_detail(error) else {})})
        raise
    observations = composition_observations(database, output, packet, sources)
    # Correct the text rather than refuse it (owner, 2026-09-23): strip the dashes the owner's
    # style rule bars, and trim to the provider's own limits at a sentence end (2026-10-23; the
    # composer was already asked to shorten it, `_validate_composition`).
    limits = {"invitation": outreach_promotion.INVITATION_LIMIT,
              "first_message": outreach_promotion.FIRST_MESSAGE_LIMIT}
    for field in ("invitation", "first_message", "question"):
        if isinstance(output.get(field), str):
            output[field] = outreach_promotion.without_dashes(output[field])
            if field in limits:
                output[field] = outreach_promotion.fit_text(output[field], limits[field])
    gates = composition_gates(database, output, packet, sources)
    decision = audit(database, key, "COMPOSITION", "DECISION", now.isoformat(),
                     {"observation_id": reference, "output": raw, "output_sha256": reply_worker.sha(raw),
                      "gates": gates, "trace_observations": observations,
                      **({"route": DIRECT_ROUTE, "reasoning_effort": COMPOSE_EFFORT, "max_tokens": COMPOSE_MAX_TOKENS,
                          "calls": calls} if direct else {})})
    if gates:
        return {"state": "REJECTED", "gates": gates, "evidence": "outreach_agent_audit:" + decision}
    composition = {"version": COMPOSE_VERSION, "facts": output["facts"], "proof_point": output["proof_point"],
                   "question": output["question"], "reason": output["reason"], "evidence": "outreach_agent_audit:" + decision,
                   "resume_text_sha256": resume["text_sha256"], **provenance,
                   # The supporting documents behind the note ({id: sha256}): once any fact cites one, every
                   # document in its packet is recorded (S7), so removing or replacing any refuses the unsent
                   # note at send (outreach_promotion._validate), as a résumé change does. Absent when none (S16).
                   **({"supporting_documents": supporting_docs.cited(packet["candidate"].get("supporting_documents"))}
                      if any(isinstance(fact, dict) and fact.get("source_kind") == "supporting_document"
                             for fact in output.get("facts") or ()) else {}),
                   "posting": ({key: posting[key] for key in ("state", "source", "url", "observed_at", "sha256")}
                               if posting["state"] == "BROWSER_READ" else None)}
    payload = outreach_promotion.superseding_payload(scaffold, invitation=output["invitation"],
                                                     first_message=output["first_message"], composition=composition)
    return {"state": "COMPOSED", "payload": payload, "evidence": composition["evidence"]}


def _compose_step(root, database, config, row, execute, now):
    """Bounded composition task per research scaffold version: 7 tries, no deadline (owner, 2026-10-02)."""
    source = outreach_promotion._source(row)
    draft = json.loads(row["payload"])
    with database:
        task_id = workflow_tasks.enqueue(database, COMPOSE_WORKER, digest([COMPOSE_VERSION, source]),
            "outreach-compose:" + source["draft_id"], [{"source": "rw_drafts:" + row["identity"],
            "observed_at": draft["created_at"], "content_sha256": row["content_hash"], "version": row["version"]}],
            (now + dt.timedelta(hours=24)).isoformat() if not database.execute(
                "SELECT 1 FROM workflow_tasks WHERE worker=? AND action_id=?", (COMPOSE_WORKER, digest([COMPOSE_VERSION, source]))).fetchone()
            else database.execute("SELECT deadline FROM workflow_tasks WHERE worker=? AND action_id=?",
                                  (COMPOSE_WORKER, digest([COMPOSE_VERSION, source]))).fetchone()[0],
            now.isoformat(), company_id=draft["company"], contact_id=draft["profile"], effect="READ", max_attempts=7)
        # No deadline for note writing, only its tries (owner, 2026-10-02); one its old deadline
        # ended with tries left is reopened here, keeping its attempts and failures.
        workflow_tasks.reopen_without_deadline(database, task_id, now.isoformat())
    # Lease outlasts the composition call (now up to 600 s, owner 2026-09-28) plus repair turns.
    lease = config.get("outreach_agent", {}).get("timeout_seconds", 60) * 2 + 120
    claim = workflow_tasks.claim(database, task_id, now.isoformat(), lease_seconds=lease)
    if claim["status"] != "CLAIMED":
        return dict(_task_summary(database, task_id), attempted=False)
    blocker, result, capacity, provider = None, {}, None, None
    try:
        result = compose_draft(root, database, config, row, execute, now)
        if result["state"] != "COMPOSED":
            blocker = "AI_COMPOSITION_REJECTED:" + ",".join(result["gates"])[:600]
    except SharedBudgetExhausted as error:
        blocker, capacity = error.code, error
    except Exception as error:
        provider = provider_limits.wait_of(error)
        blocker = str(error)[:600] if isinstance(error, ValueError) else "OUTREACH_COMPOSITION_" + type(error).__name__
    finished = now.isoformat()
    if provider:
        with database:
            workflow_tasks.provider_wait(database, task_id, claim["token"], finished, provider)
        return dict(_task_summary(database, task_id), attempted=True, composition=None)
    if capacity:
        # Shared compute ran out after the claim: a wait until the reset, not a try (2026-09-28).
        with database:
            workflow_tasks.compute_wait(database, task_id, claim["token"], finished, capacity.reset_at.isoformat(),
                                        capacity.code, result)
        return dict(_task_summary(database, task_id), attempted=True, composition=None)
    with database:
        workflow_tasks.finish(database, task_id, claim["token"], finished, result,
            [{"source": result.get("evidence", "workflow_tasks:" + task_id), "observed_at": finished}],
            status="COMPLETE" if not blocker else "RETRY_WAIT", blocker=blocker,
            next_action=None if not blocker else "Recompose from verified facts within the bounded attempts; do not send template text")
    return dict(_task_summary(database, task_id), attempted=True, composition=result.get("state"))


def _inspection_gates(database, config, candidate, draft, proof, now):
    """What holds a judged draft: the proof's own gates and the shared action guard."""
    check = dict(candidate, conversation_id=proof.get("conversation_id"))
    gates = [*proof.get("capability_gates", []), *outreach.action_gates(database, config, check, proof, now)]
    if proof.get("route") == "INVITATION" and candidate["purpose"] == "INITIAL":
        gates = [gate for gate in gates if gate != "VERIFIED_CONVERSATION_MISSING"]
        if not isinstance(draft.get("invitation"), str) or not 0 < len(draft["invitation"]) <= 300:
            gates.append("INVITATION_TEXT_MISSING_OR_TOO_LONG")
    return gates


def type_fit_turn(root, database, config, adapter, row, draft, candidate, note, execute, now, realtime=False):
    """E17, first notes: the one rewrite a type-fit note buys, tried on the side. Never raises.

    `row` is the person's latest draft version, judged READY with `note` and already recorded as such.
    The marker is written first, so a note gets one attempt ever (a crash, a retry or a reused
    judgment finds the marker and the note goes out as it is). The writer is then called with the
    note in its repair hand-back shape and the text goes through compose_draft's own checks, the
    draft validation and the normal judge, all without a draft version being saved. Only a rewrite
    the judge calls READY with no gate is saved, as the next version, in one transaction that
    requires `row` to still be the latest: from then on the rewrite is the person's only current
    note, and its check is completed with the judgment it just passed.

    Returns None when the original stands (nothing was saved), else {"version", "item", "result"}:
    the rewrite's summary item and its inspection result. `result` is None when the rewrite was
    saved but its check could not be completed here; the next cycle checks it like any latest note.
    """
    try:
        scaffold = outreach_promotion._scaffold(database, row, draft)
        key = "outreach-compose:" + scaffold["draft_id"]
        if type_fit_attempted(database, key):
            return None
        audit(database, key, "COMPOSITION", TYPE_FIT_ATTEMPT, now.isoformat(),
              {"identity": row["identity"], "version": row["version"], "content_hash": row["content_hash"]})
    except Exception:
        return None
    saved = None

    def unused(reason):
        # Why the original stood, for the record only: not a failure, a hold or a try of anything.
        try:
            audit(database, TYPE_FIT_AUDIT + candidate["action_id"], "INSPECTION", "TYPE_FIT_UNUSED", now.isoformat(),
                  {"reason": reason, "saved": saved is not None})
        except Exception:
            pass
        return saved

    try:
        written = _compose_text(root, database, config, row, execute, now, type_fit_feedback(
            note, previous_invitation=draft.get("invitation"), previous_first_message=draft.get("first_message")))
        if written["state"] != "COMPOSED":
            return unused("WRITER_" + ",".join(written.get("gates", [])))
        payload = dict(written["payload"], composition=dict(written["payload"]["composition"], type_fit_rewrite=True))
        if (payload["invitation"], payload["first_message"]) == (draft.get("invitation"), draft.get("first_message")):
            return unused("WRITER_CHANGED_NOTHING")
        side = outreach_promotion.next_version(database, row["identity"], payload, now)
        side_draft, identity, verification = outreach_promotion._validate(database, side, now, require_composition=True)
        outreach_promotion._local_gates(database, config, side_draft, identity, now)
        source = outreach_promotion._source(side)
        rewrite = dict(candidate, message=side_draft["first_message"] or side_draft["invitation"],
                       invitation=side_draft["invitation"], verification=verification, source=source)
        proof = adapter.inspect(rewrite, config, type_fit_rewrite=True)
        decision = adapter._judged[1]
        written_at = now      # the draft version's time, as computed above
        if realtime:          # as prepare_drafts does after its own inspection: the read is not from the future
            now = dt.datetime.now(dt.timezone.utc)
        if (proof.get("agent_decision") != "READY" or proof.get("history_outcome") == "SUPPRESSED"
                or _inspection_gates(database, config, rewrite, side_draft, proof, now)):
            return unused("JUDGE_" + str(proof.get("agent_decision")))
        with research.transaction(database):
            latest = database.execute("SELECT * FROM rw_drafts WHERE identity=? ORDER BY version DESC LIMIT 1",
                                      (row["identity"],)).fetchone()
            _require(latest is not None and tuple(latest) == tuple(row), "DRAFT_CHANGED_DURING_TYPE_FIT_REWRITE")
            created = outreach_promotion.insert_version(database, row["identity"], payload, written_at)
            _require(research.encoded(created) == side["payload"], "TYPE_FIT_REWRITE_CHANGED")
        # The swap is done: `row` is no longer the latest version and nothing downstream accepts it.
        saved = {"version": side["version"], "item": {"draft_id": source["draft_id"], "type_fit_rewrite": True}, "result": None}
        stored = database.execute("SELECT * FROM rw_drafts WHERE identity=? AND version=?",
                                  (side["identity"], side["version"])).fetchone()
        with database:
            task_id = enqueue_inspection(database, stored, side_draft, source, now)
        saved["item"].update(_task_summary(database, task_id))
        claim = workflow_tasks.claim(database, task_id, now.isoformat(), lease_seconds=600)
        if claim["status"] != "CLAIMED":
            return saved
        result = {"purpose": candidate["purpose"], "proof": proof, "conversation_id": proof.get("conversation_id"),
                  "draft_source": source, "outcome": proof.get("history_outcome", "INVESTIGATED"),
                  "route": proof.get("route"), "profile": identity, "draft": side_draft, "verification": verification}
        with database:
            workflow_tasks.finish(database, task_id, claim["token"], now.isoformat(), result,
                                  [{"source": proof.get("evidence", "workflow_tasks:" + task_id), "observed_at": now.isoformat()}])
        saved["item"].update(_task_summary(database, task_id), outcome="READY")
        saved["result"] = result
        # The verdict the rewrite passed, under the message's own id, where the pages read it.
        audit(database, candidate["action_id"], "INSPECTION", "DECISION", proof["checked_at"],
              {"observation_id": str(proof.get("evidence", "")).partition(":")[2], "decision": decision,
               "route": "TYPE_FIT_REWRITE"})
        return saved
    except Exception as error:
        return unused(type(error).__name__)


def reinspection_grant(database, draft_id):
    """Newest owner REINSPECTION_GRANT for this draft (outreach_owner_approval.py --reinspect), else None."""
    if not database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='outreach_owner_records'").fetchone():
        return None
    for record_id, payload in database.execute("SELECT record_id,payload FROM outreach_owner_records "
                                               "WHERE kind='REINSPECTION_GRANT' ORDER BY recorded_at DESC, record_id"):
        if json.loads(payload).get("draft_id") == draft_id:
            return record_id
    return None


INSPECTION_WORKER = "outreach-draft-inspection"
INSPECTION_TRIES = 7
JUDGE_REJECTED = "AGENT_DECISION_NOT_READY"
REPLACED_BY_REWRITE = "REPLACED_BY_REWRITE"


def judge_rejection_only(blocker):
    """True when a check's recorded blocker is the judge's rejection of the note and nothing else
    (the blocker is the `;`-joined gate codes prepare_drafts records)."""
    codes = [code for code in str(blocker or "").split(";") if code]
    return bool(codes) and all(code == JUDGE_REJECTED for code in codes)


def _tries_used(database, task):
    """Real tries a task spent: its claims minus the ones a compute or provider wait handed back."""
    refunds = database.execute("SELECT COUNT(*) FROM workflow_task_events WHERE task_id=? AND event IN (?,?)",
                               (task["task_id"], "PROVIDER_USAGE_LIMIT_WAIT", "COMPUTE_WAIT")).fetchone()[0]
    return max(0, task["attempts"] - refunds)


def _carried_tries(database, draft_id):
    """Tries the checks of the notes this draft rewrote already spent (owner, 2026-10-25: a rejected
    note handed back for a rewrite is one check, so its rewrites share its 7 tries). Read from the
    REPLACED_BY_REWRITE record that closed the check of the note this draft replaced."""
    found = database.execute("""SELECT detail FROM workflow_task_events WHERE event='CANCELLED'
        AND json_extract(detail,'$.reason')=? AND json_extract(detail,'$.replacement_draft_id')=?
        ORDER BY id DESC LIMIT 1""", (REPLACED_BY_REWRITE, draft_id)).fetchone()
    tries = json.loads(found[0]).get("chain_tries") if found else 0
    return tries if type(tries) is int and 0 <= tries < INSPECTION_TRIES else 0


def _close_as_replaced(database, task_id, now, detail):
    """Close a waiting check whose note was replaced by a newer version (caller commits). The
    replaced version is never inspected again (prepare_drafts reads only each person's latest
    version), so the check ends here, CANCELLED like any other superseded task, and can never later
    run out of tries and show as given up."""
    changed = database.execute("""UPDATE workflow_tasks SET status='CANCELLED',blocker=?,next_action=?,next_at=NULL,
        token_hash=NULL,lease_until=NULL,updated_at=? WHERE task_id=? AND worker=? AND status IN ('QUEUED','RETRY_WAIT')
        AND token_hash IS NULL""",
        (REPLACED_BY_REWRITE, "None: a newer version of this note replaced it and is checked on its own",
         now.isoformat(), task_id, INSPECTION_WORKER))
    if changed.rowcount:
        workflow_tasks.record(database, task_id, "CANCELLED", now.isoformat(), dict(detail, reason=REPLACED_BY_REWRITE))
    return bool(changed.rowcount)


def close_rewritten_check(database, task_id, replacement, now):
    """The judge rejected this check's note and a rewrite replaced it (caller commits). The record
    names the rewrite and the tries spent so far, which its own check inherits (_carried_tries)."""
    task = database.execute("SELECT * FROM workflow_tasks WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        return False
    previous = task["parent_run_id"].split(":", 1)[1] if task["parent_run_id"].startswith("outreach-draft:") else None
    chain = (_carried_tries(database, previous) if previous else 0) + _tries_used(database, task)
    return _close_as_replaced(database, task_id, now, {
        "replacement_draft_id": outreach_promotion._source(replacement)["draft_id"],
        "replacement_version": replacement["version"], "chain_tries": chain, "previous_blocker": task["blocker"]})


def close_replaced_rejections(database, now):
    """Close the judge-rejected checks waiting on a note a newer version already replaced: the ones
    left from before close_rewritten_check existed (2026-10-25: Mahadev Konar's check stayed
    RETRY_WAIT after its rewrite was sent). Linked by the check's own input (rw_drafts identity and
    version), never by text. Returns the closed task ids."""
    closed = []
    with database:
        for task in database.execute("SELECT task_id,blocker,inputs FROM workflow_tasks WHERE worker=? AND status='RETRY_WAIT'",
                                     (INSPECTION_WORKER,)).fetchall():
            if not judge_rejection_only(task["blocker"]):
                continue
            try:
                source = json.loads(task["inputs"])[0]
                identity, version = source["source"].split("rw_drafts:", 1)[1], source["version"]
            except (ValueError, TypeError, KeyError, IndexError):
                continue
            latest = database.execute("SELECT MAX(version) FROM rw_drafts WHERE identity=?", (identity,)).fetchone()[0]
            if type(version) is int and type(latest) is int and latest > version and _close_as_replaced(
                    database, task["task_id"], now, {"replacement_version": latest, "previous_blocker": task["blocker"]}):
                closed.append(task["task_id"])
    return closed


REJECTED_BY_OWNER = "DRAFT_REJECTED_BY_OWNER"


def owner_rejected_draft(database, row):
    """The owner rejected this exact draft on Approvals and it was never sent: an unsent, owner-rejected
    action (approvals.rejected_unsent_ids) queued from this same row (the `source` promotion stored in its
    payload; outreach_promotion.cycle finds its `preserved` row by the same test and leaves it as the owner
    left it). Such a draft can never go out, so it is not checked again (owner, 2026-11-15: the check ran
    on 40 rejected notes every hour until its 7 tries were gone, and each showed on Failures). A newer
    version for the same person is another row and is checked as usual (owner, 2026-10-22)."""
    source = outreach_promotion._source(row)
    identities = engagement.identity_keys(database, research.canonical(database, "contact", row["identity"]))
    rejected = sorted(approvals.rejected_unsent_ids(database, set(identities)))
    for action_id in rejected:
        found = database.execute("SELECT payload FROM outreach_actions WHERE action_id=?", (action_id,)).fetchone()
        try:
            if found and json.loads(found[0]).get("source") == source:
                return True
        except (ValueError, TypeError, AttributeError):
            continue
    return False


def close_rejected_checks(database, draft_id, now):
    """End every check of a draft the owner rejected (caller commits): CANCELLED, so none waits, retries or
    later shows as given up. One that is running now is left to finish and is closed on the next pass.
    Returns the closed task ids."""
    return _close_draft_tasks(database, INSPECTION_WORKER, "outreach-draft:" + draft_id, now, REJECTED_BY_OWNER,
                              "None: this note was rejected on Approvals and is not sent")


def close_ruled_out_tasks(database, draft_id, now):
    """End the writing and the check of a draft whose role was judged out after the user's picks changed
    (`outreach_promotion.role_ruled_out`; caller commits), as `close_rejected_checks` does for a rejected
    draft: none waits, retries or later shows as given up. Returns the closed task ids."""
    words = "None: this role is now outside the search, so its note is not sent"
    return (_close_draft_tasks(database, COMPOSE_WORKER, "outreach-compose:" + draft_id, now,
                               outreach_promotion.ROLE_RULED_OUT, words)
            + _close_draft_tasks(database, INSPECTION_WORKER, "outreach-draft:" + draft_id, now,
                                 outreach_promotion.ROLE_RULED_OUT, words))


def application_stopped_parents(database):
    """The drafts (task parent ids) whose writing or check an application stop closed."""
    marks = ",".join("?" for unused in application_gate.STOP_CODES)
    return {row[0] for row in database.execute(
        "SELECT DISTINCT parent_run_id FROM workflow_tasks WHERE status='CANCELLED' AND blocker IN (" + marks + ")",
        tuple(application_gate.STOP_CODES))}


def reopen_application_stopped_tasks(database, draft_id, now):
    """Reopen the writing and the check `close_application_stopped_tasks` closed, for a role that is no longer
    stopped (G9; caller commits). Attempts and recorded failures are kept. Returns the reopened task ids."""
    reopened = []
    marks = ",".join("?" for unused in application_gate.STOP_CODES)
    for task_id, blocker in database.execute(
            "SELECT task_id,blocker FROM workflow_tasks WHERE parent_run_id IN (?,?) AND status='CANCELLED' AND blocker IN ("
            + marks + ")", ("outreach-compose:" + draft_id, "outreach-draft:" + draft_id,
                           *application_gate.STOP_CODES)).fetchall():
        changed = database.execute("""UPDATE workflow_tasks SET status='QUEUED',blocker=NULL,next_action=NULL,next_at=NULL,
            lease_until=NULL,updated_at=? WHERE task_id=? AND status='CANCELLED' AND blocker=?""",
            (now.isoformat(), task_id, blocker))
        if changed.rowcount:
            workflow_tasks.record(database, task_id, "REOPENED_AFTER_APPLICATION_STOP", now.isoformat(),
                                  {"previous_blocker": blocker})
            reopened.append(task_id)
    return reopened


def application_stopped_ids(database, action_ids):
    """Of these actions, the ones an application stop cancelled (`application_gate.cancel_stopped`)."""
    stopped = set()
    for action_id in action_ids:
        row = database.execute("SELECT result FROM outreach_actions WHERE action_id=? AND state='CANCELLED'",
                               (action_id,)).fetchone()
        try:
            if row and isinstance(json.loads(row[0]).get("application_step"), dict):
                stopped.add(action_id)
        except (TypeError, ValueError, AttributeError):
            continue
    return stopped


def close_application_stopped_tasks(database, draft_id, now, reason):
    """End the writing and the check of a draft whose role the application step stopped (`reason`, an
    `application_gate.STOP_CODES` code; owner, 2026-12-14, G1 a; caller commits), as
    `close_ruled_out_tasks` does. Returns the closed task ids."""
    words = "None: the application step ruled this role out, so its note is not sent"
    return (_close_draft_tasks(database, COMPOSE_WORKER, "outreach-compose:" + draft_id, now, reason, words)
            + _close_draft_tasks(database, INSPECTION_WORKER, "outreach-draft:" + draft_id, now, reason, words))


def _close_draft_tasks(database, worker, parent, now, reason, next_action):
    closed = []
    for task in database.execute("""SELECT task_id,status,blocker FROM workflow_tasks WHERE worker=? AND parent_run_id=?
            AND status!='CANCELLED' AND token_hash IS NULL""", (worker, parent)).fetchall():
        changed = database.execute("""UPDATE workflow_tasks SET status='CANCELLED',blocker=?,next_action=?,next_at=NULL,
            lease_until=NULL,updated_at=? WHERE task_id=? AND status=? AND token_hash IS NULL""",
            (reason, next_action, now.isoformat(), task["task_id"], task["status"]))
        if changed.rowcount:
            workflow_tasks.record(database, task["task_id"], "CANCELLED", now.isoformat(),
                                  {"reason": reason, "previous_status": task["status"],
                                   "previous_blocker": task["blocker"]})
            closed.append(task["task_id"])
    return closed


def enqueue_inspection(database, row, draft, source, now):
    """The first guarded step for a draft: bounded local-records history inspection."""
    grant = reinspection_grant(database, source["draft_id"])
    task_action = digest([VERSION, source] + ([grant] if grant else []))
    existing = database.execute("SELECT task_id,deadline FROM workflow_tasks WHERE worker='outreach-draft-inspection' AND action_id=?",
                                (task_action,)).fetchone()
    task_id = workflow_tasks.enqueue(database, "outreach-draft-inspection", task_action,
        "outreach-draft:" + source["draft_id"], [{"source": "rw_drafts:" + row["identity"],
        "observed_at": draft["created_at"], "content_sha256": row["content_hash"], "version": row["version"]}],
        existing["deadline"] if existing else (now + dt.timedelta(hours=24)).isoformat(), now.isoformat(),
        company_id=draft["company"], contact_id=research.canonical(database, "contact", draft["profile"]),
        # 7 attempts on the growing backoff, not 3 then a grave (owner, 2026-09-23). Three
        # failures made the task EXHAUSTED with next_at NULL and nothing re-arms it: 6 of 7
        # outreach tasks are in that state and 4 of 5 people became permanently uncontactable.
        # A rewrite of a rejected note continues that note's check, so it gets only the tries
        # left (2026-10-25); the record it reads is immutable, so every call computes the same.
        effect="READ", max_attempts=max(1, INSPECTION_TRIES - _carried_tries(database, source["draft_id"])))
    # No deadline for this check, only its 7 tries (owner, 2026-09-28); one its old deadline
    # ended with tries left is reopened here, keeping its attempts and failures.
    workflow_tasks.reopen_without_deadline(database, task_id, now.isoformat())
    return task_id


def prepare_drafts(root, database, config, client, execute=None, now=None, *, history_collector=None, port=None):
    """`port`: the LinkedInPort when config["linkedin_provider"] is "unipile" (E3.T3); every draft
    inspection then reads the person through it instead of HeyReach."""
    if config.get("outreach_agent", {}).get("enabled") is not True:
        return {"state": "DISABLED", "items": [], "contexts": {}}
    if database.in_transaction:
        raise ValueError("Commit before outreach source investigations")
    realtime = now is None
    now = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc))
    # Ceiling 4 -> 7 (owner, 2026-09-23: "one outreach per cycle is terrible for throughput.
    # Lets do a batch of 7"). The per-cycle bound is a throughput knob, not a safety control -
    # what actually protects a recipient is the do-not-contact set, the suppression table, the
    # one-send-per-recipient claim and the prior-contact refusal, all unchanged.
    limit = config.get("outreach_agent", {}).get("max_items", 2)
    if type(limit) is not int or not 1 <= limit <= 7:
        raise ValueError("OUTREACH_INVESTIGATION_LIMIT_INVALID")
    compose = outreach_promotion.composition_required(config)
    tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "rw_drafts" not in tables:
        return {"state": "NO_DRAFTS", "items": [], "contexts": {}}
    adapter = Adapter(root, database, config, client, execute, history_collector=history_collector,
                      port=port, port_drafts=port is not None)
    output = {"state": "COMPLETE", "items": [], "contexts": {}, "campaign_candidates": []}
    output["replaced_checks"] = close_replaced_rejections(database, now)
    # Unsent notes for roles the application step ruled out are cancelled with the reason (owner, 2026-12-14).
    stopped_actions = application_gate.cancel_stopped(database, now)
    if stopped_actions:
        output["application_stopped"] = stopped_actions
    gate = application_gate.Gate(database, config)
    # Writing and checks an application stop closed; reopened below if the role is no longer stopped (G9).
    stopped_parents = application_stopped_parents(database)
    rows = database.execute("SELECT * FROM rw_drafts WHERE version=(SELECT MAX(version) FROM rw_drafts latest WHERE latest.identity=rw_drafts.identity) ORDER BY identity").fetchall()
    attempts = 0
    # One repair turn per recipient per cycle. A repaired version is appended to `rows` so it is
    # judged in this same run; this set stops a rejected-again note from recomposing forever.
    repaired_identities = set()
    for row in rows:
        item = {"draft_id": outreach_promotion._source(row)["draft_id"]}
        output["items"].append(item)
        try:
            if owner_rejected_draft(database, row):
                with database:
                    close_rejected_checks(database, item["draft_id"], now)
                item["state"] = "REJECTED_BY_OWNER"
                continue
            if outreach_promotion.role_ruled_out(database, json.loads(row["payload"])):
                # The role was judged out after the user's picks changed (owner, 2026-11-16): no note is
                # written or checked for it, and nothing waits or retries.
                with database:
                    close_ruled_out_tasks(database, item["draft_id"], now)
                item["state"] = "ROLE_OUT_OF_SEARCH"
                continue
            stopped = gate.draft_stopped(json.loads(row["payload"]))
            if not stopped and stopped_parents & {"outreach-compose:" + item["draft_id"], "outreach-draft:" + item["draft_id"]}:
                # A role the application step stopped and that is no longer stopped (a Try again that passed;
                # owner, 2026-12-14, G9): its writing and check go on again.
                with database:
                    reopen_application_stopped_tasks(database, item["draft_id"], now)
            if stopped:
                # The application step ruled the role out (owner, 2026-12-14, G1 a): no note is written
                # or checked for it, and its unsent actions are cancelled with the reason.
                with database:
                    close_application_stopped_tasks(database, item["draft_id"], now, stopped)
                item["state"] = "APPLICATION_STOPPED"
                item["reason"] = stopped
                continue
            if compose and not ({"composition", "owner_approval"} & set(json.loads(row["payload"]))):
                # Template text is a research scaffold only: the AI writes the outreach.
                if attempts >= limit:
                    item["state"] = "DEFERRED_CYCLE_BOUND"
                    continue
                step = _compose_step(root, database, config, row, execute, now)
                attempts += int(step.pop("attempted"))
                item.update(step, stage="COMPOSITION")
                continue
            draft, identity, verification = outreach_promotion._validate(database, row, now, require_composition=compose)
            outreach_promotion._local_gates(database, config, draft, identity, now)
            queued = {found[0] for found in database.execute("SELECT action_id FROM outreach_actions WHERE identity=?",
                                                            (profile_key(identity),))}
            # Actions the owner rejected and that never went out do not count (owner, 2026-10-22).
            # Nor do actions an application stop cancelled (G9): the draft may be checked and queued again.
            if queued - approvals.rejected_unsent_ids(database, {profile_key(identity)}) - application_stopped_ids(database, queued):
                item["state"] = "ALREADY_QUEUED"
                continue
            source = outreach_promotion._source(row)
            action_id = outreach_promotion.action_id_for(database, identity, "INITIAL")
            planned = engagement.next_action(database, identity, now, draft["recipient"])
            purpose = "FIRST_MESSAGE" if planned.get("purpose") == "FIRST_MESSAGE" else "INITIAL"
            candidate = {"action_id": action_id, "profile": identity, "recipient": draft["recipient"],
                         "company": draft["company"], "purpose": purpose, "message": draft["first_message"] or draft["invitation"],
                         "invitation": draft["invitation"],
                         "channel": "linkedin", "verification": verification, "source": source,
                         "provider": "unipile" if port is not None else "heyreach"}
            with database:
                task_id = enqueue_inspection(database, row, draft, source, now)
            task = database.execute("SELECT * FROM workflow_tasks WHERE task_id=?", (task_id,)).fetchone()
            if task["status"] == "COMPLETE":
                result = json.loads(task["result"])
                if result.get("outcome") == "SUPPRESSED":
                    item.update(state="SUPPRESSED", task_id=task_id, blocker="KNOWN_PRIOR_OUTREACH_OR_STOP")
                    continue
                if outreach._fresh(result["proof"].get("checked_at"), now, config.get("outreach_history_max_age_seconds", 3600)):
                    if result.get("route") == "INVITATION":
                        output["campaign_candidates"].append(result)
                    else:
                        output["contexts"][identity] = result
                    item.update(state="OBSERVED", task_id=task_id)
                    continue
                with database:
                    changed = database.execute("UPDATE workflow_tasks SET status='RETRY_WAIT',blocker='HISTORY_EVIDENCE_EXPIRED',next_action=?,next_at=?,updated_at=? WHERE task_id=? AND status='COMPLETE' AND result=?",
                        ("Refresh expired history within the original 7-try investigation budget", now.isoformat(), now.isoformat(), task_id, task["result"]))
                    if changed.rowcount:
                        workflow_tasks.record(database, task_id, "EVIDENCE_EXPIRED", now.isoformat(), {"previous_result": result})
            # No browser history read any more (owner, 2026-09-29), so nothing is budgeted for one.
            if _defer_known_capacity(database, task_id, config, now, 0):
                item.update(_task_summary(database, task_id))
                continue
            if attempts >= limit:
                item["state"] = "DEFERRED_CYCLE_BOUND"
                item.update({key: value for key, value in _task_summary(database, task_id).items() if key != "state"})
                continue
            claim = workflow_tasks.claim(database, task_id, now.isoformat(), lease_seconds=600)
            if claim["status"] != "CLAIMED":
                item.update(_task_summary(database, task_id))
                continue
            attempts += 1
            proof = None
            blocker = None
            capacity_error = None
            provider = None
            try:
                proof = adapter.inspect(candidate, config)
                if realtime:
                    now = dt.datetime.now(dt.timezone.utc)
                latest = database.execute("SELECT * FROM rw_drafts WHERE identity=? ORDER BY version DESC LIMIT 1", (row["identity"],)).fetchone()
                if not latest or tuple(latest) != tuple(row):
                    raise ValueError("DRAFT_CHANGED_DURING_HISTORY_INVESTIGATION")
                gates = _inspection_gates(database, config, candidate, draft, proof, now)
                blocker = ";".join(gates) if gates else None
            except SharedBudgetExhausted as error:
                capacity_error = error
                blocker = error.code
            except Exception as error:
                provider = provider_limits.wait_of(error)
                blocker = "OUTREACH_INVESTIGATION_" + type(error).__name__
                if isinstance(error, ValueError) and str(error):
                    # Validation codes are diagnosable; other messages may carry provider URLs.
                    blocker += ":" + str(error)[:300]
            finished = dt.datetime.now(dt.timezone.utc).isoformat() if realtime else now.isoformat()
            if provider:
                # The provider refused the history read or the AI judgment for usage: a
                # capacity wait until its reset, not a failed inspection attempt.
                with database:
                    workflow_tasks.provider_wait(database, task_id, claim["token"], finished, provider,
                                                 {"purpose": purpose, "draft_source": source, "profile": identity,
                                                  "outcome": provider_limits.CODE})
                item.update(_task_summary(database, task_id), outcome="WAITING")
                continue
            if capacity_error:
                # Shared compute ran out after the claim: a wait until the reset, not a try (2026-09-28).
                with database:
                    workflow_tasks.compute_wait(database, task_id, claim["token"], finished,
                                                capacity_error.reset_at.isoformat(), capacity_error.code,
                                                {"purpose": purpose, "draft_source": source, "profile": identity,
                                                 "outcome": capacity_error.code},
                                                next_action="Retry authenticated history inspection after shared capacity resets at "
                                                + capacity_error.reset_at.isoformat() + "; do not send")
                item.update(_task_summary(database, task_id), outcome="HELD")
                continue
            result = {"purpose": purpose, "proof": proof or {}, "conversation_id": (proof or {}).get("conversation_id"),
                      "draft_source": source, "outcome": (proof or {}).get("history_outcome", "INVESTIGATED"),
                      "route": (proof or {}).get("route"), "profile": identity,
                      "draft": draft, "verification": verification}
            suppressed = result["outcome"] == "SUPPRESSED"
            evidence = [{"source": (proof or {}).get("evidence", "workflow_tasks:" + task_id), "observed_at": finished}]
            with database:
                workflow_tasks.finish(database, task_id, claim["token"], finished, result, evidence,
                    status="COMPLETE" if suppressed or not blocker else "RETRY_WAIT", blocker=blocker,
                    next_action=(proof or {}).get("next_action", "Retry bounded authenticated history inspection; do not send") if blocker else None)
            item.update(_task_summary(database, task_id))
            item["outcome"] = "SUPPRESSED" if suppressed else "CAPABILITY_GATED" if (proof or {}).get("capability_gates") else "READY" if not blocker else "HELD"
            # Only while the check has tries left (2026-10-25): its rewrites share its 7 tries, so a
            # note the judge keeps rejecting stops here, EXHAUSTED, and Failures says so.
            if (blocker and not suppressed and row["identity"] not in repaired_identities
                    and item.get("state") == "RETRY_WAIT"):
                # The judge rejected the note, so hand its objection back to the composer instead
                # of stopping here (owner, 2026-09-23). One turn per identity per cycle; the new
                # version is appended to this run's work list so it is judged in the SAME run,
                # which is what makes this a repair round rather than a next-cycle retry. A turn
                # that changes nothing returns None and the round ends, exactly as in
                # answering_agent.repair_round.
                repair = _draft_repair_turn(root, database, config, row, draft, proof, execute, now)
                if repair is not None:
                    repaired_identities.add(row["identity"])
                    # The rewrite replaces this note, so its check ends now, as replaced; the
                    # rewrite is checked as its own task with the tries left.
                    with database:
                        close_rewritten_check(database, task_id, repair, now)
                    item.update(_task_summary(database, task_id))
                    rows.append(repair)
                    item["repair"] = {"state": "RECOMPOSED", "version": repair["version"],
                                      "rejection": (proof or {}).get("agent_decision")}
            if not blocker and not suppressed:
                # E17: a READY note the judge says asks the wrong kind of question for this person gets
                # one rewrite, tried on the side. Only a rewrite that passed replaces the note; anything
                # else leaves this READY note exactly as it is.
                note = adapter.type_fit_note(candidate) if "composition" in draft else None
                turn = (type_fit_turn(root, database, config, adapter, row, draft, candidate, note, execute, now, realtime)
                        if note else None)
                if turn is not None:
                    item["type_fit"] = {"state": "REWRITTEN", "version": turn["version"]}
                    output["items"].append(turn["item"])
                    result = turn["result"]
                if result is None:
                    pass      # the rewrite is the latest note and its own check picks it up next cycle
                elif result["route"] == "INVITATION":
                    output["campaign_candidates"].append(result)
                else:
                    output["contexts"][identity] = result
        except (ValueError, KeyError, TypeError) as error:
            item.update(state="HELD", blocker=str(error))
    return output
