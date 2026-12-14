#!/usr/bin/env python3
"""Monitor a public Camera Prive profile and email on offline -> online transitions."""

from __future__ import annotations

import argparse
import json
import os
import smtplib
import sys
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

PROFILE_URL = "https://cameraprive.com/us/thay-ksada"
PROFILE_NAME = "Thay Ksada"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
REQUEST_TIMEOUT_SECONDS = 20
MAX_RETRIES = 3
RETRY_BACKOFF_SECONDS = 2.0
FAILURE_ALERT_THRESHOLD_SECONDS = 2 * 60 * 60  # 2 hours

IST = ZoneInfo("Asia/Kolkata")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

ONLINE_TOKENS = {
    "is-online",
    "is-free",
    "is-nude",
    "is-private",
    "is-true_private",
    "is-available",
    "is-group",
    "is-exclusive",
    "color-online",
    "color-free",
    "color-nude",
    "color-private",
    "color-true_private",
}
OFFLINE_TOKENS = {"is-offline", "color-offline"}


class BlockedError(Exception):
    """Raised on HTTP 403 or 429 responses so we exit cleanly without retrying."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class ParseError(Exception):
    """Raised when the page HTML does not contain the expected status indicator."""


def log(message: str) -> None:
    """Print a log line prefixed with UTC timestamp."""
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{now}] {message}", flush=True)


def env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def format_timestamps(dt_utc: datetime) -> tuple[str, str]:
    ist_str = dt_utc.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S IST")
    utc_str = dt_utc.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return ist_str, utc_str


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {
            "status": None,
            "status_detail": None,
            "last_transition_at": None,
            "first_failure_at": None,
            "broken_email_sent": False,
            "last_error": None,
        }
    with STATE_FILE.open("r", encoding="utf-8") as f:
        data = json.load(f)
    return {
        "status": data.get("status"),
        "status_detail": data.get("status_detail"),
        "last_transition_at": data.get("last_transition_at"),
        "first_failure_at": data.get("first_failure_at"),
        "broken_email_sent": bool(data.get("broken_email_sent", False)),
        "last_error": data.get("last_error"),
    }


def save_state(state: dict[str, Any]) -> None:
    tmp_path = STATE_FILE.with_suffix(".json.tmp")
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.write("\n")
    tmp_path.replace(STATE_FILE)


def send_email(subject: str, body: str) -> None:
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    email_to = os.environ.get("EMAIL_TO", "").strip()

    missing = [
        name
        for name, val in (
            ("SMTP_USER", smtp_user),
            ("SMTP_PASS", smtp_pass),
            ("EMAIL_TO", email_to),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"Missing required environment variable(s): {', '.join(missing)}")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = smtp_user
    msg["To"] = email_to
    msg.set_content(body)

    log(f"Sending email to {email_to} with subject: {subject!r}")
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
        server.ehlo()
        server.starttls()
        server.ehlo()
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
    log("Email sent successfully.")


def fetch_profile_html(url: str) -> str:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Connection": "close",
    }

    last_exc: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            log(f"Fetching {url} (attempt {attempt}/{MAX_RETRIES})...")
            response = requests.get(
                url,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=True,
            )

            if response.status_code in (403, 429):
                retry_after = response.headers.get("Retry-After")
                extra = f" (Retry-After: {retry_after})" if retry_after else ""
                raise BlockedError(
                    response.status_code,
                    f"HTTP {response.status_code} received{extra}; backing off and exiting cleanly.",
                )

            if response.status_code >= 500:
                raise requests.HTTPError(
                    f"Server error HTTP {response.status_code}",
                    response=response,
                )

            response.raise_for_status()
            return response.text

        except BlockedError:
            raise
        except requests.RequestException as exc:
            last_exc = exc
            if attempt < MAX_RETRIES:
                delay = RETRY_BACKOFF_SECONDS * (2 ** (attempt - 1))
                log(f"Request failed ({exc}); retrying in {delay:.1f}s...")
                time.sleep(delay)
            else:
                break

    raise RuntimeError(f"Failed to fetch profile after {MAX_RETRIES} attempts: {last_exc}")


def normalize_profile_url(url: str) -> str:
    """Convert /us/room/<slug> links to /us/<slug> profile URLs."""
    cleaned = url.strip()
    if "/room/" in cleaned:
        normalized = cleaned.replace("/room/", "/", 1)
        log(f"Normalized room URL {cleaned} -> profile URL {normalized}")
        return normalized
    return cleaned


def extract_slug(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].lower()


def parse_profile_status(html: str, expected_slug: str = "thay-ksada") -> tuple[str, str]:
    """Extract online/offline status from server-rendered Camera Prive HTML.

    Primary (and only trusted) indicator:
      <a class="header-profile__avatar-link js-performer-avatar ..."
         data-profile="https://cameraprive.com/us/thay-ksada"
         data-status="is-offline color-offline">
        ...
        <span class="header-profile__tag">Offline</span>
      </a>

    When online, verified live on /us/isadora-porto:
      data-status="is-free color-free" and <span class="header-profile__tag">Online</span>.

    Note: <body id="main" class="offline "> stays "offline " even when a performer
    is live, so it is intentionally NOT used as a fallback.
    """
    soup = BeautifulSoup(html, "html.parser")

    title_text = soup.title.get_text(" ", strip=True).lower() if soup.title else ""
    if "camera prive" not in title_text and expected_slug.replace("-", " ") not in title_text:
        raise ParseError(
            f"Unexpected page title ({title_text!r}); page may be blocked or challenged."
        )

    avatar_candidates = soup.select("a.js-performer-avatar[data-status]")
    avatar = None
    for candidate in avatar_candidates:
        data_profile = (candidate.get("data-profile") or "").lower()
        if expected_slug in data_profile:
            avatar = candidate
            break
    if avatar is None and avatar_candidates:
        avatar = avatar_candidates[0]

    if avatar is not None:
        raw_status = " ".join(str(avatar.get("data-status", "")).split()).strip()
        tokens = set(raw_status.lower().split())
        tag_el = avatar.select_one(".header-profile__tag")
        tag_text = tag_el.get_text(" ", strip=True) if tag_el else ""
        detail = f"{raw_status} (tag={tag_text!r})" if tag_text else raw_status

        if tokens & OFFLINE_TOKENS:
            return "offline", detail
        if (tokens & ONLINE_TOKENS) or any(
            t.startswith("is-") and t != "is-offline" for t in tokens
        ):
            return "online", detail

        raise ParseError(f"Unrecognized data-status value: {raw_status!r}")

    raise ParseError(
        "Could not locate a.js-performer-avatar[data-status]; page structure may have changed."
    )


def handle_failure(state: dict[str, Any], error_msg: str, now_utc: datetime) -> bool:
    """Update failure tracking and send a single broken-monitor alert after 2 hours."""
    log(f"ERROR: {error_msg}")
    changed = False

    first_failure_raw = state.get("first_failure_at")
    if not first_failure_raw:
        state["first_failure_at"] = now_utc.isoformat()
        state["broken_email_sent"] = False
        state["last_error"] = error_msg
        first_failure_dt = now_utc
        changed = True
    else:
        first_failure_dt = datetime.fromisoformat(first_failure_raw)
        if first_failure_dt.tzinfo is None:
            first_failure_dt = first_failure_dt.replace(tzinfo=timezone.utc)

    elapsed = (now_utc - first_failure_dt).total_seconds()
    log(f"Consecutive failure duration: {elapsed / 60:.1f} min")

    if elapsed >= FAILURE_ALERT_THRESHOLD_SECONDS and not state.get("broken_email_sent"):
        ist_str, utc_str = format_timestamps(now_utc)
        first_ist, first_utc = format_timestamps(first_failure_dt)
        subject = f"{PROFILE_NAME} monitor is broken"
        body = (
            f"The monitor for {PROFILE_NAME} has been failing repeatedly for more than 2 hours.\n\n"
            f"Profile: {PROFILE_URL}\n"
            f"First failure: {first_ist} ({first_utc})\n"
            f"Current check: {ist_str} ({utc_str})\n"
            f"Last error: {error_msg}\n\n"
            "You will not receive another alert until the monitor recovers and fails again."
        )
        send_email(subject, body)
        state["broken_email_sent"] = True
        state["last_error"] = error_msg
        changed = True

    return changed


def send_test_email() -> None:
    now_utc = datetime.now(timezone.utc)
    ist_str, utc_str = format_timestamps(now_utc)
    subject = f"[TEST] {PROFILE_NAME} monitor setup confirmed"
    body = (
        f"This is a test email from the {PROFILE_NAME} GitHub Actions monitor.\n\n"
        f"Time (IST): {ist_str}\n"
        f"Time (UTC): {utc_str}\n"
        f"Profile: {PROFILE_URL}\n\n"
        "If you received this message, Gmail SMTP credentials are working."
    )
    send_email(subject, body)


def main() -> int:
    parser = argparse.ArgumentParser(description="Monitor Camera Prive profile status.")
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="Send a test email to verify SMTP configuration and exit.",
    )
    parser.add_argument(
        "--verify-url",
        default="",
        help="Check a profile/room URL without updating state.json.",
    )
    parser.add_argument(
        "--verify-send-email",
        action="store_true",
        help="When used with --verify-url, also send a verification email with the result.",
    )
    args = parser.parse_args()

    if args.test_email or env_flag("TEST_EMAIL"):
        log("Running in test email mode.")
        send_test_email()
        return 0

    verify_url = (args.verify_url or os.environ.get("VERIFY_URL", "")).strip()
    if verify_url:
        target_url = normalize_profile_url(verify_url)
        slug = extract_slug(target_url)
        display_name = slug.replace("-", " ").title()
        send_verify_email = args.verify_send_email or env_flag("VERIFY_SEND_EMAIL", default=False)
        log(f"Running in verify mode (state.json will NOT be modified): {target_url}")
        try:
            html = fetch_profile_html(target_url)
            status, detail = parse_profile_status(html, expected_slug=slug)
        except BlockedError as exc:
            log(f"BLOCKED: {exc}")
            return 0
        log(f"VERIFY RESULT for {target_url}: {status.upper()} [{detail}]")
        if send_verify_email:
            now_utc = datetime.now(timezone.utc)
            ist_str, utc_str = format_timestamps(now_utc)
            subject = f"[VERIFY] {display_name} is {status}"
            body = (
                f"End-to-end verification check for {display_name}.\n\n"
                f"Detected status: {status.upper()}\n"
                f"Status detail: {detail}\n"
                f"Time (IST): {ist_str}\n"
                f"Time (UTC): {utc_str}\n"
                f"Profile: {target_url}\n\n"
                "state.json was not modified."
            )
            send_email(subject, body)
        return 0

    send_offline_email = env_flag("SEND_OFFLINE_EMAIL", default=False)
    now_utc = datetime.now(timezone.utc)
    state = load_state()
    original_state = dict(state)

    try:
        html = fetch_profile_html(PROFILE_URL)
        current_status, detail = parse_profile_status(html, expected_slug=extract_slug(PROFILE_URL))
    except BlockedError as exc:
        # Respect 403/429: record failure state (for 2-hour alert) and exit cleanly.
        changed = handle_failure(state, str(exc), now_utc)
        if changed and state != original_state:
            save_state(state)
        return 0
    except Exception as exc:
        changed = handle_failure(state, str(exc), now_utc)
        if changed and state != original_state:
            save_state(state)
        return 1

    log(f"Detected status: {current_status.upper()} [{detail}]")

    # Clear any prior failure tracking upon successful check.
    if state.get("first_failure_at") is not None or state.get("broken_email_sent"):
        log("Monitor recovered from previous failures.")
        state["first_failure_at"] = None
        state["broken_email_sent"] = False
        state["last_error"] = None

    previous_status = state.get("status")
    log(f"Previous status: {previous_status!r} -> Current status: {current_status!r}")

    if previous_status is None:
        log("Initial run: recording baseline status without sending an alert.")
        state["status"] = current_status
        state["status_detail"] = detail
        state["last_transition_at"] = now_utc.isoformat()
    elif previous_status == "offline" and current_status == "online":
        ist_str, utc_str = format_timestamps(now_utc)
        subject = f"{PROFILE_NAME} is online"
        body = (
            f"{PROFILE_NAME} just went from offline to online.\n\n"
            f"Time (IST): {ist_str}\n"
            f"Time (UTC): {utc_str}\n"
            f"Status detail: {detail}\n"
            f"Profile: {PROFILE_URL}\n"
        )
        send_email(subject, body)
        state["status"] = current_status
        state["status_detail"] = detail
        state["last_transition_at"] = now_utc.isoformat()
    elif previous_status == "online" and current_status == "offline":
        if send_offline_email:
            ist_str, utc_str = format_timestamps(now_utc)
            subject = f"{PROFILE_NAME} is offline"
            body = (
                f"{PROFILE_NAME} went offline.\n\n"
                f"Time (IST): {ist_str}\n"
                f"Time (UTC): {utc_str}\n"
                f"Profile: {PROFILE_URL}\n"
            )
            send_email(subject, body)
        else:
            log("Transition online -> offline recorded (SEND_OFFLINE_EMAIL is false).")
        state["status"] = current_status
        state["status_detail"] = detail
        state["last_transition_at"] = now_utc.isoformat()
    else:
        log("No status transition detected; skipping email and state write.")

    if state != original_state:
        save_state(state)
        log(f"Updated {STATE_FILE}.")
    else:
        log(f"{STATE_FILE} unchanged.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
