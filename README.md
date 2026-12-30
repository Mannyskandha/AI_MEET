# StandupMail

Team members write their work for the day. Gemini turns it into one mail to the manager, sent from that team's
configured email account.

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

Create an API key at https://aistudio.google.com and put it in the `.env` file in this folder:

```
GEMINI_API_KEY=your-key
```

The app uses Google's fast Flash models. If one is busy or over its usage limit, it switches to the next immediately.
The order is in `MODELS` at the top of `report.py`; a line such as `GEMINI_MODEL=gemini-3.8-flash` in `.env` puts that
model first. On the free tier, Google may use the submitted text to improve its
products.

### 3. Configure the sender for each team

When creating a team in the web app, enter the sender email and the Google App Password for that account. The same
account sends the team's invitations and daily manager updates. Each team can use a different sender account.

Turn on 2-Step Verification for the sender account and create an app password at
https://myaccount.google.com/apppasswords. Use that 16-letter app password, not the account's normal password.
Sender app passwords are encrypted in the database using `secret_key`; keep the same `secret_key` across restarts
and deployments or existing team credentials cannot be decrypted.

A Google Workspace administrator may disable app passwords. If so, use an account where app passwords are allowed.
The existing single-team configuration created by `setup_app.py` still uses `GMAIL_ADDRESS` and
`GMAIL_APP_PASSWORD` from `.env`.

### 4. Start

```powershell
.venv\Scripts\python app.py
```

Open http://localhost:8000. Sign in with an existing access code, or choose **Create a team** to make a new team.
The creator enters the manager's email, the sender account credentials, and team members' names and email addresses.
The app emails a separate access code to each person. The creator can add or remove members, update sender
credentials, and change manager details later; each member can see only their own team's updates and draft. Any
member can send that team's final mail from its configured sender to its saved manager address.

Restart the app after changing `.env` or `config.json`. For invitations sent to people accessing the app on another
address, set `APP_BASE_URL` in `.env` to the address they should open, such as `https://daily-mail.example.com`.
When deployed on Vercel, the deployment URL is used automatically if `APP_BASE_URL` is empty.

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
   | `GMAIL_ADDRESS` | only needed for the existing single-team configuration |
   | `GMAIL_APP_PASSWORD` | only needed for the existing single-team configuration |
   | `APP_BASE_URL` | optional; the public URL members should use for invitation links |

   This PowerShell command copies the needed part of `config.json`, ready to paste as `APP_CONFIG`:

   ```powershell
   Get-Content config.json -Raw -Encoding UTF8 | ConvertFrom-Json | Select-Object team_name,manager_name,manager_email,members,secret_key | ConvertTo-Json -Depth 5 -Compress | Set-Clipboard
   ```

4. In **Deployments**, open the menu of the latest one and select **Redeploy**. Share the project's
   `https://<project>.vercel.app` address. Team creators can then create a team and invite members from the app.

Later pushes to `main` go live by themselves. After changing an environment variable, redeploy. The online app and the
app on your computer keep separate data.

## Daily use

1. Each member signs in, writes their work and selects **Submit**. The team mail updates each time.
   **Add task** opens a box for one more piece of work. It is added to its project, and everything
   already in the mail keeps its words. **Update** replaces your text and writes the whole mail again, which also drops edits to the mail.
   The mail lists the work by category, such as Cricket or AI models. Under each project it names the contributors
   and describes all their work in one paragraph. An update can name colleagues, as in "I added rules for cricket events with Nikhil, and
   Deepak tested the Nemotron model": they are added to that work, so one member can write the whole team's update.
   Names typed with one letter wrong or two swapped, such as "depak", are still recognised.
   Each project is described in one or two sentences, using only what the updates say.
2. To change the wording, select **Edit mail**, click any text in the mail, type, and select **Save changes**. Clearing
   a project's name or description removes the project. A mail that was sent can no longer be edited.
   **Rewrite mail** writes it again from everyone's updates and drops the edits. **Clear all** deletes today's mail and
   everyone's updates, so the day starts empty.
3. Any member selects **Send Mail** and confirms. The mail goes to the manager from that team's configured sender account.
   It waits 20 seconds first: until then any member can select **Undo** and nothing is sent. A mail that has gone
   cannot be taken back.
   If someone has not updated and no colleague's update mentions them, the app names them and asks whether to send
   without them.
4. The page then shows when it was sent and by whom. The same mail cannot be sent twice. If someone changes their work
   afterwards, an updated mail can be sent.

For the existing single-team configuration, if its sender credentials are not set, **Send Mail** opens Gmail in the
browser instead: click inside the empty message, press Ctrl+V to paste the mail with its table, and press Send.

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