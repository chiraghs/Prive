# Camera Prive Profile Monitor

A lightweight GitHub Actions monitor that checks `https://cameraprive.com/us/thay-ksada` and emails you via Gmail SMTP whenever the profile transitions from **offline → online**.

## How Status Detection Works

No Playwright or headless browser is required — the online/offline status is **server-rendered** directly in the initial HTML response.

- **Primary indicator:** `a.js-performer-avatar[data-status]` (present in both desktop and mobile profile headers)
  - Offline: `data-status="is-offline color-offline"` (with `<span class="header-profile__tag">Offline</span>`)
  - Online: Camera Prive broadcast states such as `is-free`, `is-nude`, `is-private`, `is-true_private`, `is-online` (verified live on an online profile: `data-status="is-free color-free"` with tag `Online`)
- Note: `<body id="main" class="offline ">` stays `offline` even when a performer is live, so it is intentionally **not** used.
- If `a.js-performer-avatar[data-status]` is missing (or the page title doesn't match Camera Prive), the run records a failure instead of guessing.
- You can verify detection against any live profile/room URL using the `verify_url` input in **Actions → Profile Online Monitor → Run workflow** (room links like `/us/room/<slug>` are normalized to `/us/<slug>` automatically, and `state.json` is not touched).
- HTTP `403` and `429` responses are treated respectfully: the script backs off and exits cleanly without retrying or attempting to bypass protections.

## Features

- Retries transient network/5xx errors with exponential backoff and a 20s timeout.
- Persists state in `state.json` and commits it back **only when it changes** (no commit noise on unchanged runs).
- Sends an email **only on `offline → online`** transitions (set `SEND_OFFLINE_EMAIL: "true"` in `.github/workflows/monitor.yml` if you also want `online → offline` emails).
- Sends **one** `"Thay Ksada monitor is broken"` email if checks fail repeatedly for more than 2 hours, then stays silent until it recovers.
- Includes a `test_email` manual trigger input to verify SMTP credentials.

## Setup Steps

### 1. Create a Gmail App Password

1. Open your Google Account: <https://myaccount.google.com/security>
2. Turn on **2-Step Verification** if it isn't already enabled.
3. Go to **App passwords**: <https://myaccount.google.com/apppasswords>
4. Create a new app password (e.g., name it `GitHub Profile Monitor`).
5. Copy the generated 16-character password (no spaces needed, though Gmail accepts either).

### 2. Add GitHub Secrets

Push this repository to GitHub, then go to **Settings → Secrets and variables → Actions → New repository secret** and add:

| Secret Name | Value |
| --- | --- |
| `SMTP_USER` | `chiraghs1929@gmail.com` |
| `SMTP_PASS` | Your 16-character Gmail app password |
| `EMAIL_TO` | `chiraghs1929@gmail.com` |

### 3. Enable Actions & Run a Test Email

1. Open the **Actions** tab in your repository and enable workflows if prompted.
2. Click **Profile Online Monitor** in the left sidebar.
3. Click **Run workflow**.
4. Check the **Send a test email to confirm Gmail SMTP setup** (`test_email`) box and click **Run workflow**.
5. Confirm you receive the `[TEST] Thay Ksada monitor setup confirmed` email in your inbox.

## Important Notes

- **Schedule delays:** GitHub Actions `schedule` cron runs are best-effort and can be delayed by **5–30+ minutes**, especially at peak hours.
- **60-day inactivity rule (public repos):** GitHub automatically disables scheduled workflows in public repositories after 60 days with no repository commits. Committing `state.json` on status changes helps keep the repo active.
- **Private repo minutes:** Private repositories on the GitHub Free plan have a limited monthly Actions minute quota (2,000 minutes/month). At `*/5 * * * *` (288 runs/day × ~1 min billed minimum = ~8,640 minutes/month), you will exhaust that quota quickly. If you make the repo **private**, change the cron schedule in `.github/workflows/monitor.yml` to `*/30 * * * *` (~1,440 minutes/month).
