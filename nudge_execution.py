"""E21 execution: a silence review's NUDGE becomes a NUDGE outreach action sent through outreach.cycle.

Owner picks 2026-12-28 (docs/product/design/E21-conversation-nudges.md). The action goes into the
person's existing Unipile chat with the same claim, inspection, send judge, review hold, port send and
receipt read as a REPLY (reply_execution.Adapter), and the rule is read again at every step:
`binding_gates` at promotion, inspection and claim (outreach._nudge_gates), `no_longer_due` before any
read (outreach.cycle closes the row), and `final_gates` right before the one write (they wrote
meanwhile, a WAIT or END, an opt-out or a closure: nothing goes out). The judge's block about the
MESSAGE buys one rewrite by the reply AI (`repair_rejected`); a block about the SITUATION ends the
nudge (outreach.cycle). A sent nudge is recorded as an outbound_observed receipt with purpose NUDGE,
so `engagement.nudge_action` counts it and it becomes our latest message.
"""

import datetime as dt
import json

import engagement
import nudge_review
import outreach
import outreach_agent
import owner_seed
import reply_execution
import resources
from orchestrator import profile_key


ACTION_PREFIX = "nudge:"
UNASSOCIATED = "Unassociated existing conversation"   # reply_execution's company for a conversation with no job
JUDGE_CONTEXT_MESSAGES = nudge_review.CONTEXT_MESSAGES


def _plan(database, action, now):
    return engagement.nudge_action(database, action["profile"], now, action.get("recipient", ""))


def no_longer_due(database, action, now):
    """Why this queued nudge may no longer go by the rule (its silence ended, the review ended it, past
    its window, an opt-out or a closure), or None while it is still this silence's due nudge."""
    try:
        plan = _plan(database, action, now)
    except (ValueError, TypeError, KeyError):
        return "NUDGE_PLAN_UNREADABLE"
    if plan.get("silence_key") and plan["silence_key"] != action.get("nudge_silence_key"):
        return "NUDGE_SILENCE_CHANGED"
    if plan.get("our_message") and nudge_review.our_message(plan) != nudge_review.our_message(
            {"our_message": action.get("nudge_our_message") or {}}):
        return "NUDGE_SILENCE_CHANGED"      # we wrote again (a nudge or the owner's own message) since
    if plan.get("state") != "DUE":
        return plan.get("blocker") or "NUDGE_NOT_DUE"
    if plan.get("ordinal") != action.get("ordinal"):
        return "NUDGE_ORDINAL_CHANGED"
    return None


def binding_gates(database, config, action, now):
    """Is this nudge still the due nudge of the silence its review decided, in the same conversation?"""
    try:
        stale = no_longer_due(database, action, now)
        if stale:
            return [stale]
        plan = _plan(database, action, now)
        if plan.get("conversation_id") != action.get("conversation_id"):
            return ["NUDGE_CONVERSATION_MISMATCH"]
        decided = nudge_review.review(database, action.get("nudge_review_task_id"))
        if (not decided or decided["decision"] != nudge_review.NUDGE
                or decided["silence_key"] != action["nudge_silence_key"]
                or decided["our_message"] != nudge_review.our_message({"our_message": action["nudge_our_message"]})):
            return ["NUDGE_REVIEW_MISMATCH"]
        latest = nudge_review.latest_decision(database, action["nudge_silence_key"])
        if not latest or latest["task_id"] != decided["task_id"]:
            return ["NUDGE_REVIEW_SUPERSEDED"]
        if config.get("sender_id") != action.get("sender_id"):
            return ["NUDGE_ACCOUNT_MISMATCH"]
        if not nudge_review.managed(database, action["profile"], action.get("conversation_id")):
            return ["NUDGE_CONVERSATION_NOT_MANAGED"]
        return []
    except (ValueError, TypeError, KeyError, IndexError):
        return ["NUDGE_BINDING_INVALID"]


def final_gates(database, config, action, proof, now=None):
    """Everything that can still stop a nudge right before it is sent: the rule (binding_gates), the
    feature switch, a stop or exclusion of the person, and one nudge per silence."""
    now = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc))
    try:
        slot = outreach.nudge_slot(action)
        identity = profile_key(action["profile"])
    except (ValueError, TypeError, KeyError):
        return ["NUDGE_BINDING_INVALID"]
    gates = list(binding_gates(database, config, action, now))
    if not nudge_review.enabled(config):
        gates.append("NUDGE_EXECUTION_NOT_ENABLED")
    if config.get("outreach_actions_enabled") is not True or config.get("outreach_mode") != "guarded":
        gates.append("ACTION_PATH_NOT_ENABLED")
    allowed = config.get("outreach_allowed_purposes")
    if not isinstance(allowed, list) or "NUDGE" not in allowed:
        gates.append("OUTREACH_PURPOSE_NOT_ALLOWED")
    stop = engagement.stop_state(database, identity)
    if stop != "REPLY_REQUIRES_CONTEXT":
        gates.append(stop or "NO_MESSAGE_FROM_CONTACT")
    if engagement.opted_out(database, identity):
        gates.append("OPTED_OUT")
    identities = engagement.identity_keys(database, identity)
    names = outreach.recipient_names(database, identities, extra=(action.get("recipient"), (proof or {}).get("recipient_name")))
    if (names & (owner_seed.excluded_names() | owner_seed.no_automatic_names())
            or set(identities) & owner_seed.no_automatic_profiles()):
        gates.append("EXCLUDED_CONTACT")
    lookup = outreach.suppression_keys(database, identities, action.get("recipient"), names=names)
    if database.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='suppressions'").fetchone():
        if any(not outreach._reply_suppression_allowed(row[0]) for row in database.execute(
                "SELECT reason FROM suppressions WHERE identity IN (" + ",".join("?" for unused in lookup) + ")", tuple(lookup))):
            gates.append("SUPPRESSED_CONTACT")
    if database.execute("SELECT 1 FROM outreach_actions WHERE slot=? AND action_id<>?", (slot, action["action_id"])).fetchone():
        gates.append("NUDGE_SLOT_ALREADY_RESERVED")
    return sorted(set(gates))


def _company(database, identity):
    """The company of the person's latest outreach action of ours, else reply_execution's wording."""
    identities = engagement.identity_keys(database, identity)
    row = database.execute("SELECT json_extract(payload,'$.company') FROM outreach_actions WHERE identity IN (%s) "
                           "AND json_extract(payload,'$.company') IS NOT NULL ORDER BY rowid DESC LIMIT 1"
                           % ",".join("?" * len(identities)), identities).fetchone()
    return row[0] if row and isinstance(row[0], str) and row[0].strip() else UNASSOCIATED


def build_action(database, config, decided, now):
    plan = engagement.nudge_action(database, decided["profile"], now)
    if plan.get("state") != "DUE" or plan.get("silence_key") != decided["silence_key"]:
        raise ValueError(plan.get("blocker") or "NUDGE_SILENCE_CHANGED")
    if nudge_review.our_message(plan) != decided["our_message"]:
        raise ValueError("NUDGE_SILENCE_CHANGED")
    if not nudge_review.managed(database, decided["profile"], plan.get("conversation_id")):
        raise ValueError("NUDGE_CONVERSATION_NOT_MANAGED")
    if not isinstance(plan.get("conversation_id"), str) or not plan["conversation_id"]:
        raise ValueError("NUDGE_CONVERSATION_UNKNOWN")
    profile = decided["profile"]
    return {"action_id": ACTION_PREFIX + decided["task_id"], "purpose": "NUDGE", "provider": engagement.UNIPILE,
            "channel": "linkedin", "profile": profile, "recipient": reply_execution._recipient(database, profile),
            "company": _company(database, profile), "sender_id": config.get("sender_id"),
            "conversation_id": plan["conversation_id"], "ordinal": plan["ordinal"],
            # No em or en dash goes out (owner, 2026-09-30), normalised as replies are.
            "message": reply_execution.without_dashes(decided["nudge_text"]), "subject": "",
            "nudge_silence_key": decided["silence_key"], "nudge_review_task_id": decided["task_id"],
            "nudge_inbound": plan["inbound"], "nudge_our_message": plan["our_message"],
            "verification": {"verified_at": decided["decided_at"], "content_sources": ["nudge_reviews:" + decided["task_id"]],
                             "identity_source": "engagement_events:" + json.dumps(
                                 [plan["inbound"]["source"], plan["inbound"]["source_id"]])}}


def promote(database, config, now=None):
    """Every NUDGE decision with no action yet becomes a queued NUDGE action (as reply_execution.promote
    does for a REPLY), after the rule is read again. Returns what happened to each."""
    if not nudge_review.enabled(config):
        return {"state": "DISABLED", "items": []}
    now = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc))
    outreach.initialize_actions(database)
    nudge_review.initialize(database)
    database.commit()
    items = []
    for (task_id,) in database.execute("""SELECT review.task_id FROM nudge_reviews review WHERE review.decision='NUDGE'
            AND NOT EXISTS (SELECT 1 FROM outreach_actions action WHERE action.action_id=?||review.task_id)
            ORDER BY review.decided_at DESC LIMIT 60""", (ACTION_PREFIX,)).fetchall():
        try:
            decided = nudge_review.review(database, task_id)
            with engagement.transaction(database):
                action = build_action(database, config, decided, now)
                gates = binding_gates(database, config, action, now)
                if gates:
                    raise ValueError(gates[0])
                item = outreach.enqueue_action(database, action)
            items.append({"task_id": task_id, **item})
        except (ValueError, TypeError, KeyError) as error:
            items.append({"task_id": task_id, "state": "HELD", "blocker": str(error)})
    return {"state": "PROCESSED", "items": items}


def judge_schema():
    """The shared outreach-decision-v1 schema plus `block_about` (MESSAGE or SITUATION for a BLOCKED
    decision, else null), as the follow-up send judge answers it. Built from the shared file, so the
    first-note judge's schema, validator and judgment-reuse key are untouched."""
    schema = json.loads(resources.read_text("outreach-agent-schema.json"))
    schema["required"] = list(schema["required"]) + ["block_about"]
    schema["properties"] = dict(schema["properties"], block_about={"type": ["string", "null"],
                                                                     "enum": ["MESSAGE", "SITUATION", None]})
    return json.dumps(schema, indent=2)


def _messages(observation, chat_id):
    reads = [read for read in observation.get("observations", [])
             if read.get("operation") == "messages" and read.get("chat_id") == chat_id]
    return reads


class Adapter(reply_execution.Adapter):
    """reply_execution.Adapter for a NUDGE too: the port read, the claim-bound port send and the receipt
    read are the REPLY's; the judge's context, the proof and the final checks are the nudge's own."""

    def _unipile_reply(self, action):
        return (action.get("purpose") in {"REPLY", "NUDGE"}) and action.get("provider") == engagement.UNIPILE

    def final_gates(self, config, action, proof):
        if action.get("purpose") != "NUDGE":
            return super().final_gates(config, action, proof)
        return final_gates(self.database, config, action, proof)

    def judge_assets(self, action):
        if action.get("purpose") != "NUDGE":
            return super().judge_assets(action)
        import followup_execution
        return (resources.read_text("outreach-agent-prompt.md"), judge_schema(),
                followup_execution._validate_judgment)

    def judgment_context(self, action, config, now):
        if action.get("purpose") != "NUDGE":
            return super().judgment_context(action, config, now)
        plan = _plan(self.database, action, now)
        return {"nudge_context": {
            "decision_time": now.isoformat(), "timezone": config.get("timezone", "America/Los_Angeles"),
            "rule": {"nudge_number": action["ordinal"], "nudges_already_sent_in_this_silence": plan.get("nudges_sent"),
                     "due_at": plan.get("due_at"), "their_latest_message_at": action["nudge_inbound"]["occurred_at"],
                     "our_latest_message_at": action["nudge_our_message"]["occurred_at"]},
            "recorded_conversation": nudge_review.conversation(self.database, action["profile"], JUDGE_CONTEXT_MESSAGES)}}

    def judgment_observation(self, action, observation):
        if action.get("purpose") != "NUDGE":
            return super().judgment_observation(action, observation)
        trimmed = json.loads(json.dumps(observation))
        for read in trimmed.get("observations", []):
            if read.get("operation") == "messages":
                read["messages"] = (read["messages"][-JUDGE_CONTEXT_MESSAGES:] if read.get("chat_id") == action["conversation_id"]
                                    else [])
                read["judgment_window"] = "this conversation's recent messages; other chats omitted"
        return trimmed

    def inspect(self, action, config):
        if action.get("purpose") != "NUDGE":
            return super().inspect(action, config)
        observation, direct, decision, reference = self._judge(action, "INSPECTION", config)
        checked = engagement.timestamp(observation["finished_at"])
        reads = _messages(observation, action["conversation_id"])
        complete = len(reads) == 1 and reads[0].get("complete") is True
        everything = [message for read in observation.get("observations", []) if read.get("operation") == "messages"
                      for message in read.get("messages", [])]
        thread = sorted(reads[0]["messages"], key=lambda message: engagement.timestamp(message["createdAt"])) if complete else []
        inbound_at = engagement.timestamp(action["nudge_inbound"]["occurred_at"])
        # The fresh read shows what the rule needs: our message is the latest in the conversation and
        # nothing from them is newer than the message the silence started after.
        newer_theirs = any(message.get("sender") == "CORRESPONDENT"
                           and engagement.timestamp(message["createdAt"]) > inbound_at
                           and not engagement.same_instant(message["createdAt"], inbound_at) for message in everything)
        # W2 (2026-12-29): and no message of ours is newer than the one this nudge was planned after
        # (the owner writing by hand since the inbox read would otherwise be followed by a nudge).
        ours_at = engagement.timestamp(action["nudge_our_message"]["occurred_at"])
        newer_ours = any(message.get("sender") == "ME" and engagement.timestamp(message["createdAt"]) > ours_at
                         and not engagement.same_instant(message["createdAt"], ours_at) for message in thread)
        latest_ours = bool(thread) and thread[-1].get("sender") == "ME" and not newer_theirs and not newer_ours
        sender_ready = observation.get("account", {}).get("valid") is True and observation.get("identity_verified") is True
        return {"identity": profile_key(action["profile"]), "sender_id": config["sender_id"], "recipient_name": None,
                "sender_ready": sender_ready, "nudge_transport_supported": bool(sender_ready and complete),
                # The port reports no cooldown or restriction fields; a refused write raises instead.
                "provider_restriction_observed": direct.get("cooldown") is True,
                "quota_remaining": None, "quota_basis": "UNKNOWN_PROVIDER_ENFORCED",
                "negative_reply": decision["findings"]["negative_reply"], "opt_out": decision["findings"]["opt_out"],
                "has_reply": True, "checked_at": observation["finished_at"], "evidence": "outreach_agent_audit:" + reference,
                "conversation_id": action["conversation_id"] if complete else None,
                "agent_decision": decision["decision"], "agent_block_about": decision.get("block_about"),
                "agent_reason": decision.get("reason"), "provider_snapshot_complete": complete,
                "next_action": decision["next_action"], "nudge_silence_key": action["nudge_silence_key"],
                "nudge_latest_ours": latest_ours,
                "nudge_context_verified": not binding_gates(self.database, config, action, checked)}


def repair_rejected(root, database, config, adapter, action, proof, now=None):
    """Rewrite a judge-rejected nudge once (a block about the MESSAGE), for the same silence and slot.

    The reply AI is asked again with the judge's objection (outreach_agent.pending_objection, recorded by
    outreach.cycle) and its previous text, from the same silence-review packet. Only a NUDGE answer with
    a new text is taken; it replaces the queued text by compare-and-swap (outreach.enqueue_action
    replacing=...), so the action and its slot are unchanged and nothing claimed is touched. Returns the
    action_id, or None. Never raises."""
    try:
        if action.get("purpose") != "NUDGE":
            return None
        current = engagement.timestamp(now or dt.datetime.now(dt.timezone.utc))
        stored = database.execute("SELECT payload_hash,state,claimed_at FROM outreach_actions WHERE action_id=?",
                                  (action["action_id"],)).fetchone()
        if stored is None or stored[1] not in {"PENDING", "BLOCKED"} or stored[2] is not None:
            return None
        if database.execute("SELECT 1 FROM outreach_agent_audit WHERE action_id=? AND kind='NUDGE_REWRITE'",
                            (action["action_id"],)).fetchone():
            return None      # one rewrite per nudge
        if no_longer_due(database, action, current):
            return None
        objection = outreach_agent.pending_objection(database, action["profile"], "NUDGE")
        if not objection:
            return None
        plan = _plan(database, action, current)
        packet = nudge_review.build_packet(database, config, action["profile"], plan, current,
                                           repair={"objection": objection, "previous_nudge_text": action["message"]})
        timeout = config.get("reply_worker", {}).get("timeout_seconds", 60)
        if type(timeout) is not int or not 1 <= timeout <= 600:
            return None
        import reply_worker
        import workflow_tasks
        reference = workflow_tasks.unsettled_booking(database, "nudge-repair:" + action["action_id"])
        with database:
            if not workflow_tasks.reserve_compute(database, reference, current.isoformat(), timeout,
                                                  config.get("timezone", "America/Los_Angeles"),
                                                  config.get("daily_compute_seconds", 10800)):
                return None
        execute = (adapter.text_execute("nudge_decision", max_tokens=reply_worker.REPLY_MAX_TOKENS)
                   if hasattr(adapter, "text_execute") else reply_worker.text_executor(
                       "nudge_decision", max_tokens=reply_worker.REPLY_MAX_TOKENS))
        try:
            raw = execute(config, nudge_review.prompt_for(packet), resources.read_text("nudge-schema.json"), timeout)
        finally:
            workflow_tasks.give_back_compute(database, reference, current.isoformat(),
                                             dt.datetime.now(dt.timezone.utc).isoformat(),
                                             "nudge repair turn finished; unused tail of its reservation")
        decided = nudge_review.validate(raw, packet, config.get("timezone", "America/Los_Angeles"))
        text = reply_execution.without_dashes(decided.get("nudge_text"))
        audit_id = outreach_agent.audit(database, action["action_id"], "INSPECTION", "NUDGE_REWRITE", current.isoformat(),
            {"identity": profile_key(action["profile"]), "objection": objection, "previous_message": action["message"],
             "decision": decided["decision"], "reason": decided["reason"], "message": text, "output": raw})
        if decided["decision"] != nudge_review.NUDGE or not isinstance(text, str) or not text.strip() or text == action["message"]:
            return None
        rewritten = dict(action, message=text,
                         verification=dict(action.get("verification", {}), verified_at=current.isoformat(),
                                           content_sources=list(action.get("verification", {}).get("content_sources", []))
                                           + ["outreach_agent_audit:" + audit_id]))
        with engagement.transaction(database):
            outreach.enqueue_action(database, rewritten, replacing=stored[0])
        database.commit()
        return action["action_id"]
    except Exception:
        return None


def cycle(root, database, config, port=None):
    """Promotion, then the NUDGE pass of outreach.cycle with the judge and the one in-run rewrite."""
    promoted = promote(database, config)
    if promoted["state"] == "DISABLED":
        return promoted
    if config.get("outreach_agent", {}).get("enabled") is not True:
        return {"state": "BLOCKED", "sending_gate": "OUTREACH_AGENT_CONNECTION_DISABLED", "promotion": promoted}
    import orchestrator
    adapter = Adapter(root, database, config, orchestrator.heyreach_for(config), port=port)
    executed = outreach.cycle(database, config, adapter, purpose="NUDGE", repair=lambda action, proof, at:
                              repair_rejected(root, database, config, adapter, action, proof, at))
    return {"state": executed["state"], "promotion": promoted, "execution": executed}
