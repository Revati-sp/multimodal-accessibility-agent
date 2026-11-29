# Google Calendar test-account setup (live adapter, opt-in)

The Google adapter (`services/execution/adapters/google_calendar.py`) only ever writes to **one
dedicated test calendar** whose name contains **"AccessPilot Test"**. It refuses `primary` and any
calendar without that marker. Nothing here runs in CI; unit tests use an offline fake.

You do the sign-in yourself. Never put a password, client secret or token in the repo, in chat,
or in a commit.

## 1. Test account and calendar

1. Use a Google account set aside for testing, **not** a personal or university account with real data.
2. In Google Calendar (signed in as the test account): **Other calendars → + → Create new calendar**,
   name it `AccessPilot Test`, and create it.
3. Open that calendar's **Settings → Integrate calendar** and copy the **Calendar ID**
   (it looks like `…@group.calendar.google.com`).

## 2. Google Cloud OAuth client

1. In the Google Cloud console (as the test account), create a project, e.g. `accesspilot-test`.
2. **APIs & Services → Library → Google Calendar API → Enable.**
3. **OAuth consent screen**: user type *External*, leave publishing status as **Testing**, and add
   the test account under **Test users**. (In Testing mode Google expires refresh tokens after about
   7 days; just rerun the auth step.)
4. **Credentials → Create credentials → OAuth client ID → Application type: Desktop app.**
   Download the JSON.
5. Store it **outside the repository** and make it private:

```bash
mkdir -p ~/.config/accesspilot && chmod 700 ~/.config/accesspilot
```

```bash
mv ~/Downloads/client_secret_*.json ~/.config/accesspilot/client_secret.json && chmod 600 ~/.config/accesspilot/client_secret.json
```

The adapter refuses any credential or token path inside the repo.

## 3. Configure and authorize (once)

```bash
export ACCESSPILOT_GOOGLE_CALENDAR_ID='<calendar id from step 1>'
export GOOGLE_CALENDAR_CREDENTIALS_PATH=~/.config/accesspilot/client_secret.json
export ACCESSPILOT_TIMEZONE='America/Los_Angeles'   # optional
```

```bash
source .venv/bin/activate && PYTHONPATH=. python -m services.execution.adapters.google_calendar auth
```

A browser opens on Google's consent page. Sign in as the **test account** and approve. The token is
saved to `~/.config/accesspilot/google-token.json` with `0600` permissions (override with
`GOOGLE_CALENDAR_TOKEN_PATH`). The command then confirms the calendar name contains the marker.

Read-only check any time:

```bash
PYTHONPATH=. python -m services.execution.adapters.google_calendar check
```

## 4. Run the live test (opt-in)

```bash
ACCESSPILOT_LIVE_GOOGLE=1 PYTHONPATH=. pytest -q -rs tests/live
```

It creates one clearly labelled event on 2026-12-31, verifies it by an independent read, re-runs
without resending, changes and restores the time, deletes it, and confirms it is gone. Without the
opt-in or a token, the test is **skipped and prints why**.

## Scopes requested

- `calendar.events`: create/read/update/delete events (writes are limited to the configured calendar by code).
- `calendar.readonly`: used only to read the calendar's **name** to enforce the "AccessPilot Test" guard.

Open item: Google has added narrower per-calendar scopes; whether one can replace `calendar.readonly`
for this guard has not been tested yet.

## Revoke / clean up

```bash
rm ~/.config/accesspilot/google-token.json
```

Then remove the app's access at Google Account → Security → Third-party connections, and delete
the Cloud project if no longer needed.
