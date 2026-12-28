"""Daily team mail: members write their work, Gemini turns it into one mail, one Gmail account sends it."""
import hmac
import secrets
import time

from flask import Flask, abort, flash, redirect, render_template, request, session, url_for

import report as reports
from mailer import NotSent
from store import Store, today

MAX_WORK = 8000
UNDO_SECONDS = 20  # how long a mail waits before it really goes, so it can be undone


def create_app(config, store, gmail, generate=reports.generate, undo_seconds=UNDO_SECONDS):
    # Vercel serves public/ itself; on this computer Flask serves the same files.
    app = Flask(__name__, static_folder="public/static", static_url_path="/static")
    app.config.update(SECRET_KEY=config["secret_key"], SESSION_COOKIE_HTTPONLY=True,
                      SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=512 * 1024)
    members = [m["name"] for m in config["members"]]

    @app.before_request
    def check_access():
        if request.method == "POST":
            token = session.get("csrf", "")
            if not token or not hmac.compare_digest(token.encode(), request.form.get("csrf", "").encode()):
                abort(400, "Your session expired. Go back, reload the page and try again.")
        if request.endpoint not in ("login", "static") and session.get("name") not in members:
            return redirect(url_for("login"))

    @app.context_processor
    def common():
        session.setdefault("csrf", secrets.token_urlsafe(24))
        return {"csrf": session["csrf"], "team_name": config["team_name"]}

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

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            code = request.form.get("code", "").strip().encode()
            for m in config["members"]:
                if hmac.compare_digest(code, m["code"].encode()):
                    session.clear()
                    session["name"] = m["name"]
                    return redirect(url_for("home"))
            flash("That access code is not recognised.", "error")
        return render_template("login.html")

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/", methods=["GET", "POST"])
    def home():
        date = today()
        if request.method == "POST":
            work = request.form.get("work", "").replace("\r\n", "\n").strip()
            if not work or len(work) > MAX_WORK:
                flash(f"Write your work in 1 to {MAX_WORK:,} characters.", "error")
            else:
                store.save_submission(date, session["name"], work)
                write_mail(date)
            return redirect(url_for("home"))
        data = store.day(date)
        submissions, mail, sends = data["submissions"], data["mail"], data["sends"]
        mine = submissions.get(session["name"])
        this = next((s for s in sends if mail and s["source_hash"] == mail["source_hash"]), None)
        return render_template(
            "home.html", day=reports.long_date(date), work=mine["work"] if mine else "", max_work=MAX_WORK,
            submitted=[m for m in members if m in submissions], waiting=[m for m in members if m not in submissions],
            mail=mail, html=reports.render_html(mail["content"]) if mail else "", recipient=config["manager_email"],
            sender=gmail.address if gmail.connected else "", this=this, undo_seconds=undo_seconds,
            earlier=next((s for s in sends if s["status"] == "sent" and s is not this), None))

    @app.post("/write")
    def write():
        write_mail(today())
        return redirect(url_for("home"))

    @app.post("/send")
    def send():
        """Send the previewed mail from the team's one Gmail account."""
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
        if not store.undo_send(today(), request.form.get("mail", ""), session["name"]):
            flash("Too late to undo: the mail has already gone to Gmail.", "error")
        return redirect(url_for("home"))

    @app.get("/compose")
    def compose():
        """Open the mail in Gmail, unless it changed after this person's page was loaded."""
        mail = current_mail(today())
        if not mail or mail["source_hash"] != request.args.get("mail"):
            flash("The team's work changed after you opened the page. Check the latest mail here, then send it.", "error")
            return redirect(url_for("home"))
        # copied=1: the browser has the table ready to paste, so the message is left empty for it.
        return redirect(reports.gmail_link(config["manager_email"], mail["content"], "copied" in request.args))

    return app
