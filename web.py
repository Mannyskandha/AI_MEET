"""Daily team mail: members write their work, Gemini turns it into mail sent by each team's configured account."""
import hashlib
import hmac
import os
import re
import secrets
import time
import uuid
from base64 import urlsafe_b64encode
from html import escape

from cryptography.fernet import Fernet, InvalidToken
from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for

import report as reports
from mailer import Gmail, NotSent, SendUncertain
from store import Store, today

MAX_WORK = 8000
UNDO_SECONDS = 20  # how long a mail waits before it really goes, so it can be undone


def progress(names, submissions, mail):
    """Who wrote today, who is covered by someone else's note, and who is still missing."""
    named = reports.covered(mail["content"]) if mail else set()
    return {"submitted": [m for m in names if m in submissions],
            "covered": [m for m in names if m not in submissions and m in named],
            "waiting": [m for m in names if m not in submissions and m not in named]}


def create_app(config, store, gmail, generate=reports.generate, undo_seconds=UNDO_SECONDS, extend=reports.extend):
    # Vercel serves public/ itself; on this computer Flask serves the same files.
    app = Flask(__name__, static_folder="public/static", static_url_path="/static")
    app.config.update(SECRET_KEY=config["secret_key"], SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=512 * 1024)
    encryption_key = urlsafe_b64encode(
        hashlib.sha256(b"daily-team-mail-sender:" + config["secret_key"].encode()).digest())
    credential_cipher = Fernet(encryption_key)
    members = [m["name"] for m in config["members"]]

    def sender_for_team(team_id):
        credentials = store.team_sender(team_id)
        if not credentials:
            return gmail
        try:
            password = credential_cipher.decrypt(credentials["password_encrypted"].encode()).decode()
        except InvalidToken as e:
            raise RuntimeError("The saved sender credentials cannot be decrypted. Update the team's sender settings.") from e
        return Gmail(credentials["sender_email"], password)

    @app.before_request
    def check_access():
        if request.method == "POST":
            token = session.get("csrf", "")
            if not token or not hmac.compare_digest(token.encode(), request.form.get("csrf", "").encode()):
                abort(400, "Your session expired. Go back, reload the page and try again.")
        if session.get("team_id"):
            g.team = store.team(session["team_id"])
            g.team_member = store.team_member(session["team_id"], session.get("email", ""))
            if not g.team or not g.team_member:
                session.clear()
        if request.endpoint not in ("login", "static", "create_team") and not (
                session.get("team_id") and g.get("team_member")) and session.get("name") not in members:
            return redirect(url_for("login"))

    @app.context_processor
    def common():
        session.setdefault("csrf", secrets.token_urlsafe(24))
        team_name = g.team["name"] if g.get("team") else config["team_name"]
        return {"csrf": session["csrf"], "team_name": team_name}

    @app.after_request
    def headers(response):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline';"
            " frame-ancestors 'none'; form-action 'self'")
        response.headers["Cache-Control"] = "no-store"
        return response

    def current_mail(date):
        """The mail for this date, only if it covers everything submitted so far."""
        return store.day(date)["mail"]

    def write_mail(date):
        day = store.day(date)
        submissions = day["submissions"]
        if not submissions or day["mail"]:
            return
        try:
            result = generate({m: s["work"] for m, s in submissions.items()}, members)
            # Not saved if someone else submitted meanwhile: their own submission writes the newer mail.
            store.save_mail(date, reports.new_content(result, date, config), store.source_hash(submissions))
        except reports.GenerationError as e:
            flash(f"The mail was not updated. {e}", "error")

    def take_update(name, load, save_work, rewrite, source_hash, save_mail, names):
        """Save a member's note from the form, then bring the mail up to date.

        Add, and a member's first note, put only the new text into the mail, so the rest of the mail keeps its words
        and any edits. Update replaces the member's note, so the whole mail is written again.
        """
        work = request.form.get("work", "").replace("\r\n", "\n").strip()
        day = load()
        mine = day["submissions"].get(name)
        adding = request.form.get("action") == "add" and mine
        full = f"{mine['work']}\n\n{work}" if adding else work
        if not work or len(full) > MAX_WORK:
            flash(f"Write your work in 1 to {MAX_WORK:,} characters." if not adding else
                  f"There is no room to add this: your work for today can be at most {MAX_WORK:,} characters.", "error")
            return
        if mine and full == mine["work"]:
            return rewrite()  # nothing new; this only writes a mail that is missing
        save_work(full)
        if not day["mail"] or (mine and not adding):
            return rewrite()
        # The work the new mail covers. If anyone else's work differs from this when it is saved, it is not saved.
        seen = source_hash({**day["submissions"], name: {"work": full}})
        try:
            content = extend(day["mail"]["content"], {name: work}, names)
        except reports.GenerationError as e:
            return flash(f"The mail was not updated. {e}", "error")
        if not save_mail(content, seen):  # someone else changed their work meanwhile, so write it all with theirs
            rewrite()

    def edit(load, save, back):
        mail = load()["mail"]
        if not mail or mail["source_hash"] != request.form.get("mail"):
            flash("Not saved: the team's work changed after you opened the page. Check the latest mail.", "error")
        else:
            content = reports.edited(mail["content"], request.form)
            if not content["rows"]:
                flash("Not saved: the mail needs at least one project.", "error")
            elif save(mail["source_hash"], content):
                flash("Your changes to the mail are saved.", "success")
            else:
                flash("Not saved: the mail is being sent or was already sent.", "error")
        return redirect(url_for(back))

    def reset(load, write, save, clear, back):
        """Write the mail again from everyone's work, dropping edits, or clear the whole day."""
        seen, day = request.form.get("mail", ""), load()
        if not day["mail"] or day["mail"]["source_hash"] != seen:
            flash("Not reset: the team's work changed after you opened the page. Check the latest mail.", "error")
        elif request.form.get("what") == "all":
            if clear(seen):
                flash("Today's mail and everyone's updates are cleared.", "success")
            else:
                flash("Not cleared: the work changed or the mail is being sent.", "error")
        else:
            try:  # the current mail stays until the new one is ready
                if save(seen, write(day["submissions"])):
                    flash("The mail is written again from everyone's updates.", "success")
                else:
                    flash("Not reset: the work changed, or the mail is being sent or was already sent.", "error")
            except reports.GenerationError as e:
                flash(f"The mail was not reset. {e}", "error")
        return redirect(url_for(back))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            raw_code = request.form.get("code", "").strip()
            code = raw_code.encode()
            for m in config["members"]:
                if hmac.compare_digest(code, m["code"].encode()):
                    session.clear()
                    session["name"] = m["name"]
                    return redirect(url_for("home"))
            member = store.authenticate_team_member(hashlib.sha256(raw_code.encode()).hexdigest())
            if member:
                session.clear()
                session["team_id"] = member["team_id"]
                session["email"] = member["email"]
                session["name"] = member["name"]
                return redirect(url_for("team_home"))
            flash("That access code is not recognised.", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/", methods=["GET", "POST"])
    def home():
        if session.get("team_id"):
            return redirect(url_for("team_home"))
        date = today()
        if request.method == "POST":
            take_update(session["name"], lambda: store.day(date),
                        lambda work: store.save_submission(date, session["name"], work), lambda: write_mail(date),
                        store.source_hash, lambda content, seen: store.save_mail(date, content, seen), members)
            return redirect(url_for("home"))
        data = store.day(date)
        submissions, mail, sends = data["submissions"], data["mail"], data["sends"]
        mine = submissions.get(session["name"])
        this = next((s for s in sends if mail and s["source_hash"] == mail["source_hash"]), None)
        return render_template(
            "home.html", day=reports.long_date(date), work=mine["work"] if mine else "", max_work=MAX_WORK,
            **progress(members, submissions, mail), mail=mail, html=reports.render_html(mail["content"], editable=True) if mail else "", recipient=config["manager_email"],
            sender=gmail.address if gmail.connected else "", this=this, undo_seconds=undo_seconds,
            earlier=next((s for s in sends if s["status"] == "sent" and s is not this), None))

    @app.post("/write")
    def write():
        if session.get("team_id"):
            return redirect(url_for("team_write"))
        write_mail(today())
        return redirect(url_for("home"))

    @app.post("/edit")
    def edit_mail():
        if session.get("team_id"):
            return redirect(url_for("team_home"))
        date = today()
        return edit(lambda: store.day(date), lambda seen, content: store.edit_mail(date, seen, content), "home")

    @app.post("/reset")
    def reset_mail():
        if session.get("team_id"):
            return redirect(url_for("team_home"))
        date = today()

        def write(submissions):
            result = generate({m: s["work"] for m, s in submissions.items()}, members)
            return reports.new_content(result, date, config)
        return reset(lambda: store.day(date), write, lambda seen, content: store.edit_mail(date, seen, content),
                     lambda seen: store.clear_day(date, seen), "home")

    @app.post("/send")
    def send():
        """Send the previewed mail from the configured account for this legacy team."""
        if session.get("team_id"):
            return redirect(url_for("team_home"))
        date, seen = today(), request.form.get("mail", "")
        if not gmail.connected:
            flash("The sending account is not set up yet. See README, step 3.", "error")
            return redirect(url_for("home"))
        recipient = config["manager_email"]
        content = store.claim_send(date, seen, session["name"], gmail.address, recipient, "checked" in request.form)
        if not content:
            flash("Not sent: the mail changed, or someone already sent it. Check the latest status below.", "error")
            return redirect(url_for("home"))
        # Gmail cannot take a mail back, so it waits here first. Undo, from any page, stops it during this time.
        time.sleep(undo_seconds)
        if not store.start_send(date, seen):
            return redirect(url_for("home"))
        try:
            gmail.send(config["team_name"], recipient, content["subject"], reports.render_text(content),
                       reports.render_html(content))
            store.finish_send(date, seen, "sent")
        except NotSent as e:
            store.finish_send(date, seen, "failed", str(e))
        except Exception as e:
            app.logger.exception("Sending did not finish cleanly")
            store.finish_send(date, seen, "unsure", str(e))
        return redirect(url_for("home"))

    @app.post("/undo")
    def undo():
        if session.get("team_id"):
            return redirect(url_for("team_home"))
        if not store.undo_send(today(), request.form.get("mail", ""), session["name"]):
            flash("Too late to undo: the mail has already gone to Gmail.", "error")
        return redirect(url_for("home"))

    @app.get("/compose")
    def compose():
        """Open the mail in Gmail, unless it changed after this person's page was loaded."""
        if session.get("team_id"):
            return redirect(url_for("team_compose", **request.args))
        mail = current_mail(today())
        if not mail or mail["source_hash"] != request.args.get("mail"):
            flash("The team's work changed after you opened the page. Check the latest mail here, then send it.", "error")
            return redirect(url_for("home"))
        # copied=1: the browser has the table ready to paste, so the message is left empty for it.
        return redirect(reports.gmail_link(config["manager_email"], mail["content"], "copied" in request.args))

    def valid_email(value):
        return len(value) <= 254 and bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value))

    def valid_label(value):
        return bool(value) and len(value) <= 100 and not any(ord(char) < 32 for char in value)

    def invite(recipient, name, team, code, sender_account):
        base_url = os.environ.get("APP_BASE_URL", "").strip()
        if not base_url:
            deployment = os.environ.get("VERCEL_URL", "").strip()
            base_url = f"https://{deployment}" if deployment else "http://localhost:8000"
        login_url = base_url.rstrip("/") + url_for("login")
        subject = f"Join {team['name']} on StandupMail"
        text = (f"Hello {name},\n\nYou have been invited to join {team['name']}.\n"
                f"Sign in at {login_url} with this access code:\n\n{code}\n")
        html = (f"<p>Hello {escape(name)},</p><p>You have been invited to join "
                f"{escape(team['name'])}.</p><p><a href=\"{escape(login_url, quote=True)}\">Sign in</a> "
                f"with this access code:</p><p><b>{escape(code)}</b></p>")
        sender_account.send(team["name"], recipient, subject, text, html)

    @app.route("/teams/create", methods=["GET", "POST"])
    def create_team():
        if request.method == "GET":
            return render_template("create_team.html")

        name = request.form.get("team_name", "").strip()
        owner_name = request.form.get("owner_name", "").strip()
        owner_email = request.form.get("owner_email", "").strip().lower()
        manager_name = request.form.get("manager_name", "").strip()
        manager_email = request.form.get("manager_email", "").strip().lower()
        sender_email = request.form.get("sender_email", "").strip().lower()
        sender_password = request.form.get("sender_app_password", "").strip()
        if not valid_label(name) or not valid_label(owner_name) \
                or not valid_email(owner_email) or not valid_label(manager_name) \
                or not valid_email(manager_email) or not valid_email(sender_email) \
                or not re.fullmatch(r"[A-Za-z]{16}", "".join(sender_password.split())):
            flash("Enter valid team, member, manager and sender details. The sender needs a 16-letter Google App Password.",
                  "error")
            return redirect(url_for("create_team"))
        sender_password = "".join(sender_password.split())

        invite_names = request.form.getlist("member_name")
        invite_emails = request.form.getlist("member_email")
        invitees = []
        seen = {owner_email}
        seen_names = {owner_name.casefold()}
        for index in range(max(len(invite_names), len(invite_emails))):
            member_name = invite_names[index].strip() if index < len(invite_names) else ""
            member_email = invite_emails[index].strip().lower() if index < len(invite_emails) else ""
            if not member_name and not member_email:
                continue
            if not valid_label(member_name) or not valid_email(member_email) \
                    or member_email in seen or member_name.casefold() in seen_names:
                flash("Each teammate needs a unique name and a valid, unique email address.", "error")
                return redirect(url_for("create_team"))
            seen.add(member_email)
            seen_names.add(member_name.casefold())
            invitees.append((member_name, member_email, secrets.token_urlsafe(18)))
        if len(invitees) > 50:
            flash("A team can have at most 50 invited members.", "error")
            return redirect(url_for("create_team"))

        team_id = uuid.uuid4().hex
        owner_code = secrets.token_urlsafe(18)
        store.create_team(team_id, name, manager_name, manager_email, owner_email, owner_name,
                          hashlib.sha256(owner_code.encode()).hexdigest(), sender_email,
                          credential_cipher.encrypt(sender_password.encode()).decode())
        team = store.team(team_id)
        sender_account = Gmail(sender_email, sender_password)
        invite_results = [(owner_name, owner_email, owner_code), *invitees]
        failed_invites = []
        for member_name, member_email, code in invite_results[1:]:
            store.add_team_member(team_id, member_email, member_name, hashlib.sha256(code.encode()).hexdigest())
        for member_name, member_email, code in invite_results:
            try:
                invite(member_email, member_name, team, code, sender_account)
            except (NotSent, SendUncertain) as e:
                app.logger.warning("Team invitation to %s could not be sent: %s", member_email, str(e)[:200])
                failed_invites.append({"name": member_name, "email": member_email, "code": code})

        session.clear()
        session["team_id"] = team_id
        session["email"] = owner_email
        session["name"] = owner_name
        g.team = team
        g.team_member = store.team_member(team_id, owner_email)
        return render_template("team_created.html", team=team, owner_code=owner_code,
                               failed_invites=failed_invites)

    def team_write_mail(team_id, date):
        day = store.team_day(team_id, date)
        submissions = day["submissions"]
        if not submissions or day["mail"]:
            return
        team_members = store.team_members(team_id)
        team_config = {"team_name": g.team["name"], "manager_name": g.team["manager_name"]}
        try:
            result = generate({m: s["work"] for m, s in submissions.items()},
                              [m["name"] for m in team_members])
            store.save_team_mail(team_id, date, reports.new_content(result, date, team_config),
                                 store.team_source_hash(team_id, submissions))
        except reports.GenerationError as e:
            flash(f"The mail was not updated. {e}", "error")

    @app.route("/team", methods=["GET", "POST"])
    def team_home():
        team_id = session.get("team_id")
        if not team_id:
            return redirect(url_for("home"))
        date = today()
        team_members = store.team_members(team_id)
        names = [m["name"] for m in team_members]
        if request.method == "POST":
            take_update(session["name"], lambda: store.team_day(team_id, date),
                        lambda work: store.save_team_submission(team_id, date, session["name"], work),
                        lambda: team_write_mail(team_id, date),
                        lambda submissions: store.team_source_hash(team_id, submissions),
                        lambda content, seen: store.save_team_mail(team_id, date, content, seen), names)
            return redirect(url_for("team_home"))

        data = store.team_day(team_id, date)
        submissions, mail, sends = data["submissions"], data["mail"], data["sends"]
        mine = submissions.get(session["name"])
        this = next((s for s in sends if mail and s["source_hash"] == mail["source_hash"]), None)
        sender_account = sender_for_team(team_id)
        return render_template(
            "team_home.html", day=reports.long_date(date), work=mine["work"] if mine else "",
            max_work=MAX_WORK, **progress(names, submissions, mail), mail=mail,
            html=reports.render_html(mail["content"], editable=True) if mail else "",
            recipient=g.team["manager_email"],
            sender=sender_account.address if sender_account.connected else "",
            this=this, undo_seconds=undo_seconds,
            earlier=next((s for s in sends if s["status"] == "sent" and s is not this), None),
            is_owner=g.team_member["role"] == "owner")

    @app.post("/team/write")
    def team_write():
        team_write_mail(session["team_id"], today())
        return redirect(url_for("team_home"))

    @app.post("/team/edit")
    def team_edit_mail():
        team_id, date = session["team_id"], today()
        return edit(lambda: store.team_day(team_id, date),
                    lambda seen, content: store.edit_team_mail(team_id, date, seen, content), "team_home")

    @app.post("/team/reset")
    def team_reset_mail():
        team_id, date = session["team_id"], today()

        def write(submissions):
            result = generate({m: s["work"] for m, s in submissions.items()},
                              [m["name"] for m in store.team_members(team_id)])
            return reports.new_content(result, date, {"team_name": g.team["name"], "manager_name": g.team["manager_name"]})
        return reset(lambda: store.team_day(team_id, date), write,
                     lambda seen, content: store.edit_team_mail(team_id, date, seen, content),
                     lambda seen: store.clear_team_day(team_id, date, seen), "team_home")

    @app.post("/team/send")
    def team_send():
        team_id, date = session["team_id"], today()
        seen = request.form.get("mail", "")
        sender_account = sender_for_team(team_id)
        if not sender_account.connected:
            flash("This team needs a sender email and Google App Password. Ask the team creator to update sender settings.",
                  "error")
            return redirect(url_for("team_home"))
        recipient = g.team["manager_email"]
        content = store.claim_team_send(team_id, date, seen, session["name"], sender_account.address, recipient,
                                        "checked" in request.form)
        if not content:
            flash("Not sent: the mail changed, or someone already sent it. Check the latest status below.", "error")
            return redirect(url_for("team_home"))
        time.sleep(undo_seconds)
        if not store.start_team_send(team_id, date, seen):
            return redirect(url_for("team_home"))
        try:
            sender_account.send(g.team["name"], recipient, content["subject"], reports.render_text(content),
                                reports.render_html(content))
            store.finish_team_send(team_id, date, seen, "sent")
        except NotSent as e:
            store.finish_team_send(team_id, date, seen, "failed", str(e))
        except SendUncertain as e:
            app.logger.exception("Sending did not finish cleanly")
            store.finish_team_send(team_id, date, seen, "unsure", str(e))
        return redirect(url_for("team_home"))

    @app.post("/team/undo")
    def team_undo():
        if not store.undo_team_send(session["team_id"], today(), request.form.get("mail", ""), session["name"]):
            flash("Too late to undo: the mail has already gone to Gmail.", "error")
        return redirect(url_for("team_home"))

    @app.get("/team/compose")
    def team_compose():
        mail = store.team_day(session["team_id"], today())["mail"]
        if not mail or mail["source_hash"] != request.args.get("mail"):
            flash("The team's work changed after you opened the page. Check the latest mail here, then send it.",
                  "error")
            return redirect(url_for("team_home"))
        return redirect(reports.gmail_link(g.team["manager_email"], mail["content"], "copied" in request.args))

    @app.route("/team/members", methods=["GET", "POST"])
    def manage_team_members():
        if g.team_member["role"] != "owner":
            abort(403)
        access_code = None
        invite_error = None
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            email = request.form.get("email", "").strip().lower()
            if not valid_label(name) or not valid_email(email):
                flash("Enter a name and a valid email address.", "error")
            elif store.team_member(session["team_id"], email):
                flash("That email address is already in this team.", "error")
            elif any(member["name"].casefold() == name.casefold()
                     for member in store.team_members(session["team_id"])):
                flash("A member with that name is already in this team.", "error")
            else:
                access_code = secrets.token_urlsafe(18)
                store.add_team_member(session["team_id"], email, name,
                                      hashlib.sha256(access_code.encode()).hexdigest())
                try:
                    invite(email, name, g.team, access_code, sender_for_team(session["team_id"]))
                    flash(f"Invitation sent to {email}.", "success")
                except (NotSent, SendUncertain) as e:
                    app.logger.warning("Team invitation to %s could not be sent: %s", email, str(e)[:200])
                    invite_error = str(e)
        return render_template("team_members.html", members=store.team_members(session["team_id"]),
                               access_code=access_code, invite_error=invite_error,
                               current_email=session["email"],
                               sender_email=sender_for_team(session["team_id"]).address,
                               team_manager_name=g.team["manager_name"],
                               team_manager_email=g.team["manager_email"])

    @app.post("/team/sender")
    def update_team_sender():
        if g.team_member["role"] != "owner":
            abort(403)
        sender_email = request.form.get("sender_email", "").strip().lower()
        sender_password = "".join(request.form.get("sender_app_password", "").split())
        if not valid_email(sender_email) or not re.fullmatch(r"[A-Za-z]{16}", sender_password):
            flash("Enter a valid sender email and its 16-letter Google App Password.", "error")
        else:
            encrypted = credential_cipher.encrypt(sender_password.encode()).decode()
            store.save_team_sender(session["team_id"], sender_email, encrypted)
            flash("This team's sender account was updated.", "success")
        return redirect(url_for("manage_team_members"))

    @app.post("/team/manager")
    def update_team_manager():
        if g.team_member["role"] != "owner":
            abort(403)
        manager_name = request.form.get("manager_name", "").strip()
        manager_email = request.form.get("manager_email", "").strip().lower()
        if not valid_label(manager_name) or not valid_email(manager_email):
            flash("Enter a manager name and a valid manager email address.", "error")
        else:
            store.update_team_manager(session["team_id"], manager_name, manager_email)
            flash("The manager details were updated for this team.", "success")
        return redirect(url_for("manage_team_members"))

    @app.post("/team/members/remove")
    def remove_team_member():
        if g.team_member["role"] != "owner":
            abort(403)
        email = request.form.get("email", "").strip().lower()
        if email == session["email"]:
            flash("The team creator cannot remove their own access.", "error")
        elif not store.team_member(session["team_id"], email):
            flash("That member is no longer in this team.", "error")
        else:
            store.remove_team_member(session["team_id"], email)
            flash(f"Removed {email} from this team.", "success")
        return redirect(url_for("manage_team_members"))

    return app
