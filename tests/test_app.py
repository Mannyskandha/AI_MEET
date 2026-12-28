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

    def __init__(self, host, port, timeout):
        assert (host, port) == ("smtp.gmail.com", 465)
        if self.mode == "offline":
            raise OSError("no network")

    def login(self, user, password):
        assert (user, password) == ("team@example.com", "abcdefghijklmnop")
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
    """The one sending account is set up."""
    monkeypatch.setenv("GMAIL_ADDRESS", "team@example.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "abcd efgh ijkl mnop")
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(FakeSMTP, "mode", "ok")
    monkeypatch.setattr(FakeSMTP, "mails", [])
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
    assert "2. Cricket automation\nCategory: Cricket | Working on it: Asha Verma, Bilal Khan\nIn progress." in query["body"]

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


def test_names_and_category_appear_only_for_different_projects(w):
    w.result = {"rows": RESULT["rows"][:1]}
    page = w.submit(0)
    assert "Working on it" not in page and "Category:" not in page
    w.result = RESULT
    page = w.submit(1)
    assert "Category: Web app | Working on it: Asha Verma<" in page
    assert "Category: Cricket | Working on it: Asha Verma, Bilal Khan<" in page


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
    assert result["rows"][0]["progress"] == "Built it with a colleague."
    assert result["rows"][1]["people"] == ["Asha Verma"]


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
