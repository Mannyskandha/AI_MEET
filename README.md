# Daily Team Mail

Team members write their work for the day. Gemini turns it into one mail to the manager, and one Gmail account
sends it.

## Setup

### 1. Install and configure

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python setup_app.py
```

Setup asks for the team name, the manager's name and email, and the four members' names, then prints one access code
per member. Run it again to see the codes.

### 2. Connect Gemini

Create an API key at https://aistudio.google.com and put it in the file named `.env` in this folder:

```
GEMINI_API_KEY=your-key
```

The app uses Google's fast Flash models. If one is busy or over its usage limit, it switches to the next immediately.
The order is in `MODELS` at the top of `report.py`; a line such as `GEMINI_MODEL=gemini-3.8-flash` in `.env` puts that
model first. On the free tier, Google may use the submitted text to improve its
products.

### 3. Set the one account that sends the mail

1. Turn on 2-Step Verification for that Gmail account: https://myaccount.google.com/security
2. Create an app password: https://myaccount.google.com/apppasswords
3. Put both in `.env`:

```
GMAIL_ADDRESS=team@example.com
GMAIL_APP_PASSWORD=abcd efgh ijkl mnop
```

This is free and needs no Google Cloud project. A company's Google administrator may have turned app passwords off; a
separate Gmail account works too.

### 4. Start

```powershell
.venv\Scripts\python app.py
```

Open http://localhost:8000. Restart the app after changing `.env` or `config.json`.

To let members use it from other computers on the office network, set `"host": "0.0.0.0"` in `config.json`, restart,
and share `http://<this computer's IP>:8000`. Do not expose it to the internet like this: the connection is not
encrypted.

## Daily use

1. Each member signs in, writes their work and selects **Submit**. The team mail updates each time.
   If the team is on one project, the mail has no names. If it is on different projects or sports, each one gets its
   own row with its category and the names of the members working on it.
2. Any member selects **Send Mail** and confirms. The mail goes to the manager from the one account set up in step 3.
   If someone is on leave or has not updated, the app names them and asks whether to send without them.
3. The page then shows when it was sent and by whom. The same mail cannot be sent twice. If someone changes their work
   afterwards, an updated mail can be sent.

Until step 3 is done, **Send Mail** opens Gmail in the browser instead: click inside the empty message, press Ctrl+V to
paste the mail with its table, and press Send.

## Files

- `app.py` web pages
- `report.py` Gemini instructions and mail design
- `mailer.py` Gmail sending
- `store.py` database (`data/reports.db`; to back it up, stop the app and copy the `data` folder)
- `setup_app.py` first-time setup

Run the tests with `.venv\Scripts\python -m pytest`.

`config.json`, `.env` and `data/` hold secrets or team data. Do not share them.
