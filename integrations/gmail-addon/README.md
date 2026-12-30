# DoIt in Gmail's side panel

A private Google Workspace add-on (Apps Script) that puts doit in Gmail's
right-hand side panel:

- **Overdue** and **Today** lists — tap ○ to complete a task (recurring tasks get
  their next date); tap a task for its details, notes (with links), and
  Complete / snooze to Tomorrow / Next week.
- **＋ New task** — always in the footer; due Today / Tomorrow / Next week / No date.
- **Make this email a task** — while reading an email: the subject becomes the
  task, and the note gets the sender and a link back to the email. Only the
  subject and sender are read; the email body is never read or sent anywhere.

It's installed for your account only, as a *test deployment* — no Marketplace
listing, no Google review.

## Setup (about 10 minutes, once)

1. **Make a doit token.** In doit → **Settings → AI Agents**, create a token
   named e.g. "Gmail", with **read** and **write** ticked (leave delete off).
   Copy it (`doit_…`); it's shown once.

2. **Create the script.** Go to <https://script.google.com> → **New project**.
   Rename it "doit for Gmail".

3. **Show the manifest.** ⚙️ **Project Settings** → tick
   **Show "appsscript.json" manifest file in editor**.

4. **Paste the two files.** Back in the editor (`< >`):
   - open `appsscript.json` and replace its contents with
     [`appsscript.json`](appsscript.json) from this folder;
   - open `Code.gs` and replace its contents with [`Code.gs`](Code.gs).

   If your doit isn't at `https://doit.pacehouse.com`, change `DOIT_URL` at
   the top of `Code.gs` **and** the `urlFetchWhitelist`, `openLink` and
   `logoUrl` entries in `appsscript.json`. (The icon is served by doit itself,
   `/static/addon-icon.png`, so update the server first.) Save (⌘/Ctrl+S).

5. **Install it.** **Deploy → Test deployments → Application(s): Gmail →
   Install**, then **Done**.

6. **Open Gmail** (reload the tab). A ✔ icon appears in the right-hand side
   panel (on a narrow window, click the `‹` at the bottom right to show the
   panel). Click it, then **Authorize access**.
   Google warns **"Google hasn't verified this app"** because you wrote it
   yourself: click **Advanced → Go to doit for Gmail (unsafe)** → **Allow**.
   It asks to run while you use Gmail, read the open email's subject/sender,
   and connect to your doit server.

7. **Paste your doit token** in the panel and press **Save**. You should see
   "Connected to doit ✓" and today's tasks.

## Using it

- Open the panel anywhere in Gmail for today's list; **＋ New task** is in the footer.
- Tap a task for details; the back arrow returns to the list.
- With an email open, the list stays put and gains a **＋ Make this email a
  task** button at the top: it opens a form pre-filled with the subject — edit
  it, pick a due date, **Add task**. The task's note links back to the email.
- ⋮ menu in the panel: **Open DoIt** or **DoIt settings** (reconnect / disconnect).
- Gmail redraws the panel whenever you open an email or go back to the inbox;
  the list is cached for 2 minutes so those redraws are quick. Changes you make
  in the panel show immediately; changes made in the web app show within 2 minutes.
- The panel is always light: Google draws add-on panels itself and doesn't let
  them follow Gmail's dark theme.

## Updating

Paste the new `Code.gs` / `appsscript.json` into the same project and save.
The test deployment always runs the latest saved code — no redeploying.

## Troubleshooting

- **"token not accepted"** → the token was revoked or mistyped. In doit make a
  new one, then ⋮ → **DoIt settings** → paste → Save.
- **"Exception: … not allowed … urlFetchWhitelist"** → `DOIT_URL` and the
  `urlFetchWhitelist` entry in `appsscript.json` must match (keep the trailing `/`
  in the whitelist).
- **No icon in Gmail** → reload Gmail; check **Deploy → Test deployments**
  shows it installed for Gmail.
- **Remove it** → **Deploy → Test deployments → Uninstall**, and revoke the token
  in doit → Settings → AI Agents.

## Security notes

- The token lives in this script's *user properties*, private to your Google
  account. Use a read+write token (no delete).
- The add-on uses the narrowest Gmail scope that can see the open email's
  subject and sender (`gmail.addons.current.message.metadata`); it cannot read
  email bodies or other emails.
- Task text shown in the panel is HTML-escaped.
