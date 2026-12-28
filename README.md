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

The app password is 16 letters that Google creates. The account's normal password does not work here.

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

## Put it online with Vercel

The local app does not need to be running for this. Vercel runs the code from GitHub and keeps the data in a Postgres
database, because files saved on Vercel are lost.

1. At https://vercel.com/new, sign in with GitHub, import this repository and select **Deploy**. The first deployment
   shows an error page until the next two steps are done.
2. In the project, open **Storage**, create a **Neon** Postgres database in the Singapore region and connect it to the
   project. This adds `DATABASE_URL`. The app creates its own tables.
3. In **Settings > Environment Variables**, add these for Production:

   | Name | Value |
   | --- | --- |
   | `APP_CONFIG` | the settings copied by the command below |
   | `GEMINI_API_KEY` | same as in `.env` |
   | `GMAIL_ADDRESS` | same as in `.env` |
   | `GMAIL_APP_PASSWORD` | same as in `.env` |

   This PowerShell command copies the needed part of `config.json`, ready to paste as `APP_CONFIG`:

   ```powershell
   Get-Content config.json -Raw -Encoding UTF8 | ConvertFrom-Json | Select-Object team_name,manager_name,manager_email,members,secret_key | ConvertTo-Json -Depth 5 -Compress | Set-Clipboard
   ```

4. In **Deployments**, open the menu of the latest one and select **Redeploy**. Share the project's
   `https://<project>.vercel.app` address and each member's own access code.

Later pushes to `main` go live by themselves. After changing an environment variable, redeploy. The online app and the
app on your computer keep separate data.

## Daily use

1. Each member signs in, writes their work and selects **Submit**. The team mail updates each time.
   If the team is on one project, the mail has no names. If it is on different projects or sports, each one gets its
   own row with its category and the names of the members working on it. A member named in someone's update, as in
   "working with Deepak on the server", is added to that project too, even if they have not written their own update.
2. Any member selects **Send Mail** and confirms. The mail goes to the manager from the one account set up in step 3.
   It waits 20 seconds first: until then any member can select **Undo** and nothing is sent. A mail that has gone
   cannot be taken back.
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
## Deployment Test
Automatic deployment from GitHub to Vercel.