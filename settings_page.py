"""The Settings page (E6.T8; E6.T0 spec section 10): every section edited the way its Setup step
works, through the same `setup_steps` functions, so a value saved here is stored in exactly the
shape Setup stores it and read identically by every consumer.

Sections (anchors `#profile`, `#resume`, `#mode`, `#connections`, `#license`, `#login`):
- Profile and search: Setup step 4's form, saved by `setup_steps.save_profile` (same validation,
  same profile.json shape, same `setup_picks`). Once the email check has passed the application
  email is read-only, and `validate_profile` keeps the locked address whatever is posted.
- Supporting documents (anchor `#documents`; owner, 2026-12-14): add, rename and remove the files kept
  beside the résumé (`supporting_docs`); the same list is offered, optional, in Setup's résumé step.
- Résumé: replace the file (`setup_steps.save_resume`: the same background read, states and
  `resume_intake.PROFILE_LOCK` as step 3), [Try again], the résumé in use (raw upload and
  application résumé). Its claims are not shown (owner, 2026-10-22: clutter).
- Applying (anchor `#mode`, the section's name until E15.T6): Mode, step 5's toggle
  (`setup_steps.set_mode`), and the one setting "When a site needs an account"
  (`access_outcomes.set_install_account_setting`; also asked in Setup's step 5, E15.T10).
- Connections: LinkedIn (step 7), OpenRouter (step 2), the AI (step 6), Sidedoor's browser and the
  email check (step 8, the same browser-lock rule through the dashboard's BrowserSession).
- License: what step 1 stores, [Activate] with the stored key and [Change key]
  (`setup_steps.activate_license`), and the license state with its way forward (`license_clock.view`,
  E8.T2: trial days left, payment retrying, the offline countdown, the clock check, [Check again]).
  [Manage subscription] opens Stripe's customer portal login (`config.json` `billing_portal_url`) in a
  new tab; with no URL configured the section says to email support instead.
- License also has the opt-in "Share anonymous progress counts" checkbox (E12.T2, `progress_share`).
- Start at login: Setup step 9's checkbox (`setup_steps.start_at_login`, `login_view`; E5.T2).

Nothing here judges content: Python only fits values to controls (owner, 2026-10-07/10-21).
Secrets (OpenRouter key, license key) appear only as the value of their own password box, hidden
until the user clicks its eye button (owner, 2026-10-22), and as masked labels (`masked`); never in a
message, URL or log.

`register(app, ...)` is called once from `dashboard.create_app`; it replaces the placeholder
/settings route.
"""

import json
import sqlite3
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

import resume_intake
import credentials
import setup_steps
import paths
import desktop_alerts
import progress_share
import user_profile

SECTIONS = ("profile", "answers", "resume", "documents", "mode", "connections", "license", "login")
BUSY = "Yoursidedoor is busy with another task. Try again in a moment."
PORTAL_LINE = "Sign in with the email you subscribed with to update your card, see invoices or cancel."
NO_PORTAL = "To update your card, see invoices or cancel, email"
BLOCKS = ("linkedin", "openrouter", "codex", "engine", "claude", "antigravity", "browser", "webmail")  # Connections parts, swapped on their own
# Setup messages that name Setup's buttons, said with the buttons Settings has (T7). Setup keeps its wording.
SETTINGS_WORDING = (
    # Round 2 (Settings parity): Settings has Setup's browser buttons, so only older saved words change.
    ("then click Try again. If this message stays", "then click Open Yoursidedoor's browser again. If this message stays"),
    ("Yoursidedoor could not start Google Chrome. Try again.", "Yoursidedoor could not start Google Chrome. Click Open Yoursidedoor's browser to try again."),
    ("Sidedoor could not start Google Chrome. Try again.", "Yoursidedoor could not start Google Chrome. Click Open Yoursidedoor's browser to try again."),   # saved before the name change
    ("or change your application email in Your profile.", "or change your application email in Profile and search."),
    ("or change your application email in step 4.", "or change your application email in Profile and search."),
    ("or change your application email in step 3.", "or change your application email in Profile and search."),   # saved by 0.3.0
    ("It goes in the License key step.", "It goes in License, below."),
    ("It goes in step 1.", "It goes in License, below."),   # S2: setup_steps.LICENSE_KEY_IN_OPENROUTER
)
# Setup's prerequisites of the email check (setup_steps.NEEDS for the browser step, which runs it): step -> (what to finish, where).
EMAIL_NEEDS = {setup_steps.NUMBER["profile"]: ("Profile and search", "#profile"),   # 6: the chosen engine (email_needs)
               "webmail": ("Your webmail", "#connection-webmail"),
               8: ("Yoursidedoor's browser", "#connection-browser")}
ENGINE_NEED = ("Choose your AI", "#connection-engine")   # round 3 (10): Setup's name for the AI step
KEY_KEPT = "Your previous key is still in use."
MODE_DONE = ("released", "kept", "stayed", "busy")


def mode_notice(done, count, changed=0):
    """What the Review -> Automatic question's answer did, in plain words (E6.T4)."""
    try:
        count, changed = int(count), int(changed or 0)
    except (TypeError, ValueError):
        count, changed = 0, 0
    if done == "released":
        text = "Saved: Automatic. %d message%s will go out through the usual sending checks." % (count, "" if count == 1 else "s")
        if changed:
            text += " %d changed since you were asked and %s still waiting on Approvals." % (changed, "is" if changed == 1 else "are")
        return text
    if done == "kept":
        return ("Saved: Automatic. %d message%s kept for review on Approvals; new messages go out on their own."
                % (count, "" if count == 1 else "s"))
    if done == "stayed":
        return "Still in Review. Nothing changed."
    return BUSY
NOT_RECALLED = ("Switching to Review applies to anything not yet claimed for sending. Something already being "
                "sent is not recalled.")


def say(message):
    """A Setup message as Settings shows it: Settings' own button names (T7)."""
    if not isinstance(message, str):
        return message
    for setup, settings in SETTINGS_WORDING:
        message = message.replace(setup, settings)
    return message


def masked(secret, prefix=""):
    """`SD-...` plus the last 4 characters (or `...` plus the last 4 for a key with no prefix)."""
    if not secret:
        return None
    return prefix + "..." + secret[-4:]


KEYS_REMOVED = "Your OpenRouter key and license key were removed from this computer."
KEYS_REMOVED_OPENROUTER = "Removed from this computer. Paste your key to use Yoursidedoor again."
KEYS_NOT_REMOVED = ("Yoursidedoor couldn't remove your keys because the keychain isn't answering. Nothing was "
                    "changed; try again once it's unlocked.")


def _openrouter_key(home):
    return setup_steps.saved_openrouter_key(home)   # E2.T4: through credentials.get


def _openai_key(home):
    import openai_auth
    return openai_auth.shown_key(setup_steps._home(home))   # E2.T4: None while the keychain waits


def _openai_test_state(home):
    import openai_auth
    try:
        return openai_auth.test_state(setup_steps._home(home))
    except OSError:   # the keychain waits: the waiting line is shown, not a test state
        return "never"


def _openai_tested(home):
    return _openai_test_state(home) == "passed"


def _read(root, read, empty):
    """`read(database)` on a read-only connection; `empty` when the database or its tables do not
    exist yet. A locked database raises (the page answers busy)."""
    import dashboard

    if not paths.database(root).is_file():
        return empty
    try:
        database = dashboard.read_connection(root)
    except sqlite3.OperationalError as error:
        if "locked" in str(error) or "busy" in str(error):
            raise
        return empty
    try:
        return read(database)
    except sqlite3.OperationalError as error:
        if "no such table" in str(error):
            return empty
        raise
    finally:
        database.close()


def kept_companies(root, keys):
    """{saved-answer key: the company as its job posting writes it} (owner, 2026-10-24: "insforge
    (instacloud)" is the stored employer key; the Applications page shows the posting's own
    "InsForge (InstaCloud)"). From each answer's Approvals question and its job's payload; an answer
    whose question or job is gone, or an unreadable database, falls back to the stored employer."""
    ids = {key[len(setup_steps.OWNER_ANSWER_KEY):]: key for key in keys if key.startswith(setup_steps.OWNER_ANSWER_KEY)}
    if not ids:
        return {}

    def read(database):
        found = {}
        marks = ",".join("?" * len(ids))
        for decision_id, payload in database.execute(
                "SELECT d.id, j.payload FROM user_decisions d JOIN application_jobs j ON j.job_key=d.job_key "
                "WHERE d.id IN (%s)" % marks, tuple(ids)):
            try:
                company = (json.loads(payload) or {}).get("company") if payload else None
            except (TypeError, ValueError):
                company = None
            if isinstance(company, str) and company.strip():
                found[ids[decision_id]] = company.strip()
        return found
    try:
        return _read(root, read, {})
    except sqlite3.Error:
        return {}


def current_claims(root):
    """[(claim_id, claim)] of the résumé in use."""
    return _read(root, resume_intake.claims, [])


def removed_count(root, raw_sha256):
    """How many sentences of the résumé with this hash the user removed in Settings."""
    if not raw_sha256:
        return 0
    return _read(root, lambda database: len(resume_intake._removed(database, raw_sha256)), 0)


def _in_home(home, path):
    """The résumé file at `path` when it lies in the Sidedoor home's résumé folder, else None."""
    if not isinstance(path, str) or not path:
        return None
    try:
        file = Path(path).resolve()
        folder = (setup_steps._home(home) / setup_steps.RESUME_DIRECTORY).resolve()
    except OSError:
        return None
    return file if file.is_file() and folder in file.parents else None


def license_times(view, config, now=None):
    """The license section's times in the user's time zone, as Overview writes them (E8.T2)."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    import overview_page
    try:
        zone = ZoneInfo(config.get("timezone") or "America/Los_Angeles")
    except (ValueError, KeyError, OSError):
        zone = ZoneInfo("America/Los_Angeles")
    now = now or dt.datetime.now(dt.timezone.utc)
    return {name: overview_page.when(overview_page._utc(view.get(name)), now, zone)
            for name in ("trial_end", "valid_until", "last_check", "last_attempt")}


def premium_view(state, config, now=None):
    """Settings > LinkedIn's account mode (owner, 2026-10-27): {"premium": bool, "checked": local time}
    from the last Premium read saved in setup state, or None when it was never read."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    import overview_page
    saved = state.get(setup_steps.PREMIUM_KEY) if isinstance(state, dict) else None
    if not isinstance(saved, dict) or type(saved.get("premium")) is not bool:
        return None
    try:
        zone = ZoneInfo(config.get("timezone") or "America/Los_Angeles")
    except (ValueError, KeyError, OSError):
        zone = ZoneInfo("America/Los_Angeles")
    now = now or dt.datetime.now(dt.timezone.utc)
    return {"premium": saved["premium"], "checked": overview_page.when(overview_page._utc(saved.get("checked_at")), now, zone)}


def _sync_license_pause(root, home):
    """E8.T3: the license pause follows a new key or an activation at once (`dashboard.sync_license_pause`)."""
    import dashboard
    dashboard.sync_license_pause(root, home)


def status_detail(view):
    """What Settings > License's status line says after its chip: the state's words without the
    label they start with ("Trial: 10 days left." beside the chip "Trial: 10 days left" says nothing
    more; owner, 2026-10-24: one status line). None when nothing is left."""
    text, label = str(view.get("text") or "").strip(), str(view.get("label") or "").strip()
    if label and text.startswith(label):
        text = text[len(label):].lstrip(" .")
    return text or None


def supporting_view(home, back, notice=None):
    """The supporting documents list and its forms (`supporting_docs.html`): Settings and Setup."""
    import supporting_docs
    supporting_docs.sweep(home)   # S21: a removed document's file, once no submit still uploads it
    return {"documents": supporting_docs.view(home), "back": back, "notice": notice}


SUPPORTING_BACKS = ("/settings#documents", "/setup#step-3")


def register(app, templates, layout, pick_view, *, home, root, config, browser, relay_url):
    app.router.routes[:] = [route for route in app.router.routes if getattr(route, "path", None) != "/settings"]

    # --- views -----------------------------------------------------------------------------------

    def view(name, extra=None):
        progress = setup_steps.progress(home)
        state = progress["state"]
        steps = state["steps"]
        result = {"name": name, "state": state, "steps": steps, "progress": progress,
                  "email_locked": setup_steps.email_locked(state), "locked_line": setup_steps.LOCKED_LINE,
                  "support": setup_steps.SUPPORT_EMAIL, "website": setup_steps.WEBSITE_URL, "page_load": False,
                  "pick": pick_view, "say": say}
        if name == "profile":
            saved = steps.get("profile", {})
            result.update(form=setup_steps.profile_form(home), errors=saved.get("errors") or {},
                          saved=saved, self_id=setup_steps.picklists()["self_identification"])
            result["overrides"] = setup_steps.kept_overrides(home)[0]   # E6.T4 A3
        elif name == "answers":
            # Your saved answers (owner, 2026-10-24): every answer given on Approvals, kept for later jobs.
            result.update(kept_answers=setup_steps.owner_answers(home), kept_over=setup_steps.kept_overrides(home)[1],
                          kept_status=setup_steps.kept_status(home),   # E6.T4 A3, item 5
                          kept_companies=kept_companies(root, [key for key, _ in setup_steps.owner_answers(home)]))
        elif name == "resume":
            profile = setup_steps.read_profile(home)
            raw = profile.get("resume_raw") if isinstance(profile.get("resume_raw"), dict) else None
            application = profile.get("resume") if isinstance(profile.get("resume"), dict) else None
            result.update(saved=steps.get("resume", {}), locked=progress["locked"].get(setup_steps.NUMBER["resume"]),
                          raw=raw, application=application,
                          raw_file=bool(raw and _in_home(home, raw.get("path"))),
                          application_file=bool(application and _in_home(home, application.get("path"))),
                          # Which file applications upload (owner, 2026-10-24): what is in force, so a
                          # chosen original that is gone shows the ATS version chosen, and says why.
                          application_choice=(user_profile.ORIGINAL if raw is not None
                                              and user_profile.application_resume(profile) is raw else user_profile.ATS),
                          original_missing=user_profile.original_missing(profile),
                          claims=current_claims(root),
                          removed=removed_count(root, raw.get("sha256") if raw else None))
        elif name == "documents":
            result["docs"] = supporting_view(home, SUPPORTING_BACKS[0])
        elif name in ("connections",) + BLOCKS:
            import linkedin_connection
            shown_step = dict(steps.get("linkedin", {}))
            if shown_step.get("message"):
                shown_step["message"] = linkedin_connection.shown(shown_step["message"])
            result.update(linkedin=shown_step, linkedin_premium=premium_view(state, config), openrouter=steps.get("openrouter", {}),
                          openrouter_key=masked(_openrouter_key(home)), openrouter_box=_openrouter_key(home) or "",
                          openrouter_untested=bool(_openrouter_key(home)) and not setup_steps.openrouter_tested(home),
                          codex=steps.get("codex", {}),
                          codex_done=setup_steps.codex_done(state), codex_path=state.get("codex_path"),
                          codex_auth=setup_steps.codex_auth(state), codex_auth_view=setup_steps.codex_auth_view(state),
                          openai_key=masked(_openai_key(home)), openai_box=_openai_key(home) or "",
                          openai_untested=bool(_openai_key(home)) and not _openai_tested(home),
                          openai_test_state=_openai_test_state(home),
                          # U1 3g: the engine choice and Claude's sign-in (its key only ever masked)
                          engine=setup_steps.chosen_engine(state), engine_options=setup_steps.engine_options(),
                          antigravity_risk=setup_steps.ANTIGRAVITY_RISK, claude=steps.get("claude", {}),
                          claude_status=steps.get("claude", {}).get("status"),   # B2: [Check again] after a check
                          antigravity_status=steps.get("antigravity", {}).get("status"),
                          claude_done=setup_steps.claude_done(state), claude_path=state.get("claude_path"),
                          claude_auth_view=setup_steps.claude_auth_view(state),
                          claude_key=masked(setup_steps.shown_claude_key(home)),
                          antigravity=steps.get("antigravity", {}), antigravity_done=setup_steps.antigravity_done(state),
                          antigravity_path=state.get("antigravity_path"),
                          antigravity_models=setup_steps.antigravity_model_view(state)[0],
                          antigravity_model=setup_steps.antigravity_model_view(state)[1],
                          antigravity_read_model=setup_steps.antigravity_model_view(state)[2],
                          antigravity_model_note=setup_steps.ANTIGRAVITY_MODEL_NOTE,
                          antigravity_model_gone=setup_steps.antigravity_model_view(state)[3],
                          browser=steps.get("browser", {}), email=steps.get("email", {}),
                          chrome=setup_steps.chrome_path(), browser_open=browser.is_open(),
                          webmail=state.get("webmail"), webmail_record=steps.get("webmail", {}),
                          has_license=bool(setup_steps.license_key(home)),
                          keychain_wait=setup_steps.keys_waiting(home),
                          offer_file=credentials.offer_file(setup_steps._home(home)),
                          application_email=state.get("locked_email") or setup_steps.saved_email(home),
                          email_waiting=email_needs(), email_locked=setup_steps.email_locked(state))
        elif name == "license":
            import license_clock  # E8.T2: the stored state (no relay call on render)
            view = license_clock.view(home)
            value = setup_steps.entitlement(home) or {}
            key = setup_steps.license_key(home)
            chip = {"label": view["label"], "tone": view["tone"], "href": view["href"]}
            result.update(license=license_clock.local_message(steps.get("license", {}), config), chip=chip, key=masked(key, "SD-" if key and key.startswith("SD-") else ""),
                          has_key=bool(key), key_box=key or "", view=view,
                          times=license_times(view, config),
                          has_any_key=bool(key) or bool(_openrouter_key(home)),   # round 3 (6)
                          entitlement=value, active=bool(value) and view["problem"] != "machine",
                          status_detail=status_detail(view),
                          # [Activate] only while the license is not active and usable on this computer
                          # (owner, 2026-10-24: not beside "Active"); kept for an expired key renewed on
                          # the website and for the 2-computer limit, whose words ask for it.
                          offer_activate=bool(key) and (not (bool(value) and view["problem"] != "machine")
                                                        or not view["usable"]
                                                        or view["problem"] == "activation_limit"),
                          portal=str(config.get("billing_portal_url") or "").strip(),
                          portal_line=PORTAL_LINE, no_portal=NO_PORTAL,
                          keychain_wait=setup_steps.keys_waiting(home),
                          offer_file=credentials.offer_file(setup_steps._home(home)),
                          # E12.T2: opt-in progress counts with the daily license check; the box shows
                          # what Setup's Start step shows (one rule, progress_share.shown)
                          share_progress=progress_share.shown(home), share_progress_label=progress_share.LABEL,
                          share_progress_help=progress_share.HELP)
        elif name == "mode":
            import approvals  # the mode as the send path reads it (E6.T2 review fix P13)
            import access_outcomes  # the account setting as the applications run reads it (E15.T6)
            saved = access_outcomes.install_account_setting(root)
            offered = access_outcomes.offered_settings()
            result.update(not_recalled=NOT_RECALLED, state=dict(state, mode=approvals.install_mode(root, home)),
                          account={"title": access_outcomes.ACCOUNT_SETTING_TITLE,
                                   # A stored choice that is not offered now applies, and shows, as Ask.
                                   "chosen": saved if saved in offered else access_outcomes.ASK if saved in access_outcomes.ACCOUNT_SETTINGS else None,
                                   "unreadable": access_outcomes.UNREADABLE_WORDS if saved == access_outcomes.UNREADABLE else None,
                                   "options": [(value, access_outcomes.ACCOUNT_SETTING_LABELS[value]) for value in offered],
                                   "labels": access_outcomes.ACCOUNT_SETTING_LABELS,
                                   "not_chosen": access_outcomes.NOT_CHOSEN_WORDS,
                                   "note": access_outcomes.ACCOUNT_SETTING_NOTE
                                   if access_outcomes.SIGN_IN_FOR_ME in offered else None})
        elif name == "login":
            login = setup_steps.login_view(steps.get("login"), home)
            if login.get("default"):  # Settings shows the real state; the ticked default is Setup's only
                login = dict(login, default=False, message=None)
            # E15.T3 (pick 5): the one switch for desktop notifications, on by default
            result.update(login=login, desktop_alerts=desktop_alerts.enabled(home), desktop_alerts_label=desktop_alerts.LABEL)
        result.update(extra or {})
        return result

    def render(name, extra=None, oob=False):
        if name in BLOCKS:  # one part of Connections, so what is typed in the others is kept (T6)
            return templates.get_template("settings_%s.html" % name).render(x=view(name, extra), oob=oob)
        return templates.get_template("settings_section.html").render(section=view(name, extra), oob=oob)

    def respond(request, name, extra=None, also=()):
        """The changed section or Connections part, the parts that depend on it (`also`) and the
        header chips and banners, out of band (htmx); a plain form post (no JavaScript) goes back
        to the page at that section."""
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/settings#" + ("connections" if name in BLOCKS else name), status_code=303)
        context = layout("settings", "Settings")
        parts = [render(name, extra)] + [render(other, oob=True) for other in dict.fromkeys(also) if other != name] + [
                 templates.get_template("banners.html").render(banners=context["banners"], oob=True),
                 templates.get_template("chips.html").render(mode=context["mode"], license=context["license"], oob=True)]
        return HTMLResponse("".join(parts))

    @app.get("/settings", name="settings")
    def settings(request: Request, ask: str = "", mode_done: str = "", n: str = "0", changed: str = ""):
        context = layout("settings", "Settings")
        # A plain form post (no JavaScript) to Mode comes back here at #mode (E6.T4 review 7): the
        # Review -> Automatic question (ask=switch, read now; a GET writes nothing) or what was done.
        extra = {"page_load": True}
        if ask == "switch":
            import approvals
            shown = waiting_now() if approvals.install_mode(root, home) == approvals.REVIEW else []
            if shown:
                extra["switch_question"] = shown
        elif mode_done in MODE_DONE:
            extra["mode_notice"] = mode_notice(mode_done, n, changed)
        context.update(sections=[view(name, extra if name == "mode" else {"page_load": True}) for name in SECTIONS],
                       setup_file_broken=setup_steps.state_unreadable(home))
        return templates.TemplateResponse(request, "settings.html", context)

    # --- Profile and search (Setup step 4) ---------------------------------------------------------

    @app.post("/settings/profile")
    async def profile(request: Request):
        form = await request.form()
        values = {}
        for field in form.keys():
            if field in setup_steps.PICK_FIELDS:
                values[field] = form.getlist(field)
            elif isinstance(form.get(field), str):
                values[field] = form.get(field)
        before = setup_steps.saved_email(home)
        state, errors = setup_steps.save_profile(values, home)
        # The browser part shows the saved application email.
        return respond(request, "profile", {"saved_now": not errors},
                       # A Setup change can retire a saved answer that contradicts it (profile_document).
                       also=(("browser",) if setup_steps.saved_email(home) != before else ()) + ("answers",))

    # --- Résumé (Setup step 3) ---------------------------------------------------------------------

    def resume_locked(request):
        return respond(request, "resume") if setup_steps.progress(home)["locked"].get(setup_steps.NUMBER["resume"]) else None

    def resume_response(request):
        """Step 3's notice (e.g. "Choose your résumé file first.") is shown in this response only and
        then cleared, so it never outlives the action that caused it (T9)."""
        notice = {}

        def take(state):
            notice["text"] = state["steps"].get("resume", {}).pop("notice", None)
        setup_steps.update_state(take, home)
        return respond(request, "resume", {"notice": notice["text"]})

    @app.post("/settings/resume")
    async def resume(request: Request):
        refused = resume_locked(request)
        if refused:
            return refused
        form = await request.form()
        upload = form.get("resume")
        if upload is None or not hasattr(upload, "read"):
            setup_steps.record_keep(home, "Choose your résumé file first.")
        else:
            data = await upload.read(setup_steps.RESUME_MAX_BYTES + 1)
            await run_in_threadpool(setup_steps.save_resume, upload.filename, data, config, home)
        return resume_response(request)

    @app.post("/settings/resume/retry")
    def resume_retry(request: Request):
        refused = resume_locked(request)
        if refused:
            return refused
        setup_steps.start_resume_read(config, home)
        return resume_response(request)

    @app.get("/settings/resume/status")
    def resume_status(request: Request):
        if request.headers.get("hx-request") == "true" and setup_steps.resume_reading(home):
            return HTMLResponse(render("resume"))  # only the section while it reads
        return respond(request, "resume")

    @app.post("/settings/resume/choice")
    async def resume_choice(request: Request):
        form = await request.form()
        if not setup_steps.set_application_resume(form.get("application_resume"), home):
            return respond(request, "resume", {"notice": "Choose which file applications upload."})
        return respond(request, "resume", {"choice_saved": True})

    @app.get("/settings/resume/file/{which}")
    def resume_file(which: str):
        profile = setup_steps.read_profile(home)
        record = profile.get({"raw": "resume_raw", "application": "resume"}.get(which, ""))
        file = _in_home(home, record.get("path")) if isinstance(record, dict) else None
        if file is None:
            return HTMLResponse("This file is not on this computer any more. Upload your résumé again in Settings.",
                                status_code=404)
        name = record.get("file_name") if which == "raw" and isinstance(record.get("file_name"), str) else (
            "application-resume.pdf" if which == "application" else file.name)
        return FileResponse(file, filename=name, content_disposition_type="inline")

    # --- Supporting documents (owner, 2026-12-14): Settings and Setup's résumé step ---------------------

    def supporting_response(request, back, notice):
        back = back if back in SUPPORTING_BACKS else SUPPORTING_BACKS[0]
        if request.headers.get("hx-request") != "true":
            return RedirectResponse(back, status_code=303)
        return HTMLResponse(templates.get_template("supporting_docs.html").render(
            docs=supporting_view(home, back, notice)))

    @app.post("/supporting-documents/add")
    async def supporting_add(request: Request):
        import supporting_docs
        form = await request.form()
        upload, back = form.get("file"), form.get("back")
        if upload is None or not hasattr(upload, "read"):
            return supporting_response(request, back, {"tone": "warning", "text": "Choose the file to add first."})
        data = await upload.read(supporting_docs.MAX_BYTES + 1)
        name = form.get("name") if isinstance(form.get("name"), str) else None
        result = await run_in_threadpool(lambda: supporting_docs.add(upload.filename, data, name=name,
                                                                     config=config, home=home))
        if result["state"] != "READY":
            return supporting_response(request, back, {"tone": "error", "text": result["reason"]})
        document = result["document"]
        text = ("Already added as %s." if result.get("existing") else
                "Added: %s. Yoursidedoor is reading it to name it." if document.get("reading") == "pending"
                else "Added: %s.") % document["name"]
        return supporting_response(request, back, {"tone": "success", "text": text})

    @app.post("/supporting-documents/rename")
    async def supporting_rename(request: Request):
        import supporting_docs
        form = await request.form()
        if not supporting_docs.rename(form.get("id"), form.get("name"), home):
            return supporting_response(request, form.get("back"), {"tone": "warning", "text": "Type a name first."})
        return supporting_response(request, form.get("back"), {"tone": "success", "text": "Name saved."})

    @app.post("/supporting-documents/remove")
    async def supporting_remove(request: Request):
        import supporting_docs
        form = await request.form()
        # The per-job answers that attach it live in the data folder (`root`, else the home).
        removed = await run_in_threadpool(lambda: supporting_docs.remove(form.get("id"), home, root))
        notice = ({"tone": "success", "text": "Removed."} if removed == supporting_docs.REMOVED else
                  {"tone": "error", "text": "Yoursidedoor is busy. Try removing it again in a moment."}
                  if removed == supporting_docs.FAILED else None)
        return supporting_response(request, form.get("back"), notice)

    @app.get("/supporting-documents/{document_id}/file")
    def supporting_file(document_id: str):
        import supporting_docs
        record = supporting_docs.get(document_id, home)
        file = Path(record["path"]) if record else None
        try:
            inside = file is not None and file.is_file() and file.resolve().is_relative_to(
                supporting_docs.folder(home).resolve())
        except OSError:
            inside = False
        if not inside:
            return HTMLResponse("This document is not on this computer any more. Add it again in Settings.",
                                status_code=404)
        return FileResponse(file, filename=record.get("file_name") or file.name, content_disposition_type="inline")

    # Claims are not shown or edited in Settings (owner, 2026-10-22: "clutter").

    # --- Mode (Setup step 5) -----------------------------------------------------------------------

    @app.post("/settings/mode")
    async def mode(request: Request):
        form = await request.form()
        import approvals  # review mode's store (E6.T2): the database row first, then setup-state.json
        if form.get("mode") == approvals.AUTOMATIC and approvals.install_mode(root, home) == approvals.REVIEW:
            # E6.T4 (E6.T0 section 10): Review -> Automatic with messages waiting asks once, listing
            # exactly the messages counted; nothing is written until the user answers.
            shown = await run_in_threadpool(waiting_now)
            if shown:
                if not htmx(request):
                    return RedirectResponse("/settings?ask=switch#mode", status_code=303)
                return respond(request, "mode", {"switch_question": shown})
        try:
            approvals.set_install_mode(form.get("mode"), root=root, home=home)
        except approvals.ModeError:  # an unknown value: nothing written, the mode unchanged (P6)
            return respond(request, "mode", {"mode_error": "Choose Automatic or Review."})
        return respond(request, "mode", {"saved_mode": True})

    @app.post("/settings/account")
    async def account(request: Request):
        """Applications > "When a site needs an account" (E15.T6): saved on change, like Mode."""
        form = await request.form()
        import access_outcomes
        if form.get("account") not in access_outcomes.offered_settings():   # nothing written, the choice unchanged
            return respond(request, "mode", {"account_error": "Choose one of the options shown."})
        report = {}
        try:
            await run_in_threadpool(lambda: access_outcomes.set_install_account_setting(form.get("account"), root=root,
                                                                                         report=report))
        except sqlite3.DatabaseError as error:
            # Busy only when the database is held by a run right now (the test `change` below and the
            # dashboard's handler use); any other database error says the setting could not be read.
            held = isinstance(error, sqlite3.OperationalError) and ("locked" in str(error) or "busy" in str(error))
            return respond(request, "mode", {"account_error": BUSY if held else access_outcomes.UNREADABLE_WORDS})
        return respond(request, "mode", {"saved_account": True, "account_closed": access_outcomes.skip_saved_words(report)})

    def htmx(request):
        return request.headers.get("hx-request") == "true"

    def waiting_now():
        import approvals
        import dashboard
        import overview_page
        return overview_page.snapshot(paths.database(root),
                                      lambda database: [{"action_id": item["action_id"], "payload_hash": item["payload_hash"]}
                                                        for item in approvals.waiting(database)] if database is not None else [],
                                      lambda: dashboard.read_connection(root))

    def with_database(change):
        import dashboard
        try:
            database = dashboard.write_connection(root)
            try:
                return change(database)
            finally:
                database.close()
        except sqlite3.OperationalError as error:
            if "locked" in str(error) or "busy" in str(error):
                return None
            raise

    def mode_done(request, done, count, changed=0):
        if not htmx(request):
            return RedirectResponse("/settings?mode_done=%s&n=%d&changed=%d#mode" % (done, count, changed), status_code=303)
        return respond(request, "mode", {"mode_notice": mode_notice(done, count, changed)})

    @app.post("/settings/mode/release")
    async def mode_release(request: Request):
        """[Send them]: approve exactly the messages the question listed, then Automatic (one transaction)."""
        form = await request.form()
        import approvals
        shown = list(zip(form.getlist("action_id"), form.getlist("payload_hash")))
        result = await run_in_threadpool(with_database, lambda database: approvals.release_all(database, shown, home=home))
        if result is None:
            if not htmx(request):
                return RedirectResponse("/settings?mode_done=busy#mode", status_code=303)
            return respond(request, "mode", {"switch_question": [{"action_id": a, "payload_hash": h} for a, h in shown],
                                             "mode_error": BUSY})
        return mode_done(request, "released", len(result["released"]), len(result["changed"]))

    @app.post("/settings/mode/keep")
    async def mode_keep(request: Request):
        """[Keep for review]: only the mode changes; the waiting messages stay on Approvals."""
        import approvals
        result = await run_in_threadpool(with_database, lambda database: approvals.keep_for_review(database, home=home))
        if result is None:
            if not htmx(request):
                return RedirectResponse("/settings?mode_done=busy#mode", status_code=303)
            return respond(request, "mode", {"switch_question": await run_in_threadpool(waiting_now), "mode_error": BUSY})
        return mode_done(request, "kept", result["waiting"])

    @app.post("/settings/mode/stay")
    async def mode_stay(request: Request):
        """"Stay in Review": the question goes away and nothing changes (E6.T4 review 6)."""
        return mode_done(request, "stayed", 0)

    # --- Answers kept from Approvals (E6.T4; owner, 2026-10-22, "a") ----------------------------------
    # Each answer's Save and Remove swap that answer alone (htmx), so unsaved Profile edits stay
    # (review 13); without JavaScript the page comes back at the list.

    def kept_fragment(key, notice, oob=False):
        answer = dict(setup_steps.owner_answers(home)).get(key)
        over = setup_steps.kept_overrides(home)[1]
        return templates.get_template("settings_kept_answer.html").render(key=key, answer=answer, notice=notice, over=over, oob=oob,
                                                                          status=setup_steps.kept_status(home),
                                                                          companies=kept_companies(root, [key]))

    def kept_answer(request, key, notice):
        if not htmx(request):
            return RedirectResponse("/settings#answers", status_code=303)
        return HTMLResponse(kept_fragment(key, notice))

    @app.post("/settings/answers/use-setup")
    async def kept_answer_use_setup(request: Request):
        """[Use this value] on a Profile and search field whose kept Approvals answer was in force
        instead (E6.T4 A3): the kept answer is removed, so the field's value counts again. Only the
        note and the kept answer are swapped, so unsaved Profile edits stay."""
        form = await request.form()
        key = form.get("key") or ""
        semantic = (dict(setup_steps.owner_answers(home)).get(key) or {}).get("semantic")
        removed = await run_in_threadpool(setup_steps.remove_owner_answer, key, home)
        if not htmx(request):
            return RedirectResponse("/settings#profile", status_code=303)
        # Show what is actually in force now (E6.T4 item 4, owner: "show the one now in force"): an
        # older kept answer for the same question may take over; only with none left is the Profile
        # and search value used.
        by_field = setup_steps.kept_overrides(home)[0]
        now = next((entry for entries in by_field.values() for entry in entries if entry["semantic"] == semantic), None)
        if now is not None:
            parts = [templates.get_template("settings_kept_override.html").render(o=now,
                     notice="Your answer on Approvals was removed. An earlier answer you gave there is used now, not this value."),
                     kept_fragment(now["key"], None, oob=True)]
            removed_notice = "Removed. An earlier answer you gave on Approvals is used now."
        else:
            parts = ['<div class="kept-override"><p class="note note-success" role="status">%s</p></div>'
                     % ("Now using this value. Your answer on Approvals was removed." if removed
                        else "That answer was already removed; this value is in use.")]
            removed_notice = "Removed. The value in Profile and search is used instead."
        return HTMLResponse(parts[0] + kept_fragment(key, removed_notice if removed else None, oob=True) + "".join(parts[1:]))

    @app.post("/settings/answers/change")
    async def kept_answer_change(request: Request):
        form = await request.form()
        key = form.get("key") or ""
        changed = await run_in_threadpool(setup_steps.change_owner_answer, key, form.get("value"), home)
        return kept_answer(request, key, "Saved the answer." if changed else "Write an answer (Yes or No for a yes/no one, one of the options for a question that had them), or remove it.")

    @app.post("/settings/answers/remove")
    async def kept_answer_remove(request: Request):
        form = await request.form()
        key = form.get("key") or ""
        removed = await run_in_threadpool(setup_steps.remove_owner_answer, key, home)
        return kept_answer(request, key, "Removed. The next application that needs this asks you again on Approvals."
                           if removed else "That answer was already removed.")

    # --- Progress counts (E12.T2, `progress_share`) ---------------------------------------------------

    @app.post("/settings/progress")
    async def share_progress(request: Request):
        form = await request.form()
        await run_in_threadpool(progress_share.set_enabled, form.get("enabled") == "on", home)
        return await run_in_threadpool(respond, request, "license")

    # --- Desktop notifications (E15.T3, `desktop_alerts`) ----------------------------------------------

    @app.post("/settings/notifications")
    async def desktop_notifications(request: Request):
        form = await request.form()
        await run_in_threadpool(desktop_alerts.set_enabled, form.get("enabled") == "on", home)
        return await run_in_threadpool(respond, request, "login")

    # --- Start at login (Setup step 9, E5.T2) --------------------------------------------------------

    @app.post("/settings/login")
    async def login(request: Request):
        form = await request.form()
        await run_in_threadpool(setup_steps.start_at_login, form.get("enabled") == "on", home)
        return await run_in_threadpool(respond, request, "login")  # status may ask the OS (L8)

    # --- Connections (Setup steps 2, 6, 7, 8): each action swaps only its own part (T6) -----------

    def resume_unlocked_changed(before):
        return ("resume",) if setup_steps.progress(home)["locked"].get(setup_steps.NUMBER["resume"]) != before else ()

    @app.post("/settings/openrouter")
    async def openrouter_replace(request: Request):
        # Settings only (owner, "sure"): when OpenRouter refuses the new key, the previous key is
        # put back and stays in use; the refused key stays in its (hidden) box to be fixed.
        form = await request.form()
        typed = form.get("key") if isinstance(form.get("key"), str) else ""
        to_file = form.get("to_file") == "1"
        previous = _openrouter_key(home)
        locked = setup_steps.progress(home)["locked"].get(setup_steps.NUMBER["resume"])
        state = await run_in_threadpool(setup_steps.save_and_test_openrouter, typed, config, home, None, to_file)
        if state.get("keychain_refused"):   # KR3/KC2: nothing saved or recorded; the typed key stays in its box
            return respond(request, "openrouter", {"openrouter_box": typed, "keychain_notice": state["keychain_refused"]})
        if state.get("license_key_notice"):   # S2: nothing saved, sent or recorded; the saved key stays in use
            return respond(request, "openrouter", {"license_key_notice": say(state["license_key_notice"])})
        saved = state["steps"]["openrouter"]
        if saved["status"] == "failed" and previous and _openrouter_key(home) != previous:
            try:
                setup_steps._save_key("openrouter", previous, home, to_file)
            except OSError:
                pass   # the store stopped answering: the refused key stays saved and says so below
            setup_steps.record(home, "openrouter", "failed", saved["message"] + " " + KEY_KEPT)
        return respond(request, "openrouter", {"openrouter_box": typed} if saved["status"] == "failed" else None,
                       also=resume_unlocked_changed(locked))

    @app.post("/settings/openrouter/test")
    async def openrouter_test(request: Request):
        if setup_steps.keys_waiting(home):   # KC3: never "no key saved" while the keychain waits
            return respond(request, "openrouter")
        stored = _openrouter_key(home)
        locked = setup_steps.progress(home)["locked"].get(setup_steps.NUMBER["resume"])
        if not stored:
            setup_steps.record(home, "openrouter", "failed", "No OpenRouter key is saved yet. Paste yours below and "
                               "click Save and test.")
        else:
            await run_in_threadpool(setup_steps.test_saved_openrouter, config, home)   # S2: a saved SD- key is recorded as failed
        return respond(request, "openrouter", also=resume_unlocked_changed(locked))

    # U1 3g: the engine choice (a switch swaps the whole AI part) and Claude's sign-in.
    @app.post("/settings/engine")
    async def engine_choice(request: Request):
        form = await request.form()
        state = await run_in_threadpool(setup_steps.choose_engine, form.get("engine"), home)
        if setup_steps.chosen_engine(state) == "claude":
            await run_in_threadpool(setup_steps.check_claude, home)
        elif setup_steps.chosen_engine(state) == "antigravity":   # U1 4: also adds the A1 allow rules
            await run_in_threadpool(setup_steps.check_antigravity, home)
        return respond(request, "engine")

    @app.post("/settings/antigravity")
    def antigravity_check(request: Request):
        setup_steps.check_antigravity(home)
        return respond(request, "antigravity")

    @app.post("/settings/antigravity/models")
    async def antigravity_models(request: Request):   # M2: the user's own models
        form = await request.form()
        await run_in_threadpool(setup_steps.choose_antigravity_models, form.get("main"), form.get("read"), home)
        return respond(request, "antigravity")

    @app.post("/settings/claude")
    def claude_check(request: Request):
        setup_steps.check_claude(home)
        return respond(request, "claude")

    @app.post("/settings/claude/auth")
    async def claude_auth(request: Request):
        form = await request.form()
        await run_in_threadpool(setup_steps.choose_claude_auth, form.get("choice"), home)
        return respond(request, "claude")

    @app.post("/settings/claude/key")
    async def claude_key(request: Request):
        form = await request.form()
        typed = form.get("key") if isinstance(form.get("key"), str) else ""
        state = await run_in_threadpool(setup_steps.save_claude_key, typed, home, form.get("to_file") == "1")
        return respond(request, "claude", {"keychain_notice": state["keychain_refused"]} if state.get("keychain_refused") else None)

    @app.post("/settings/claude/key/remove")
    async def claude_key_remove(request: Request):
        state = await run_in_threadpool(setup_steps.remove_claude_key, home)
        return respond(request, "claude", {"keychain_notice": state["keychain_refused"]} if state.get("keychain_refused") else None)

    @app.post("/settings/codex")
    def codex(request: Request):
        setup_steps.check_codex(home)
        return respond(request, "codex")

    # E0.T8: Sign in with ChatGPT or an OpenAI API key, as in Setup step 6.
    @app.post("/settings/codex/auth")
    async def codex_auth(request: Request):
        form = await request.form()
        await run_in_threadpool(setup_steps.choose_codex_auth, form.get("choice"), config, home)
        return respond(request, "codex")

    @app.post("/settings/codex/key")
    async def codex_key(request: Request):
        # AK1: the new key is tested before it is written, so a refused one never replaces the key in
        # use; it stays in its (hidden) box to be fixed, never typed again.
        form = await request.form()
        typed = form.get("key") if isinstance(form.get("key"), str) else ""
        previous = _openai_key(home)
        state = await run_in_threadpool(setup_steps.save_and_test_openai, typed, config, home, None, None,
                                        form.get("to_file") == "1")
        if state.get("keychain_refused"):   # KR3/KC2: nothing saved or recorded; the typed key stays in its box
            return respond(request, "codex", {"openai_box": typed, "keychain_notice": state["keychain_refused"]})
        saved = state["steps"]["codex"]
        failed = saved["status"] == "failed" and _openai_key(home) != typed.strip()
        if failed and previous:
            setup_steps.record(home, "codex", "failed", saved["message"] + " " + KEY_KEPT)
        return respond(request, "codex", {"openai_box": typed} if failed else None)

    @app.post("/settings/codex/key/test")
    async def codex_key_test(request: Request):
        await run_in_threadpool(setup_steps.test_saved_openai, config, home)
        return respond(request, "codex")

    @app.post("/settings/codex/key/remove")
    async def codex_key_remove(request: Request):
        state = await run_in_threadpool(setup_steps.remove_openai_key, home)
        if state.get("keychain_refused"):   # A5: nothing removed
            return respond(request, "codex", {"keychain_notice": state["keychain_refused"]})
        return respond(request, "codex")

    @app.get("/settings/linkedin/status")
    def linkedin_status(request: Request):
        if request.query_params.get("after") != "done":   # after Done: what Done recorded, not a new read (dashboard.py)
            setup_steps.linkedin_status(home, relay_url)
        response = respond(request, "linkedin")
        response.headers["HX-Retarget"] = "#connection-linkedin"
        response.headers["HX-Reswap"] = "outerHTML"
        return response

    @app.post("/settings/linkedin/{kind}")
    def linkedin_connect(request: Request, kind: str):
        # E18: the same actions as Setup's LinkedIn step (dashboard.py).
        import linkedin_connection
        if kind == "open":
            shown = linkedin_connection.sign_in_view()   # the live view, inside the row; else the window as before
            if shown:
                return respond(request, "linkedin", {"live_view": shown})
            linkedin_connection.browser_opened(home, browser.open())
        elif kind in ("connect", "reconnect"):
            linkedin_connection.connect(home, relay_url)
        else:
            return HTMLResponse("No such action.", status_code=404)
        return respond(request, "linkedin")

    @app.post("/settings/browser/{action}")
    def browser_action(request: Request, action: str):
        if action == "open":
            status, message = setup_steps.BROWSER_OPEN_MESSAGES[browser.open()]
            setup_steps.record(home, "browser", status, message)
        elif action == "check":   # round 2 (parity with Setup): [Check again] after installing Chrome
            if not setup_steps.chrome_path():
                setup_steps.record(home, "browser", "failed", "Yoursidedoor needs Google Chrome. Install it, then click Check again.")
            else:
                setup_steps.record(home, "browser", "not_started", "Google Chrome is installed.")
        elif action == "done":
            # Round 1 (17, owner 2026-11-08): [I'm done] closes the browser and runs the email check under
            # the same hold, as Setup's does, once nothing else is missing (email_needs).
            locked = setup_steps.email_locked(setup_steps.load_state(home))
            def finish():
                setup_steps.browser_closed(home)
                if not email_needs():
                    setup_steps.run_email_check(home)
                return "checked"   # None means the hold was busy
            if browser.close(then=finish) is None:
                setup_steps.browser_closed(home)
                if not email_needs():   # round 2 (3): only a due check is "busy"
                    setup_steps.record(home, "email", "failed", setup_steps.BUSY_LINE)
            changed = setup_steps.email_locked(setup_steps.load_state(home)) != locked
            needs = email_needs()
            return respond(request, "browser", {"email_needs": needs} if needs else None,
                           also=("webmail", "profile") if changed else ())
        else:
            return HTMLResponse("No such action.", status_code=404)
        return respond(request, "browser")

    @app.post("/settings/webmail")
    async def webmail(request: Request):
        form = await request.form()
        label = form.get("webmail") if isinstance(form.get("webmail"), str) else ""
        url = form.get("webmail_url") if isinstance(form.get("webmail_url"), str) else ""
        return await run_in_threadpool(webmail_save, request, label, url)   # round 2 (1): never on the event loop

    def webmail_save(request, label, url):
        state = setup_steps.webmail_choice(label, url, home)
        # Round 2 (parity with Setup): once the browser is signed in and closed, a picked webmail is checked.
        checked = state["steps"].get("webmail", {}).get("status") == "done" and not setup_steps.email_locked(state) \
            and state["steps"].get("browser", {}).get("status") == "done" and not browser.is_open() and not email_needs()
        if checked and browser.close(then=lambda: setup_steps.run_email_check_if_still_due(home) or "skipped") is None:
            setup_steps.record(home, "email", "failed", setup_steps.BUSY_LINE)
        # A refused save keeps the posted pick and address in their boxes (T5).
        return respond(request, "webmail", {"webmail_posted": True, "webmail_pick": label, "webmail_url": url,
                                            "webmail_saved_now": True}, also=("browser",))   # round 3 (3)

    def email_needs():
        """What the email check (Setup step 8, B4: after steps 4 and 6) still needs, as (label, link). The browser
        being open is not missing: the check closes it first and runs under its hold."""
        progress = setup_steps.progress(home)
        state, done = progress["state"], progress["done"]
        profile = setup_steps.NUMBER["profile"]
        needs = [EMAIL_NEEDS[profile]] if not done[profile] else []
        if not done[6]:   # U1 3g G6: the chosen engine, named as Setup names its step (round 3, 10)
            needs.append(ENGINE_NEED)
        if not state.get("webmail"):
            needs.append(EMAIL_NEEDS["webmail"])
        if state["steps"].get("browser", {}).get("status") != "done" and not browser.is_open():
            needs.append(EMAIL_NEEDS[8])
        return needs

    @app.post("/settings/email")
    def email_check(request: Request):
        needs = email_needs()
        if needs:
            return respond(request, "browser", {"email_needs": needs})
        locked = setup_steps.email_locked(setup_steps.load_state(home))
        # [Check again]: closes the dashboard's own browser first and checks under its hold, or
        # takes the browser lock fresh (busy: nothing happens) - Setup step 8's lock rule.
        if browser.close(then=lambda: setup_steps.run_email_check(home)) is None:
            setup_steps.record(home, "email", "failed", setup_steps.BUSY_LINE)
        # A first pass locks the email and the webmail: those parts change too.
        changed = setup_steps.email_locked(setup_steps.load_state(home)) != locked
        return respond(request, "browser", also=("webmail", "profile") if changed else ())

    # --- License (Setup step 1) --------------------------------------------------------------------

    async def activate(request, key, to_file=False):
        had_key = bool(setup_steps.license_key(home))
        state = await run_in_threadpool(setup_steps.activate_license, key, home, relay_url, None, to_file)
        if state.get("keychain_refused"):   # KC2: nothing saved or recorded; the typed key stays in its box
            return respond(request, "license", {"key_box": key if isinstance(key, str) else "",
                                                "keychain_notice": state["keychain_refused"]})
        await run_in_threadpool(_sync_license_pause, root, home)  # E8.T3: a new key resumes at once
        if setup_steps.license_done(home):  # a newly active key: read LinkedIn again at once
            await run_in_threadpool(setup_steps.linkedin_status, home, relay_url)
        refused = state["steps"]["license"]["status"] == "failed"
        # LinkedIn depends on the license: send it along when it changed (T4).
        also = ("linkedin",) if not refused or bool(setup_steps.license_key(home)) != had_key else ()
        # A refused key stays in its (hidden) box so it can be fixed without pasting it again.
        return respond(request, "license", {"key_box": key if isinstance(key, str) else ""} if refused else None,
                       also=also)

    @app.post("/settings/license/check")
    async def license_check(request: Request):
        # E13 P1: [Check again] in Settings > License: one heartbeat (license_clock.check_now), then
        # the section, the banners and the chip in place, like [Activate].
        import license_clock
        result = await run_in_threadpool(license_clock.check_now, home, relay_url)
        await run_in_threadpool(_sync_license_pause, root, home)
        return respond(request, "license", {"check_message": license_clock.check_message(result, license_clock.view(home))})

    @app.post("/settings/license/activate")
    async def license_activate(request: Request):
        if setup_steps.keys_waiting(home):   # KC3: never "no key saved" while the keychain waits
            return respond(request, "license")
        key = setup_steps.license_key(home)
        if not key:
            setup_steps.record(home, "license", "failed", "No license key is saved yet. Paste yours below and click "
                               "Activate.")
            return respond(request, "license")
        return await activate(request, key)

    @app.post("/settings/keys/remove")
    async def keys_remove(request: Request):
        # A5: "Remove Sidedoor's saved keys from this computer": the keychain items first, then
        # any file; a refused delete leaves everything as it was and says so.
        try:
            await run_in_threadpool(credentials.remove_all, setup_steps._home(home))
        except OSError:
            return respond(request, "license", {"keys_removed": KEYS_NOT_REMOVED})
        (setup_steps._home(home) / setup_steps.OPENROUTER_TESTED_FILE).unlink(missing_ok=True)
        setup_steps.record(home, "openrouter", "failed", KEYS_REMOVED_OPENROUTER)
        await run_in_threadpool(_sync_license_pause, root, home)
        return respond(request, "license", {"keys_removed": KEYS_REMOVED}, also=("connections",))

    @app.post("/settings/license/change")
    async def license_change(request: Request):
        form = await request.form()
        return await activate(request, form.get("key"), form.get("to_file") == "1")
