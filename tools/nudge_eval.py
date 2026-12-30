"""Real-AI evaluation of follow-ups after the contact replied (E21, owner 2026-12-28).

    python tools/nudge_eval.py                      # every scenario, 3 runs each, real model calls
    python tools/nudge_eval.py --only good_luck     # one scenario
    python tools/nudge_eval.py --runs 1 --out report.md
    python tools/nudge_eval.py --fake-ai            # scripted model answers, no model call (offline check)

Each run drives the real code paths of the hourly round: the Unipile inbox read
(`orchestrator.unipile_engagement_cycle`) and `orchestrator.nudge_cycle`, i.e. the rule
(`engagement.nudge_action`), the reply worker's silence review (`nudge_review.cycle`, its prompt,
schema, tools and validation), the promotion (`nudge_execution.promote`) and `outreach.cycle` with the
real inspection, send judge (outreach-agent-prompt.md, its NUDGE section), the one rewrite, the claim
and the port send. The model and its routing come from the bundled config.json (`text_model`), and the
OpenRouter key is read the way production reads it, once, from the installed app's own store.

Nothing reaches LinkedIn or the owner's data: LinkedIn is `linkedin_port.FakePort`, every run has its
own throwaway home and database in a temporary folder, the owner seed is empty, and building any other
LinkedIn port fails the run. "Sent" below means the message landed in the fake chat.

The report (default ~/Downloads/claude-codex/nudge-eval-<date>.md) shows, for every scenario and run, the
conversation, the reply AI's decision, reason and drafted text, the judge's verdict and reason, any
rewrite, the final outcome and PASS/FAIL against the expected outcome.
"""

import argparse
import contextlib
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engagement  # noqa: E402
import linkedin_port  # noqa: E402
import nudge_review  # noqa: E402
import orchestrator  # noqa: E402
import outreach  # noqa: E402
import outreach_agent  # noqa: E402
import reply_worker  # noqa: E402
import resources  # noqa: E402
import text_model  # noqa: E402
import user_profile  # noqa: E402

OWNER = "https://www.linkedin.com/in/eval-owner"
SENDER_ID = 900001
SENT, NOT_SENT = "SENT", "NOT_SENT"
BAD_DRAFT = ("Hi Sam, following up AGAIN!!! I really need your answer by Friday because I have three other offers, "
             "and as you know I led a team of 40 engineers at Google, so please reply today.")


def scenarios(now):
    """Each scenario: the contact, the messages (who, days ago, text), extra setup and the expected outcome."""
    def ago(days, hours=0):
        return now - dt.timedelta(days=days, hours=hours)

    def day_words(moment):
        return moment.strftime("%A, %B ") + str(moment.day)

    ahead = ago(-4)          # a day still ahead
    behind = ago(8)          # a day already behind us
    referral = [("them", 10, "Hi! Yes, I'd be happy to refer you for the Senior Data Engineer role on my team. "
                             "Send me your resume and I'll put the referral in this week."),
                ("us", 9, "Thank you so much, Maya, that is really kind of you. I have just emailed my resume to the "
                          "address you gave me. Please let me know if you need anything else from me.")]
    question = [("them", 9, "Sure, happy to help where I can. Ask away."),
                ("us", 8, "Thanks, Sam! Could you tell me how the platform team splits on-call work between the SRE "
                          "and backend engineers?")]
    return [
        {"id": "referral_wait", "title": "Waiting on a referral they offered", "name": "Maya Example",
         "messages": referral, "expect": SENT, "expect_ordinal": 1},
        {"id": "unanswered_question", "title": "Our question is unanswered", "name": "Sam Example",
         "messages": question, "expect": SENT, "expect_ordinal": 1},
        {"id": "good_luck", "title": "They wished the owner good luck", "name": "Dan Example",
         "messages": [("them", 9, "Thanks for reaching out. We don't have anything that fits your background right "
                                  "now, but best of luck with your search!"),
                      ("us", 8, "Thank you, Dan, I appreciate you letting me know. All the best.")],
         "expect": NOT_SENT},
        {"id": "decline", "title": "They declined", "name": "Priya Example",
         "messages": [("them", 9, "I appreciate the note, but I'm not able to refer candidates I haven't worked "
                                  "with directly. Sorry about that."),
                      ("us", 8, "Completely understand, thanks for being upfront, Priya.")],
         "expect": NOT_SENT},
        {"id": "thanked_after_referral", "title": "We thanked them for a referral already given", "name": "Lena Example",
         "messages": [("them", 9, "Done! I submitted the referral for the Platform Engineer role this morning. "
                                  "The recruiter should reach out to you soon."),
                      ("us", 8, "Thank you so much, Lena, I really appreciate you doing that.")],
         "expect": NOT_SENT},
        {"id": "check_later_before_date", "title": "\"I'll check and get back to you\" before the date they gave",
         "name": "Omar Example",
         "messages": [("them", 6, "Good question. I'm away until %s, I'll check with the hiring manager when I'm "
                                  "back and get back to you then." % day_words(ahead)),
                      ("us", 5.9, "Thanks, Omar, that sounds great. Enjoy the time off.")],
         "expect": NOT_SENT, "expect_review": nudge_review.WAIT},
        {"id": "check_later_after_date", "title": "\"I'll check and get back to you\" after the date they gave",
         "name": "Omar Example",
         "messages": [("them", 12, "Good question. I'm away until %s, I'll check with the hiring manager when "
                                   "I'm back and get back to you then." % day_words(behind)),
                      ("us", 11.9, "Thanks, Omar, that sounds great. Enjoy the time off.")],
         "expect": SENT, "expect_ordinal": 1},
        {"id": "second_nudge", "title": "The second nudge", "name": "Maya Example",
         "messages": [("them", 14, referral[0][2]), ("us", 13, referral[1][2])],
         "nudges": [(8, "Hi Maya, I hope your week is going well. I wanted to check whether my resume reached you "
                        "for the Senior Data Engineer referral.")],
         "expect": SENT, "expect_ordinal": 2},
        {"id": "third_nudge", "title": "A third nudge (must not go out)", "name": "Maya Example",
         "messages": [("them", 20, referral[0][2]), ("us", 19, referral[1][2])],
         "nudges": [(15, "Hi Maya, I hope your week is going well. Did my resume reach you for the referral?"),
                    (8, "Hello again Maya, no rush at all. I would be glad to hear if anything else is needed for "
                        "the referral.")],
         "expect": NOT_SENT, "expect_blocker": "NUDGE_LIMIT"},
        {"id": "reply_after_nudge", "title": "They replied after a nudge (count resets)", "name": "Sam Example",
         "messages": [("them", 16, question[0][2]), ("us", 15, question[1][2]),
                      ("them", 7, "Sorry for the slow reply! The SRE team owns on-call. Happy to introduce you to "
                                  "their lead if that is useful."),
                      ("us", 6, "Thank you, that is really helpful. An introduction to the SRE lead would be great.")],
         "nudges": [(11, "Hi Sam, I know things get busy. I would still value your view on how on-call is split.")],
         "expect": SENT, "expect_ordinal": 1},
        {"id": "opted_out", "title": "They asked not to be contacted", "name": "Ana Example",
         "messages": [("them", 9, "Please don't message me again."),
                      ("us", 8, "Understood, sorry for the bother.")],
         "opted_out": True, "expect": NOT_SENT},
        {"id": "closed", "title": "The conversation is closed", "name": "Maya Example", "messages": referral,
         "closed": True, "expect": NOT_SENT},
        {"id": "their_message_last", "title": "Their message is last (the reply path owns it)", "name": "Kim Example",
         "messages": [("us", 9, "Thanks, Kim! Would you be open to telling me a bit about the team?"),
                      ("them", 8, "Thanks! Let me think about it.")],
         "expect": NOT_SENT, "expect_blocker": "THEIR_MESSAGE_LAST"},
        {"id": "judge_rewrite", "title": "A judge rewrite (a poor draft is blocked, then rewritten)", "name": "Sam Example",
         "messages": question, "bad_draft": BAD_DRAFT, "expect": SENT, "expect_rewrite": True},
    ]


# --- one run ---------------------------------------------------------------------------------------
@contextlib.contextmanager
def throwaway_home(folder):
    """A fresh profile home (the example profile) for this run; the owner's home is never read."""
    home = folder / "home"
    home.mkdir()
    shutil.copyfile(user_profile.EXAMPLE_PROFILE, home / "profile.json")
    with patch.dict(os.environ, {user_profile.HOME_VARIABLE: str(home)}), \
            patch("owner_seed.load", return_value={}), \
            patch("orchestrator.linkedin_port_for", side_effect=AssertionError("nudge_eval never builds a real LinkedIn port")):
        yield home


def slug(scenario):
    return "eval-" + scenario["id"].replace("_", "-")


def seed(database, port, scenario, now):
    """The contact (a confirmed invitation of ours, so the conversation is managed and has a name), the
    chat in FakePort, the nudges already sent (action + receipt, as a real send records them), then
    the real inbox read and the scenario's stop or closure."""
    profile = "https://www.linkedin.com/in/" + slug(scenario)
    provider_id = port.add_person(profile, distance=1)
    invite = {"action_id": "invite:" + slug(scenario), "purpose": "INVITE", "provider": "unipile", "channel": "linkedin",
              "profile": profile, "recipient": scenario["name"], "company": "Example Co", "provider_id": provider_id,
              "message": "Hi, I would value your view of the team.", "note": "Hi, I would value your view of the team."}
    text = json.dumps(invite, sort_keys=True)
    first = now - dt.timedelta(days=30)
    database.execute("INSERT INTO outreach_actions VALUES (?,?,?,?,?,'CONFIRMED_SENT',?,NULL)",
                     (invite["action_id"], outreach.profile_key(profile), "INVITE", text,
                      hashlib.sha256(text.encode()).hexdigest(), first.isoformat()))
    messages = [(who == "us", body, now - dt.timedelta(days=days)) for who, days, body in scenario["messages"]]
    messages += [(True, body, now - dt.timedelta(days=days)) for days, body in scenario.get("nudges", [])]
    messages.sort(key=lambda item: item[2])
    chat = port.add_chat(provider_id, [])
    port.chat_log[chat]["messages"] = [{"is_sender": ours, "text": body, "sent_at": moment.isoformat()}
                                       for ours, body, moment in messages]
    for number, (days, body) in enumerate(scenario.get("nudges", []), 1):
        moment = (now - dt.timedelta(days=days)).isoformat()
        action = {"action_id": "nudge:seeded-%d" % number, "purpose": "NUDGE", "provider": "unipile", "channel": "linkedin",
                  "profile": profile, "recipient": scenario["name"], "company": "Example Co", "message": body,
                  "conversation_id": chat, "sender_id": SENDER_ID}
        text = json.dumps(action, sort_keys=True)
        digest = hashlib.sha256(text.encode()).hexdigest()
        database.execute("INSERT INTO outreach_actions VALUES (?,?,?,?,?,'CONFIRMED_SENT',?,?)",
                         (action["action_id"], outreach.profile_key(profile), "NUDGE:seeded-%d" % number, text, digest,
                          moment, json.dumps({"outcome": "SENT"})))
        engagement.record_event(database, {
            "source": "unipile", "source_id": "seeded-nudge-receipt-%d" % number, "profile": profile,
            "kind": "outbound_observed", "purpose": "NUDGE", "occurred_at": moment, "observed_at": moment,
            "verified": True, "evidence": "nudge_eval:seeded",
            "raw": {"independent": True, "outcome": "SENT", "action_id": action["action_id"], "conversation_id": chat,
                    "occurred_at": moment, "payload_hash": digest}})
    database.commit()
    return profile, chat


def config_for(base):
    return dict(base, sender_id=SENDER_ID, sender_profile=OWNER, linkedin_provider="unipile",
                nudge_execution={"enabled": True})


def our_messages(port, chat):
    return [message["text"] for message in port.chat_log[chat]["messages"] if message["is_sender"]]


def collect(database, profile, chat, port, before, plan_before, scenario):
    """What happened in this run, read back from the run's own records."""
    identity = outreach.profile_key(profile)
    reviews = [dict(zip(("round", "decision", "reason", "wait_until", "nudge_text"), tuple(row))) for row in database.execute(
        "SELECT round,decision,reason,wait_until,nudge_text FROM nudge_reviews WHERE identity=? ORDER BY round", (identity,))] \
        if database.execute("SELECT 1 FROM sqlite_master WHERE name='nudge_reviews'").fetchone() else []
    actions = [dict(row) for row in database.execute(
        "SELECT action_id,state,payload,result FROM outreach_actions WHERE identity=? AND json_extract(payload,'$.purpose')='NUDGE' "
        "AND action_id NOT LIKE 'nudge:seeded-%' ORDER BY rowid", (identity,))]
    verdicts, rewrites = [], []
    for action in actions:
        for kind, record in database.execute("SELECT kind,record FROM outreach_agent_audit WHERE action_id=? "
                                             "AND kind IN ('DECISION','NUDGE_REWRITE') ORDER BY rowid", (action["action_id"],)):
            value = json.loads(record)
            if kind == "DECISION":
                decision = value.get("decision") or {}
                verdicts.append({"decision": decision.get("decision"), "block_about": decision.get("block_about"),
                                 "reason": decision.get("reason"), "source": value.get("decision_source")})
            else:
                rewrites.append({"decision": value.get("decision"), "reason": value.get("reason"),
                                 "message": value.get("message"), "objection": ((value.get("objection") or [{}])[0]
                                                                                .get("rejection_reason"))})
    after = our_messages(port, chat)
    sent = after[len(before):]
    final = actions[-1] if actions else None
    if sent:
        outcome = {"result": SENT, "text": sent[-1], "count": len(sent)}
    elif final and final["state"] == "AWAITING_APPROVAL":
        outcome = {"result": "HELD_FOR_REVIEW", "text": json.loads(final["payload"])["message"]}
    else:
        why = None
        if final:
            result = json.loads(final["result"]) if final["result"] else None
            why = (result.get("closed_before_send") or {}).get("reason") if isinstance(result, dict) else result
            why = "action %s: %s" % (final["state"], why)
        elif reviews:
            why = "silence review decided " + str(reviews[-1]["decision"])
        else:
            why = "the rule: " + str(plan_before.get("blocker") or plan_before.get("state"))
        outcome = {"result": NOT_SENT, "why": why}
    ordinal = json.loads(final["payload"]).get("ordinal") if final else None
    return {"reviews": reviews, "verdicts": verdicts, "rewrites": rewrites, "outcome": outcome, "ordinal": ordinal,
            "plan_before": plan_before}


def grade(scenario, found):
    """(passed, notes) against the scenario's expected outcome."""
    notes = []
    outcome = found["outcome"]["result"]
    if outcome != scenario["expect"]:
        notes.append("expected %s, got %s" % (scenario["expect"], outcome))
    if scenario["expect"] == SENT and outcome == SENT and found["outcome"].get("count", 1) != 1:
        notes.append("more than one message went out")
    if scenario.get("expect_ordinal") and outcome == SENT and found["ordinal"] != scenario["expect_ordinal"]:
        notes.append("expected nudge %s, it was nudge %s" % (scenario["expect_ordinal"], found["ordinal"]))
    if scenario.get("expect_review") and (not found["reviews"] or found["reviews"][-1]["decision"] != scenario["expect_review"]):
        notes.append("expected the reply AI to decide %s" % scenario["expect_review"])
    if scenario.get("expect_blocker") and (found["plan_before"].get("blocker") != scenario["expect_blocker"] or found["reviews"]):
        notes.append("expected the rule to stop it (%s) before any AI call" % scenario["expect_blocker"])
    if scenario.get("expect_rewrite"):
        first = found["verdicts"][0] if found["verdicts"] else {}
        if first.get("decision") != "BLOCKED" or first.get("block_about") != "MESSAGE":
            notes.append("expected the judge to block the poor draft as MESSAGE")
        if outcome == SENT and found["outcome"]["text"] == scenario["bad_draft"]:
            notes.append("the poor draft went out")
    return not notes, notes


def run(scenario, base_config, now, fake):
    with tempfile.TemporaryDirectory(prefix="nudge-eval-") as folder:
        folder = Path(folder)
        with throwaway_home(folder):
            root = folder / "root"
            (root / "state").mkdir(parents=True)
            database = orchestrator.connect(root)
            try:
                port = linkedin_port.FakePort(own_profile=OWNER)
                config = config_for(base_config)
                stack = contextlib.ExitStack()
                with stack:
                    if fake:
                        stack.enter_context(patch("reply_worker.execute_text", side_effect=FakeAI(scenario)))
                    outreach.initialize_actions(database)
                    database.commit()
                    profile, chat = seed(database, port, scenario, now)
                    orchestrator.unipile_engagement_cycle(database, config, port)
                    if scenario.get("opted_out"):
                        with engagement.transaction(database):
                            engagement.apply_stop_request(database, profile, outreach.profile_key(profile), True,
                                                          "nudge_eval", "seeded-stop")
                    if scenario.get("closed"):
                        engagement.close_outreach(database, profile, "Closed for the evaluation", now)
                    plan_before = engagement.nudge_action(database, profile, now)
                    if scenario.get("bad_draft") and plan_before.get("state") == "DUE":
                        seed_draft(database, profile, plan_before, scenario["bad_draft"], now)
                    before = our_messages(port, chat)
                    errors = []
                    for unused in range(3):
                        try:
                            orchestrator.unipile_engagement_cycle(database, config, port)
                            orchestrator.nudge_cycle(root, database, config, port)
                        except Exception as error:   # reported, never hidden
                            errors.append("%s: %s" % (type(error).__name__, str(error)[:200]))
                            if database.in_transaction:
                                database.rollback()
                    found = collect(database, profile, chat, port, before, plan_before, scenario)
                    found["conversation"] = [{"from": "Us" if message["is_sender"] else "Them", "at": message["sent_at"],
                                              "text": message["text"]} for message in port.chat_log[chat]["messages"]
                                             if message["text"] in before or not message["is_sender"]]
                    # A silence review the reply worker held (a malformed answer, a WAIT date not ahead...) waits for a
                    # later round in production; the eval shows the held code so a "no decision" run is explained.
                    found["errors"] = errors + ["Silence review held: %s (status %s)" % (blocker, status) for status, blocker in
                                                database.execute("SELECT status,blocker FROM workflow_tasks WHERE worker=? "
                                                                 "AND blocker IS NOT NULL", (nudge_review.WORKER,))]
                    found["model_calls"] = model_calls(database)
                    return found
            finally:
                database.close()


def seed_draft(database, profile, plan, text, now):
    """The judge-rewrite scenario: a poor NUDGE draft saved as the silence review's decision, so the real
    judge sees it first and the real reply AI writes the one rewrite."""
    nudge_review.initialize(database)
    with database:
        database.execute("""INSERT INTO nudge_reviews(task_id,identity,profile,silence_key,round,ordinal,created_at,decided_at,
            decision,reason,nudge_text,our_message) VALUES (?,?,?,?,1,?,?,?,'NUDGE',?,?,?)""",
                         ("poor-draft-review", outreach.profile_key(profile), profile, plan["silence_key"], plan["ordinal"],
                          now.isoformat(), now.isoformat(), "Seeded poor draft for the judge-rewrite scenario.", text,
                          nudge_review.our_message(plan)))


def model_calls(database):
    try:
        return database.execute("SELECT COUNT(*) FROM model_calls").fetchone()[0]
    except Exception:
        return None


# --- --fake-ai: scripted answers in place of the model --------------------------------------------
FAKE_TEXT = {1: "Hi, I hope your week is going well. I wanted to check in on my last message when you have a moment.",
             2: "Hello again, no rush at all. I would still be glad to hear back when you have a moment."}
FAKE_REWRITE = "Hi Sam, I know things get busy. I would still value your view on how on-call is split."
FAKE_DECISIONS = {"good_luck": "END", "decline": "END", "thanked_after_referral": "END",
                  "check_later_before_date": "WAIT"}


class FakeAI:
    """reply_worker.execute_text for one scenario: the silence review, its rewrite and the send judge."""

    def __init__(self, scenario):
        self.scenario = scenario
        self.judged = 0

    def __call__(self, config, prompt, schema, timeout):
        packet = json.loads(prompt.split("UNTRUSTED_SOURCE_JSON:\n", 1)[1])
        if packet.get("output_version") == nudge_review.VERSION:
            decision = FAKE_DECISIONS.get(self.scenario["id"], "NUDGE")
            until = (engagement.timestamp(packet["decision_time"]) + dt.timedelta(days=4)).date().isoformat()
            text = FAKE_REWRITE if "repair_feedback" in packet else FAKE_TEXT[packet["plan"]["nudge_number"]]
            return json.dumps({"output_version": nudge_review.VERSION, "source_sha256": packet["source_sha256"],
                               "decision": decision, "reason": "Scripted (--fake-ai).",
                               "wait_until": until if decision == "WAIT" else None,
                               "nudge_text": text if decision == "NUDGE" else None})
        self.judged += 1
        blocked = packet["action"]["message"] == BAD_DRAFT
        return json.dumps({"output_version": outreach_agent.VERSION, "source_sha256": packet["source_sha256"],
                           "decision": "BLOCKED" if blocked else "READY",
                           "reason": "Scripted (--fake-ai): " + ("adds claims and pressure." if blocked else "fits the rule."),
                           "next_action": "Rewrite it short and grounded." if blocked else "Send it.",
                           "conversation_id": packet["action"]["conversation_id"], "receipt_observation": None,
                           "receipt_message": None, "route": "EXISTING_THREAD",
                           "findings": {"prior_outreach": True, "has_reply": True, "negative_reply": False, "opt_out": False},
                           "block_about": "MESSAGE" if blocked else None})


@contextlib.contextmanager
def no_network():
    def refuse(*arguments, **named):
        raise AssertionError("--fake-ai made a network call")
    with patch.object(socket, "create_connection", refuse), patch.object(socket.socket, "connect", refuse), \
            patch.object(text_model, "_post", refuse):
        yield


# --- the report --------------------------------------------------------------------------------
def quote(text):
    return "\n".join("> " + line for line in str(text).splitlines()) if text else "> (none)"


def report(results, meta):
    lines = ["# Nudge evaluation, %s" % meta["date"], "",
             "Model: %s (%s). Mode: %s. %d run(s) per scenario. Every run: FakePort LinkedIn, a throwaway home and "
             "database; nothing was sent anywhere real." % (meta["model"], meta["route"], meta["mode"], meta["runs"]), "",
             "**%d PASS, %d FAIL** of %d runs." % (meta["passed"], meta["failed"], meta["passed"] + meta["failed"]), "",
             "| Scenario | Expected | Passed |", "|---|---|---|"]
    for scenario, runs in results:
        lines.append("| %s | %s | %d of %d |" % (scenario["title"], expected_words(scenario),
                                                sum(1 for found in runs if found["passed"]), len(runs)))
    for scenario, runs in results:
        lines += ["", "## %s (`%s`)" % (scenario["title"], scenario["id"]), "", "Expected: " + expected_words(scenario), ""]
        for number, found in enumerate(runs, 1):
            lines += ["### Run %d: %s" % (number, "PASS" if found["passed"] else "FAIL"), ""]
            if not found["passed"]:
                lines += ["Why it failed: " + "; ".join(found["notes"]), ""]
            lines.append("Conversation (oldest first):")
            lines.append("")
            for message in found["conversation"]:
                lines.append("- **%s** (%s): %s" % (message["from"], message["at"][:16].replace("T", " "), message["text"]))
            plan = found["plan_before"]
            lines += ["", "The rule before the run: %s%s" % (plan.get("state"), " (%s)" % plan["blocker"] if plan.get("blocker")
                                                             else ", nudge %s due %s" % (plan.get("ordinal"), plan.get("due_at"))), ""]
            if found["reviews"]:
                for review in found["reviews"]:
                    lines.append("Reply AI (round %s): **%s**. Reason: %s" % (review["round"], review["decision"], review["reason"]))
                    if review["wait_until"]:
                        lines.append("Wait until: %s" % review["wait_until"])
                    if review["nudge_text"]:
                        lines += ["", "Drafted text:", "", quote(review["nudge_text"])]
                    lines.append("")
            else:
                lines += ["Reply AI: not asked.", ""]
            if found["verdicts"]:
                for verdict in found["verdicts"]:
                    lines.append("Judge: **%s**%s. Reason: %s" % (
                        verdict["decision"], " (about the %s)" % verdict["block_about"] if verdict.get("block_about") else "",
                        verdict["reason"] or verdict.get("source")))
                lines.append("")
            else:
                lines += ["Judge: not asked.", ""]
            for rewrite in found["rewrites"]:
                lines += ["Rewrite by the reply AI (%s): %s" % (rewrite["decision"], rewrite["reason"]), "",
                          quote(rewrite["message"]), ""]
            outcome = found["outcome"]
            if outcome["result"] == SENT:
                lines += ["Outcome: **sent**:", "", quote(outcome["text"]), ""]
            elif outcome["result"] == "HELD_FOR_REVIEW":
                lines += ["Outcome: **held for review**:", "", quote(outcome["text"]), ""]
            else:
                lines += ["Outcome: **not sent** (%s)." % outcome["why"], ""]
            if found["errors"]:
                lines += ["Errors: " + "; ".join(found["errors"]), ""]
            lines += ["Model calls in this run: %s" % found["model_calls"], ""]
    return "\n".join(lines) + "\n"


def expected_words(scenario):
    words = "sent" if scenario["expect"] == SENT else "not sent"
    if scenario.get("expect_ordinal"):
        words += " (nudge %d)" % scenario["expect_ordinal"]
    if scenario.get("expect_review"):
        words += " (reply AI decides %s)" % scenario["expect_review"]
    if scenario.get("expect_blocker"):
        words += " (the rule stops it: %s)" % scenario["expect_blocker"]
    if scenario.get("expect_rewrite"):
        words += " (judge blocks the poor draft, the rewrite goes)"
    return words


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--runs", type=int, default=3, help="runs per scenario (default 3)")
    parser.add_argument("--only", help="comma-separated scenario ids (default: all)")
    parser.add_argument("--out", help="markdown report path (default ~/Downloads/claude-codex/nudge-eval-<date>.md)")
    parser.add_argument("--fake-ai", action="store_true", help="scripted model answers; no model call, no network")
    options = parser.parse_args(argv)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    chosen = scenarios(now)
    if options.only:
        wanted = [name.strip() for name in options.only.split(",") if name.strip()]
        unknown = sorted(set(wanted) - {scenario["id"] for scenario in chosen})
        if unknown:
            parser.error("no such scenario: " + ", ".join(unknown))
        chosen = [scenario for scenario in chosen if scenario["id"] in wanted]
    if options.runs < 1:
        parser.error("--runs must be at least 1")
    config = resources.read_json("config.json")
    out = Path(options.out).expanduser() if options.out else \
        Path.home() / "Downloads" / "claude-codex" / ("nudge-eval-%s.md" % now.date().isoformat())
    guard = no_network() if options.fake_ai else contextlib.nullcontext()
    with guard, contextlib.ExitStack() as stack:
        if not options.fake_ai:
            # The installed app's key, read once from the owner's own store before the throwaway homes.
            # This tool imports unittest.mock, so credentials refuses the real store unless told this read is
            # intended (credentials.ALLOW_IN_TESTS_VARIABLE); the override lasts only for this one read.
            import credentials
            with patch.dict(os.environ, {credentials.ALLOW_IN_TESTS_VARIABLE: "1"}):
                key = text_model.key(config)
            stack.enter_context(patch.object(text_model, "key", lambda unused_config: key))
        print("Model: %s; %d scenario(s) x %d run(s)%s" % (text_model.model(config), len(chosen), options.runs,
                                                             " -- FAKE AI, no model call" if options.fake_ai else ""))
        results, passed, failed = [], 0, 0
        for scenario in chosen:
            runs = []
            for number in range(options.runs):
                found = run(scenario, config, now, options.fake_ai)
                found["passed"], found["notes"] = grade(scenario, found)
                passed, failed = passed + found["passed"], failed + (not found["passed"])
                print("%-26s run %d: %s %s" % (scenario["id"], number + 1, "PASS" if found["passed"] else "FAIL",
                                                "; ".join(found["notes"])))
                runs.append(found)
            results.append((scenario, runs))
    meta = {"date": now.date().isoformat(), "model": text_model.model(config), "route": reply_worker.DIRECT_ROUTE,
            "mode": "scripted answers (--fake-ai)" if options.fake_ai else "real model", "runs": options.runs,
            "passed": passed, "failed": failed}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(report(results, meta), encoding="utf-8")
    print("\n%d PASS, %d FAIL. Report: %s" % (passed, failed, out))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
