"""Runs the whole workflow with stand-ins for Gemini and Gmail. No network, no real mail."""
import json
import os
import re
import smtplib
import sys
from email import message_from_bytes, policy
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from google.genai import errors, types

sys.path.insert(0, str(Path(__file__).parent.parent))
import report as reports
from mailer import Gmail
import store as storage
import web
from store import Store, today
from web import create_app

TODAY = today()
NAMES = ["Asha Verma", "Bilal Khan", "Chitra Nair", "Dev Patel"]
CONFIG = {"team_name": "AI Team", "manager_name": "Manager", "manager_email": "manager@example.com",
          "secret_key": "test", "members": [{"name": n, "code": f"code-{i}"} for i, n in enumerate(NAMES)]}
RESULT = {"rows": [{"project": "Login <API> build", "category": "Web app", "people": NAMES[:1], "progress": "Finished."},
                   {"project": "Cricket automation", "category": "Cricket", "people": NAMES[:2],
                    "progress": "In progress."}]}


class FakeSMTP:
    """Stands in for smtp.gmail.com. `mode` is ok, login, hangup, refused, offline or drop."""
    mode, mails = "ok", []
    expected_credentials = ("team@example.com", "abcdefghijklmnop")

    def __init__(self, host, port, timeout):
        assert (host, port) == ("smtp.gmail.com", 465)
        if self.mode == "offline":
            raise OSError("no network")

    def login(self, user, password):
        assert (user, password) == self.expected_credentials
        if self.mode == "login":
            raise smtplib.SMTPAuthenticationError(535, b"bad")
        if self.mode == "hangup":
            raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")

    def send_message(self, msg):
        if self.mode == "refused":
            raise smtplib.SMTPDataError(550, b"refused")
        if self.mode == "drop":
            raise smtplib.SMTPServerDisconnected("dropped")
        self.mails.append(message_from_bytes(msg.as_bytes(), policy=policy.default))

    def close(self):
        pass


class World:
    def __init__(self, tmp_path):
        # Set TEST_DATABASE_URL to an empty throwaway Postgres database to run the same tests there.
        self.store = Store(os.environ.get("TEST_DATABASE_URL") or tmp_path / "t.db")
        with self.store._tx() as db:
            for table in ("submissions", "mails", "sends"):
                db.execute(f"DELETE FROM {table}")
        self.result, self.calls, self.during = RESULT, [], None
        self.app = create_app(CONFIG, self.store, Gmail(), generate=self.generate, undo_seconds=0)

    def generate(self, works, members):
        self.calls.append(list(works.values()))
        if self.during:
            self.during()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def login(self, code):
        client = self.app.test_client()
        client.get("/login")
        self.post(client, "/login", code=code)
        return client

    def post(self, client, url, **data):
        with client.session_transaction() as s:
            data["csrf"] = s.get("csrf", "")
        return client.post(url, data=data, follow_redirects=True).get_data(as_text=True)

    def submit(self, i, work="Built the login API"):
        return self.post(self.login(f"code-{i}"), "/", work=work)


    def send(self, i=0, **data):
        mail = self.store.day(TODAY)["mail"]
        return self.post(self.login(f"code-{i}"), "/send", **{"mail": mail["source_hash"], **data})


@pytest.fixture(autouse=True)
def fresh_models(monkeypatch):
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.setattr(reports, "_failed_at", {})


@pytest.fixture
def w(tmp_path, monkeypatch):
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    return World(tmp_path)


@pytest.fixture
def smtp(monkeypatch):
    """The legacy and team-specific sending accounts are set up."""
    monkeypatch.setenv("GMAIL_ADDRESS", "team@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "mode", "ok")
    monkeypatch.setattr(FakeSMTP, "mails", [])
    monkeypatch.setattr(FakeSMTP, "expected_credentials", ("team@example.com", "abcdefghijklmnop"))
    return FakeSMTP


def test_three_updates_are_enough_and_one_account_sends(w, smtp):
    for i in range(3):
        page = w.submit(i)
    assert "No update from Dev Patel. Send the mail without them?" in page and smtp.mails == []
    page = w.send(2)
    [mail] = smtp.mails
    assert "Sent to manager@example.com from team@example.com" in page and "by Chitra Nair" in page
    assert mail["From"] == "AI Team <team@example.com>" and mail["To"] == "manager@example.com"
    assert "<table" in mail.get_body(("html",)).get_content() and list(mail.iter_attachments()) == []


def test_same_mail_is_never_sent_twice_but_an_update_can_be(w, smtp):
    w.submit(0)
    old = w.store.day(TODAY)["mail"]["source_hash"]
    w.send(0)
    assert "someone already sent it" in w.send(1)
    assert "A mail was already sent today" in w.submit(1)
    w.send(1, mail=old)
    assert len(smtp.mails) == 1
    w.send(1)
    assert len(smtp.mails) == 2


@pytest.mark.parametrize("mode", ["login", "hangup", "refused", "offline"])
def test_failed_mail_can_be_retried(w, smtp, mode):
    w.submit(0)
    smtp.mode = mode
    assert "The mail was not sent." in w.send()
    smtp.mode = "ok"
    w.send()
    assert len(smtp.mails) == 1


def test_unsure_mail_is_resent_only_after_checking(w, smtp):
    w.submit(0)
    smtp.mode = "drop"
    assert "Check the Sent folder" in w.send()
    smtp.mode = "ok"
    w.send()
    assert smtp.mails == []
    w.send(checked="1")
    assert len(smtp.mails) == 1


def test_mail_stuck_in_sending_becomes_unsure(w, smtp, monkeypatch):
    w.submit(0)
    mail = w.store.day(TODAY)["mail"]["source_hash"]
    w.store.claim_send(TODAY, mail, NAMES[0], "a", "b", False)
    assert w.store.start_send(TODAY, mail)
    assert "being sent" in w.login("code-0").get("/").get_data(as_text=True)
    monkeypatch.setattr(storage, "SEND_LIMIT", -5)
    assert w.store.day(TODAY)["sends"][0]["status"] == "unsure"


def test_mail_stuck_waiting_is_not_sent_and_can_be_retried(w, smtp, monkeypatch):
    w.submit(0)
    w.store.claim_send(TODAY, w.store.day(TODAY)["mail"]["source_hash"], NAMES[0], "a", "b", False)
    monkeypatch.setattr(storage, "SEND_LIMIT", -5)
    assert w.store.day(TODAY)["sends"][0]["status"] == "failed"
    monkeypatch.setattr(storage, "SEND_LIMIT", 180)
    w.send()
    assert len(smtp.mails) == 1


def test_undo_during_the_wait_stops_the_mail(w, smtp, monkeypatch):
    w.submit(0)
    mail = w.store.day(TODAY)["mail"]["source_hash"]
    pages = []

    def someone_presses_undo(seconds):
        page = w.login("code-1").get("/").get_data(as_text=True)
        assert "Asha Verma is sending this mail" in page and ">Undo</button>" in page
        pages.append(w.post(w.login("code-1"), "/undo", mail=mail))
    monkeypatch.setattr(web.time, "sleep", someone_presses_undo)
    w.send(0)
    assert smtp.mails == [] and "Bilal Khan pressed Undo" in pages[0] and "Send Mail</button>" in pages[0]
    monkeypatch.setattr(web.time, "sleep", lambda seconds: None)
    w.send(0)  # it can still be sent afterwards
    assert len(smtp.mails) == 1


def test_a_sent_mail_cannot_be_undone(w, smtp):
    w.submit(0)
    mail = w.store.day(TODAY)["mail"]["source_hash"]
    w.send(0)
    assert "Too late to undo" in w.post(w.login("code-1"), "/undo", mail=mail)
    assert w.store.day(TODAY)["sends"][0]["status"] == "sent"


def send_link(page):
    return re.search(r'id="send" href="([^"]+)"', page)[1]


def test_without_a_sending_account_gmail_opens_instead(w):
    page = w.submit(0)
    assert "Still waiting for Bilal Khan, Chitra Nair, Dev Patel" in page
    assert re.findall(r"<th [^>]*>(.*?)</th>", page) == ["Today's Work"]
    assert "Login &lt;API&gt; build" in page and "<API>" not in page

    url = w.login("code-1").get(send_link(page)).location
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith("https://mail.google.com/mail/?")
    assert query["to"] == "manager@example.com" and reports.long_date(TODAY) in query["su"]
    assert "2. Cricket automation\nCategory: Cricket\nIn progress." in query["body"]

    url = w.login("code-1").get(send_link(page) + "&copied=1").location  # the table is pasted instead
    assert "manager%40example.com" in url and "Cricket" not in url


def test_each_submission_updates_the_mail_with_everyones_work(w):
    w.submit(0, "a")
    w.submit(1, "b")
    w.submit(1, "b")  # nothing changed, so Gemini is not asked again
    assert w.calls == [["a"], ["a", "b"]]


def test_an_outdated_page_cannot_send_the_old_mail(w):
    old = send_link(w.submit(0))
    w.submit(1)
    response = w.login("code-0").get(old)
    assert response.location == "/"


def test_a_slow_answer_does_not_replace_newer_work(w):
    def second_member():
        w.during = None
        w.store.save_submission(TODAY, NAMES[1], "late work")
    w.during = second_member
    page = w.submit(0)
    assert w.store.day(TODAY)["mail"] is None and "Write Mail" in page


def test_gemini_failure_keeps_the_work_and_can_be_retried(w):
    w.result = reports.GenerationError("Limit reached.")
    page = w.submit(0)
    assert "Limit reached." in page and "Write Mail" in page and 'id="send"' not in page
    assert w.store.day(TODAY)["submissions"][NAMES[0]]["work"] == "Built the login API"
    w.result = RESULT
    assert 'id="send"' in w.post(w.login("code-0"), "/write")


def test_single_project_has_no_participant_or_category_tag(w):
    w.result = {"rows": RESULT["rows"][:1]}
    page = w.submit(0)
    assert "Working on it" not in page and "Category:" not in page
    w.result = RESULT
    page = w.submit(1)
    assert "Category: Web app<" in page and "Working on it" not in page
    assert "Category: Cricket<" in page


def test_very_long_mail_falls_back_to_pasting():
    content = reports.new_content({**RESULT, "rows": RESULT["rows"] * 200}, TODAY, CONFIG)
    assert len(reports.gmail_link("m@example.com", content)) < reports.MAX_LINK


def test_access_control(w):
    stranger = w.app.test_client()
    for url in ("/", "/compose"):
        assert stranger.get(url).location == "/login"
    assert w.login("wrong").get("/").location == "/login"
    assert w.login("code-0").post("/", data={"work": "x"}).status_code == 400  # no CSRF token
    assert w.store.day(TODAY)["submissions"] == {}


def fake_gemini(text, finish="STOP", sent=None):
    def generate_content(**kwargs):
        if sent is not None:
            sent.update(kwargs)
        return types.GenerateContentResponse(candidates=[types.Candidate(
            finish_reason=finish, content=types.Content(role="model", parts=[types.Part(text=text)]))])
    return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))


def test_ai_request_is_anonymous_and_uses_the_schema():
    sent = {}
    row = {"project": "Login API", "category": "Web app", "progress": "Started."}
    client = fake_gemini(json.dumps({"rows": [{**row, "notes": [2, 2, 9, 0], "members": []}]}), sent=sent)
    result = reports.generate({NAMES[0]: "On leave", NAMES[3]: "Paired with bilal on the API"}, NAMES, client)
    assert result["rows"] == [{**row, "people": ["Dev Patel"]}]  # unknown note numbers are ignored
    assert not any(p.lower() in str(sent).lower() for p in ("Asha", "Bilal", "Patel")) and sent["config"].response_schema is reports.TeamReport


def test_a_member_named_in_a_note_is_added_to_that_project():
    sent = {}
    rows = [{"project": "Login API", "category": "Web app", "progress": "Built it with [member 4].", "notes": [1],
             "members": [4, 1, 9]},
            {"project": "Cricket bot", "category": "Cricket", "progress": "Tested.", "notes": [1], "members": []}]
    client = fake_gemini(json.dumps({"rows": rows}), sent=sent)
    names = [*NAMES, "Asha Rao"]
    result = reports.generate({NAMES[0]: "Built the login API with dev. Asha tested the cricket bot."}, names, client)
    assert "with [member 4]. a colleague tested" in sent["contents"]  # "Asha" fits two members
    assert result["rows"][0]["people"] == ["Asha Verma", "Dev Patel"]  # unknown member numbers are ignored
    assert result["rows"][0]["progress"] == "Built it with Dev Patel."
    assert result["rows"][1]["people"] == ["Asha Verma"]


def test_names_mentioned_in_work_remain_in_the_summary():
    members = ["Nikhil Singh", "Deepak Sharma", "Omkar Manjrekar"]
    sent = {}
    rows = [{"project": "SRT order testing", "category": "Testing",
             "progress": "Today [member 1] and [member 3] connected with operators.",
             "notes": [1], "members": [3]}]
    client = fake_gemini(json.dumps({"rows": rows}), sent=sent)
    work = "Today Nikhil and Omkar connect with operators to test the SRT order."

    result = reports.generate({members[0]: work}, members, client)

    assert "Nikhil" not in sent["contents"] and "Omkar" not in sent["contents"]
    assert result["rows"][0]["progress"] == "Today Nikhil Singh and Omkar Manjrekar connected with operators."
    assert result["rows"][0]["people"] == ["Nikhil Singh", "Omkar Manjrekar"]


@pytest.mark.parametrize("text,finish", [('{"rows": "cut', "MAX_TOKENS"), ("", "SAFETY"), ("not json", "STOP"),
                                         ('{"rows": []}', "STOP")])
def test_unusable_ai_output_gives_a_clear_error(text, finish):
    with pytest.raises(reports.GenerationError):
        reports.generate({NAMES[0]: "x"}, NAMES, fake_gemini(text, finish))


def test_missing_api_key_gives_a_clear_error(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(reports.GenerationError, match="No Gemini API key"):
        reports.generate({NAMES[0]: "x"}, NAMES)


def flaky_gemini(codes, tried):
    """`codes` maps a model to the HTTP error it gives. Other models answer."""
    good = json.dumps({"rows": [{"project": "p", "category": "c", "notes": [1], "members": [], "progress": "d"}]})

    def generate_content(model, **kwargs):
        tried.append(model)
        if model in codes:
            raise errors.APIError(codes[model], {"error": {"message": "no", "status": "X"}})
        return fake_gemini(good).models.generate_content()
    return SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))


def test_limit_or_busy_model_switches_to_the_next_one_immediately():
    a, b, c, *_ = reports.MODELS
    tried = []
    client = flaky_gemini({a: 429, b: 503}, tried)
    assert reports.generate({NAMES[0]: "x"}, NAMES, client)["rows"]
    assert tried == [a, b, c]
    tried.clear()
    reports.generate({NAMES[0]: "x"}, NAMES, client)
    assert tried == [c]  # models that just failed are not tried first again


def test_every_model_at_its_limit_gives_a_clear_error():
    tried = []
    with pytest.raises(reports.GenerationError, match="usage limit"):
        reports.generate({NAMES[0]: "x"}, NAMES, flaky_gemini(dict.fromkeys(reports.MODELS, 429), tried))
    assert tried == reports.MODELS


def test_bad_key_is_not_retried_on_other_models():
    tried = []
    with pytest.raises(reports.GenerationError, match="API key"):
        reports.generate({NAMES[0]: "x"}, NAMES, flaky_gemini(dict.fromkeys(reports.MODELS, 403), tried))
    assert len(tried) == 1


def create_web_team(w, team_name, owner_name, owner_email, manager_email,
                    sender_email="team@example.com", sender_app_password="abcdefghijklmnop", **members):
    client = w.app.test_client()
    client.get("/login")
    values = {"team_name": team_name, "owner_name": owner_name, "owner_email": owner_email,
              "manager_name": "Manager", "manager_email": manager_email,
              "sender_email": sender_email, "sender_app_password": sender_app_password, **members}
    page = w.post(client, "/teams/create", **values)
    owner_code = re.search(r"Your access code:</b> <code>([^<]+)", page)[1]
    with client.session_transaction() as session:
        team_id = session["team_id"]
    return client, owner_code, team_id


def test_web_teams_invite_members_and_isolate_team_data(w, smtp):
    owner_a, code_a, team_a = create_web_team(
        w, "AI Team", "Nikhil", "nikhil@example.com", "manager-a@example.com",
        member_name="Manish", member_email="manish@example.com")
    owner_b, code_b, team_b = create_web_team(
        w, "Design Team", "Rita", "rita@example.com", "manager-b@example.com")

    invite_mail = next(mail for mail in smtp.mails if mail["To"] == "manish@example.com")
    invite_code = re.search(r"access code:\s*\n\n([A-Za-z0-9_-]+)",
                            invite_mail.get_body(("plain",)).get_content())[1]
    member = w.login(invite_code)
    assert "AI Team" in member.get("/team").get_data(as_text=True)
    assert member.get("/team/members").status_code == 403
    with member.session_transaction() as session:
        csrf = session["csrf"]
    assert member.post("/team/sender", data={"csrf": csrf, "sender_email": "other@example.com",
                                              "sender_app_password": "qrstuvwxyzABCDEF"}).status_code == 403
    assert member.post("/team/manager", data={"csrf": csrf, "manager_name": "Other Manager",
                                               "manager_email": "other@example.com"}).status_code == 403

    w.post(member, "/team", work="Built the sign-in page")
    assert w.store.team_day(team_a, TODAY)["submissions"]["Manish"]["work"] == "Built the sign-in page"
    assert w.store.team_day(team_b, TODAY)["submissions"] == {}
    assert owner_a.get("/team/members").status_code == 200
    assert owner_b.get("/team/members").status_code == 200
    assert code_a != code_b


def test_team_member_can_send_only_to_its_saved_manager(w, smtp):
    smtp.expected_credentials = ("ai-team@example.com", "qrstuvwxyzABCDEF")
    owner, _, team_id = create_web_team(
        w, "AI Team", "Nikhil", "nikhil@example.com", "manager@example.com",
        sender_email="ai-team@example.com", sender_app_password="qrstuvwxyzABCDEF")
    saved = w.store.team_sender(team_id)
    assert saved["sender_email"] == "ai-team@example.com"
    assert "qrstuvwxyzABCDEF" not in saved["password_encrypted"]
    w.post(owner, "/team", work="Built the sign-in page")
    mail = w.store.team_day(team_id, TODAY)["mail"]
    w.post(owner, "/team/send", mail=mail["source_hash"])

    sent = next(mail for mail in smtp.mails
                if mail["To"] == "manager@example.com" and "Work Update" in mail["Subject"])
    assert sent["From"] == "AI Team <ai-team@example.com>"
    assert sent["To"] == "manager@example.com"
    assert w.store.team_day(team_id, TODAY)["sends"][0]["status"] == "sent"


def test_team_owner_can_update_its_sender_credentials(w, smtp):
    owner, _, team_id = create_web_team(
        w, "AI Team", "Nikhil", "nikhil@example.com", "manager@example.com")
    smtp.expected_credentials = ("new-ai-team@example.com", "qrstuvwxyzABCDEF")
    page = w.post(owner, "/team/sender", sender_email="new-ai-team@example.com",
                  sender_app_password="qrstuvwxyzABCDEF")
    assert "sender account was updated" in page
    assert w.store.team_sender(team_id)["sender_email"] == "new-ai-team@example.com"
    w.post(owner, "/team/members", name="Deepak", email="deepak@example.com")
    assert any(mail["To"] == "deepak@example.com" and mail["From"] == "AI Team <new-ai-team@example.com>"
               for mail in smtp.mails)


def test_team_owner_can_update_manager_for_future_team_mail(w, smtp):
    owner, _, team_id = create_web_team(
        w, "AI Team", "Nikhil", "nikhil@example.com", "test-manager@example.com")
    w.post(owner, "/team", work="Completed today's update")
    original_mail = w.store.team_day(team_id, TODAY)["mail"]
    w.post(owner, "/team/send", mail=original_mail["source_hash"])

    page = w.post(owner, "/team/manager", manager_name="Mithun Panchal",
                  manager_email="mithun@example.com")
    assert "manager details were updated" in page
    team = w.store.team(team_id)
    assert (team["manager_name"], team["manager_email"]) == ("Mithun Panchal", "mithun@example.com")
    assert w.store.team_day(team_id, TODAY)["mail"] is None

    w.post(owner, "/team/write")
    content = w.store.team_day(team_id, TODAY)["mail"]["content"]
    assert content["greeting"] == "Dear Mithun Panchal,"
    w.post(owner, "/team/send", mail=w.store.team_day(team_id, TODAY)["mail"]["source_hash"])

    sent = [mail for mail in smtp.mails if "Work Update" in mail["Subject"]]
    assert [mail["To"] for mail in sent] == ["test-manager@example.com", "mithun@example.com"]
    assert "Dear Mithun Panchal" in sent[1].get_body(("plain",)).get_content()


def test_team_owner_can_add_and_remove_members(w, smtp):
    owner, _, team_id = create_web_team(
        w, "AI Team", "Nikhil", "nikhil@example.com", "manager@example.com")
    page = w.post(owner, "/team/members", name="Deepak", email="deepak@example.com")
    code = re.search(r"Access code \(share securely if needed\):\s*<code>([^<]+)",
                     page)[1]
    member = w.login(code)
    assert member.get("/team").status_code == 200

    w.post(owner, "/team/members/remove", email="deepak@example.com")
    assert w.store.team_member(team_id, "deepak@example.com") is None
    assert w.login(code).get("/team").location == "/login"
