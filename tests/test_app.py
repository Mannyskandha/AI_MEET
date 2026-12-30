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
RESULT = {"rows": [
    {"category": "Web app", "project": "Login <API> build", "people": NAMES[:1], "work": "Finished."},
    {"category": "Cricket", "project": "Cricket automation", "people": NAMES[:2],
     "work": "Built the bot. Testing is in progress."}]}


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
        self.app = create_app(CONFIG, self.store, Gmail(), generate=self.generate, undo_seconds=0, extend=self.extend)

    def generate(self, works, members):
        self.calls.append(list(works.values()))
        if self.during:
            self.during()
        if isinstance(self.result, Exception):
            raise self.result
        return self.result

    def extend(self, content, works, members):
        """Adds each new note as its own project."""
        self.calls.append(("add", list(works.values())))
        if self.during:
            self.during()
        if isinstance(self.result, Exception):
            raise self.result
        return {**content, "rows": content["rows"] + [
            {"category": "Extra", "project": "Added task", "people": [n], "work": t}
            for n, t in works.items()]}

    def login(self, code):
        client = self.app.test_client()
        client.get("/login")
        self.post(client, "/login", code=code)
        return client

    def post(self, client, url, **data):
        with client.session_transaction() as s:
            data["csrf"] = s.get("csrf", "")
        return client.post(url, data=data, follow_redirects=True).get_data(as_text=True)

    def submit(self, i, work="Built the login API", action="update"):
        return self.post(self.login(f"code-{i}"), "/", work=work, action=action)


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


def chips(page):
    """Who is in today's mail, as (state, name) pairs."""
    return re.findall(r'<li class="chip (\w+)">([^<]+) <small>', page)


def send_link(page):
    return re.search(r'id="send" href="([^"]+)"', page)[1]


def test_without_a_sending_account_gmail_opens_instead(w):
    page = w.submit(0)
    assert chips(page) == [("ok", "Asha Verma"), ("info", "Bilal Khan"), ("wait", "Chitra Nair"), ("wait", "Dev Patel")]
    assert re.findall(r"<th [^>]*>(.*?)</th>", page) == ["Today's Work"]
    assert "Login &lt;API&gt; build" in page and "<API>" not in page

    url = w.login("code-1").get(send_link(page)).location
    query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
    assert url.startswith("https://mail.google.com/mail/?")
    assert query["to"] == "manager@example.com" and reports.long_date(TODAY) in query["su"]
    assert ("CRICKET\n2. Cricket automation\nContributors: Asha Verma, Bilal Khan\n"
            "Built the bot. Testing is in progress.") in query["body"]

    url = w.login("code-1").get(send_link(page) + "&copied=1").location  # the table is pasted instead
    assert "manager%40example.com" in url and "Cricket" not in url


def test_each_submission_updates_the_mail_with_everyones_work(w):
    w.submit(0, "a")
    w.submit(1, "b")  # a first note only adds to the mail
    w.submit(1, "b")  # nothing changed, so Gemini is not asked again
    w.submit(1, "c")  # changing a note writes the whole mail again
    assert w.calls == [["a"], ("add", ["b"]), ["a", "c"]]


def test_add_task_keeps_the_rest_of_the_mail_and_its_edits(w):
    w.submit(0)
    mail = w.store.day(TODAY)["mail"]
    page = w.post(w.login("code-1"), "/edit", mail=mail["source_hash"], **{"work-1": "Built the bot and tested it."})
    assert "Your changes to the mail are saved." in page
    page = w.submit(0, "Fixed the cricket ads.", action="add")
    assert w.calls[-1] == ("add", ["Fixed the cricket ads."])
    assert w.store.day(TODAY)["submissions"][NAMES[0]]["work"] == "Built the login API\n\nFixed the cricket ads."
    html = re.sub(r"</?span[^>]*>", "", page[page.index('id="mail"'):])
    assert "Built the bot and tested it." in html and "3. Added task" in html and "Fixed the cricket ads." in html
    assert "Add task</button>" in page and "Update</button>" in page
    assert re.search(r'id="add-task-form"[^>]* hidden>', page)  # opens only from the button


def test_update_writes_the_whole_mail_again(w):
    w.submit(0)
    w.submit(0, "Rewritten work")
    assert w.calls == [["Built the login API"], ["Rewritten work"]]


def test_work_added_while_someone_else_submits_is_all_written_again(w):
    w.submit(0)
    def second_member():
        w.during = None
        w.store.save_submission(TODAY, NAMES[2], "late work")
    w.during = second_member
    w.submit(1, "b")
    assert w.calls[1] == ("add", ["b"]) and sorted(w.calls[2]) == ["Built the login API", "b", "late work"]
    assert w.store.day(TODAY)["mail"]  # the rewrite covers all three


def test_the_mail_can_be_edited_before_sending(w, smtp):
    w.submit(0)
    mail = w.store.day(TODAY)["mail"]["source_hash"]
    w.post(w.login("code-1"), "/edit", mail=mail, subject="New\nsubject", **{
        "work-1": "Built the <b>bot</b>.", "people-1": "Asha Verma, Chitra Nair", "category-1": "Sports", "project-0": ""})
    content = w.store.day(TODAY)["mail"]["content"]
    assert content["subject"] == "New subject" and [r["project"] for r in content["rows"]] == ["Cricket automation"]
    assert content["rows"] == [{"category": "Sports", "project": "Cricket automation",
                                "people": ["Asha Verma", "Chitra Nair"], "work": "Built the <b>bot</b>."}]
    page = w.login("code-0").get("/").get_data(as_text=True)
    assert "Built the &lt;b&gt;bot&lt;/b&gt;." in page and ("info", "Chitra Nair") in chips(page)
    w.send(0)
    [sent] = smtp.mails
    assert "data-field" not in sent.get_body(("html",)).get_content()  # only the page has the editing marks
    assert sent["Subject"] == "New subject" and "Login" not in sent.get_body(("plain",)).get_content()
    assert "already sent" in w.post(w.login("code-1"), "/edit", mail=mail, subject="Too late")
    assert "Edit mail" not in w.login("code-0").get("/").get_data(as_text=True)


def test_rewrite_drops_edits_but_keeps_the_mail_if_gemini_fails(w):
    w.submit(0)
    seen = w.store.day(TODAY)["mail"]["source_hash"]
    client = w.login("code-1")
    w.post(client, "/edit", mail=seen, subject="Edited")
    w.result = reports.GenerationError("Busy.")
    assert "The mail was not reset. Busy." in w.post(client, "/reset", mail=seen)
    assert w.store.day(TODAY)["mail"]["content"]["subject"] == "Edited"
    w.result = RESULT
    assert "written again" in w.post(client, "/reset", mail=seen)
    assert w.store.day(TODAY)["mail"]["content"]["subject"] != "Edited" and w.store.day(TODAY)["submissions"]


def test_clear_all_empties_the_day_only_from_an_up_to_date_page(w, smtp):
    w.submit(0)
    old = w.store.day(TODAY)["mail"]["source_hash"]
    w.submit(1, "b")
    client = w.login("code-0")
    assert "Not reset" in w.post(client, "/reset", mail=old, what="all") and len(w.store.day(TODAY)["submissions"]) == 2
    seen = w.store.day(TODAY)["mail"]["source_hash"]
    w.store.claim_send(TODAY, seen, NAMES[0], "a", "b", False)
    assert "Not cleared" in w.post(client, "/reset", mail=seen, what="all")
    w.store.undo_send(TODAY, seen, NAMES[0])
    page = w.post(client, "/reset", mail=seen, what="all")
    day = w.store.day(TODAY)
    assert "are cleared" in page and not day["submissions"] and not day["mail"] and "Team mail" not in page


def test_an_outdated_page_cannot_overwrite_the_mail(w):
    w.submit(0)
    old = w.store.day(TODAY)["mail"]["source_hash"]
    w.submit(1, "b")
    assert "work changed" in w.post(w.login("code-1"), "/edit", mail=old, subject="Old")
    assert w.store.day(TODAY)["mail"]["content"]["subject"] != "Old"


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


def test_mail_groups_projects_by_category_and_shows_contributors(w):
    w.result = {"rows": [RESULT["rows"][1], RESULT["rows"][0], {**RESULT["rows"][1], "project": "Cricket ads"}]}
    page = w.submit(0)
    html = re.sub(r"</?span[^>]*>", "", page[page.index('id="mail"'):])
    assert html.index("Cricket</b>") < html.index("1. Cricket automation") < html.index("2. Cricket ads")
    assert html.index("2. Cricket ads") < html.index("Web app</b>") < html.index("3. Login")
    assert html.count("Cricket</b>") == 1 and "Contributors: Asha Verma, Bilal Khan" in html
    assert "Built the bot. Testing is in progress." in html and "Asha Verma:" not in html  # names only as contributors


def test_editing_a_heading_changes_every_project_under_it():
    rows = [RESULT["rows"][1], {**RESULT["rows"][1], "project": "Cricket ads"}, RESULT["rows"][0]]
    content = reports.new_content({"rows": rows}, TODAY, CONFIG)
    page = reports.render_html(content, editable=True)
    assert page.count('data-field="category-') == 2 and 'data-field="category-0"' in page
    changed = reports.edited(content, {"category-0": "IPL", "work-1": "One.\r\nTwo.", "work-2": " "})
    assert [(r["category"], r["project"]) for r in changed["rows"]] == [("IPL", "Cricket automation"), ("IPL", "Cricket ads")]
    assert changed["rows"][1]["work"] == "One.\nTwo." and changed["subject"] == content["subject"]


def test_members_covered_by_a_colleague_are_not_waited_for(w, smtp):
    w.result = {"rows": [{**RESULT["rows"][0], "people": NAMES[1:4]}]}
    page = w.submit(0)
    assert chips(page) == [("ok", "Asha Verma"), ("info", "Bilal Khan"), ("info", "Chitra Nair"), ("info", "Dev Patel")]
    assert "No update from" not in page and "Send this mail now?" in page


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


def gemini_rows(*rows):
    return json.dumps({"rows": [{"category": c, "project": p, "members": m, "work": t} for c, p, m, t in rows]})


def test_ai_request_is_anonymous_and_uses_the_schema():
    sent = {}
    client = fake_gemini(gemini_rows(("Web app", "Login API", [4, 2, 9, 0], "Started.")), sent=sent)
    result = reports.generate({NAMES[0]: "On leave", NAMES[3]: "Paired with bilal on the API"}, NAMES, client)
    assert result["rows"] == [{"category": "Web app", "project": "Login API", "people": ["Bilal Khan", "Dev Patel"],
                               "work": "Started."}]  # 9, 0 ignored
    assert '<note number="2" writer="[member 4]">\nPaired with [member 2] on the API' in sent["contents"]
    assert not any(p.lower() in str(sent).lower() for p in ("Asha", "Bilal", "Patel")) and sent["config"].response_schema is reports.TeamReport


def test_names_are_found_with_a_typo_but_unclear_ones_are_not_guessed():
    members = [*NAMES, "Asha Rao", "Deepak Sharma"]
    note = "With depak and dev on cricket. Asha tested it. Chitra and Bilal helped. Updated the depot list."
    assert reports._hide_names(note, members) == ("With [member 6] and [member 4] on cricket. a colleague tested it. "
                                                  "[member 3] and [member 2] helped. Updated the depot list.")


def test_names_with_two_letters_swapped_are_found():
    members = ["Nikhil Singh", "Omkar Manjrekar"]
    assert reports._hide_names("nihkil and omakr on the sheet", members) == "[member 1] and [member 2] on the sheet"
    assert not reports._one_typo("nihkli", "nikhil") and not reports._one_typo("nikhil", "nikhil")


@pytest.mark.parametrize("work,writer", [
    ("bilal and chitra working on the slate", "not a contributor"), ("bilal is on the slate, I test it", "[member 1]"),
    ("working on the slate with bilal", "[member 1]"), ("bilal's slate is fixed", "[member 1]"),
    ("Asha working on the slate", "not a contributor")])  # named in the note, so still listed
def test_a_note_only_about_colleagues_does_not_name_its_writer(work, writer):
    assert f'writer="{writer}"' in reports._notes({NAMES[0]: work}, NAMES)


def test_one_member_can_write_the_whole_teams_work():
    members = ["Manish Gawli", "Deepak Sharma", "Nikhil Singh", "Omkar Manjrekar"]
    sent = {}
    client = fake_gemini(gemini_rows(
        ("Cricket", "Cricket ad triggering", [1, 3, 2], "Added rules for cricket events. Detected sixes."),
        ("AI models", "Nemotron VLM testing", [4, 3], "Tested its accuracy with [member 3].")), sent=sent)
    note = "I am on cricket rules with nikhil, deepak detects sixes, omkar tests nemotron with nikhil"
    result = reports.generate({members[0]: note}, members, client)
    assert "I am on cricket rules with [member 3], [member 2] detects sixes, [member 4]" in sent["contents"]
    assert [r["people"] for r in result["rows"]] == [["Manish Gawli", "Deepak Sharma", "Nikhil Singh"],
                                                     ["Nikhil Singh", "Omkar Manjrekar"]]
    assert result["rows"][1]["work"] == "Tested its accuracy with Nikhil Singh."
    assert reports._clean("Paired with member 3 and [Member 2].", members) == "Paired with Nikhil Singh and Deepak Sharma."
    assert reports.covered(reports.new_content(result, TODAY, CONFIG)) == set(members)
    text = reports.render_text(reports.new_content(result, TODAY, CONFIG))
    assert ("CRICKET\n1. Cricket ad triggering\nContributors: Manish Gawli, Deepak Sharma, Nikhil Singh\n"
            "Added rules for cricket events. Detected sixes.") in text
    assert "AI MODELS\n2. Nemotron VLM testing\nContributors: Nikhil Singh, Omkar Manjrekar\nTested" in text


def test_new_work_joins_its_project_or_becomes_a_new_one():
    members = ["Manish Gawli", "Deepak Sharma", "Nikhil Singh", "Omkar Manjrekar"]
    before = [{"category": "Cricket", "project": "Cricket slate", "people": members[:1], "work": "Edited by the team"},
              {"category": "Football", "project": "Football clips", "people": members[3:], "work": "Recorded clips."}]
    content = reports.new_content({"rows": before}, TODAY, CONFIG)
    saved, sent = json.dumps(content), {}

    def row(existing, category, project, numbers, work):
        return {"existing": existing, "category": category, "project": project, "members": numbers, "work": work}
    client = fake_gemini(json.dumps({"rows": [
        row(1, "Cricket", "Cricket slate", [2], "Fixed the overlay."),
        row(1, "Cricket", "Cricket slate", [2], "Tested it."), row(0, "Cricket", "Cricket ads", [2, 3], "Ran ads."),
        row(0, "x", "y", [2], " ")]}), sent=sent)
    result = reports.extend(content, {members[1]: "fixed the slate, ran ads with nikhil"}, members, client)
    assert 'name="Cricket slate" members="[member 1]">\nEdited by the team' in sent["contents"]
    assert 'writer="[member 2]">\nfixed the slate, ran ads with [member 3]' in sent["contents"]
    assert not any(n in str(sent) for n in ("Manish", "Deepak", "Omkar")) and sent["config"].response_schema is reports.Addition
    assert [(r["project"], r["people"], r["work"]) for r in result["rows"]] == [
        ("Cricket slate", ["Manish Gawli", "Deepak Sharma"], "Edited by the team. Fixed the overlay. Tested it."),
        ("Cricket ads", ["Deepak Sharma", "Nikhil Singh"], "Ran ads."),
        ("Football clips", ["Omkar Manjrekar"], "Recorded clips.")]
    assert json.dumps(content) == saved  # the original is not changed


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
    good = gemini_rows(("c", "p", [1], "d"))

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


def test_team_member_can_add_a_task_and_edit_the_team_mail(w, smtp):
    owner, _, team_id = create_web_team(w, "AI Team", "Nikhil", "nikhil@example.com", "manager@example.com")
    w.post(owner, "/team", work="Built the sign-in page")
    mail = w.store.team_day(team_id, TODAY)["mail"]
    assert "saved" in w.post(owner, "/team/edit", mail=mail["source_hash"], **{"work-0": "Finished it."})
    page = w.post(owner, "/team", work="Tested the sign-in page", action="add")
    assert w.calls[-1] == ("add", ["Tested the sign-in page"]) and "Finished it." in page and "Added task" in page
    assert "Edit mail" in page and 'action="/team/edit"' in page
    mail = w.store.team_day(team_id, TODAY)["mail"]
    assert "written again" in w.post(owner, "/team/reset", mail=mail["source_hash"])
    assert "are cleared" in w.post(owner, "/team/reset", mail=mail["source_hash"], what="all")
    assert w.store.team_day(team_id, TODAY)["submissions"] == {}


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
