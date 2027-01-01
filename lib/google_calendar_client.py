"""
Google Calendar OAuth client — thin wrapper around the Calendar API for
creating/deleting loan-expiry reminder events. Used by portfolio_health.py
so reminders can be kept in sync fully independently, with no Claude/MCP
connector involved.

ONE-TIME SETUP (you do this once — nothing here can do it for you):
  1. https://console.cloud.google.com/ → create or select a project.
  2. APIs & Services → Library → enable "Google Calendar API".
  3. APIs & Services → OAuth consent screen → configure it (External +
     Testing mode is fine for personal use; add your own Google account as
     a test user).
  4. APIs & Services → Credentials → Create Credentials → OAuth client ID
     → Application type "Desktop app".
  5. Download the resulting JSON and save it as
     google_calendar_credentials.json in this directory (gitignored — never
     commit it).
  6. The first time anything in this repo calls create_event/delete_event,
     a browser window opens for you to log in and grant calendar access.
     After that, a refresh token is cached in google_calendar_token.json
     (also gitignored) and reused/refreshed silently — no browser needed
     again unless you revoke access.

Override default file locations via GOOGLE_CALENDAR_CREDENTIALS_PATH /
GOOGLE_CALENDAR_TOKEN_PATH — e.g. in CI (see
.github/workflows/portfolio_health_report.yml), where both files are written
from encrypted secrets to a runner-temp path before pointing these vars at
them, rather than ever committing either file to the repo.

RUNNING UNATTENDED (CI): the refresh token cached in
google_calendar_token.json is reused silently, no browser needed, as long
as it's still valid — EXCEPT Google hard-expires refresh tokens after 7
days for any OAuth consent screen still in "Testing" publishing status,
regardless of how often it's used. When that happens there's no browser to
re-auth with in CI, so _get_credentials() raises a clear error instead of
hanging (CI=true, which GitHub Actions sets on every job, is the signal).
Fix: APIs & Services → OAuth consent screen → Publish App ("In production")
on the same Cloud project — removes the 7-day cap entirely (no Google
review needed for a non-restricted scope like calendar.events at low
volume). Without doing that, this will work for up to 7 days at a time and
then need a fresh local interactive auth + a secret update, even though it
runs daily.
"""
from __future__ import annotations

import os

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]

CREDENTIALS_PATH = os.getenv(
    "GOOGLE_CALENDAR_CREDENTIALS_PATH",
    os.path.join(os.path.dirname(__file__), "google_calendar_credentials.json"),
)
TOKEN_PATH = os.getenv(
    "GOOGLE_CALENDAR_TOKEN_PATH",
    os.path.join(os.path.dirname(__file__), "google_calendar_token.json"),
)

_service = None


def _get_credentials() -> Credentials:
    creds = None
    if os.path.exists(TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)

    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                refreshed = True
            except RefreshError:
                # The refresh token itself is dead (revoked, or — most likely —
                # Google's hard 7-day refresh-token expiry for OAuth consent
                # screens still in "Testing" publishing status). Falling
                # through to a fresh interactive flow below instead of raising
                # means this self-heals (via a new browser prompt) rather than
                # failing every single Calendar call until someone notices and
                # manually deletes the token file.
                pass
        if not refreshed:
            if not os.path.exists(CREDENTIALS_PATH):
                raise RuntimeError(
                    f"No Google OAuth client credentials found at {CREDENTIALS_PATH}. "
                    "See this module's docstring for one-time setup steps."
                )
            # flow.run_local_server() below opens a browser and blocks forever
            # waiting for a redirect that will never arrive on a CI runner —
            # GitHub Actions sets CI=true on every job, so that's the signal
            # used to fail fast with a clear error instead of hanging the
            # whole workflow. Most likely cause in CI specifically: Google's
            # hard 7-day refresh-token expiry for OAuth consent screens still
            # in "Testing" publishing status (see module docstring) — move
            # the consent screen to "In production" to remove that cap, or
            # re-run the interactive flow locally and update whichever secret
            # feeds GOOGLE_CALENDAR_TOKEN_PATH in the workflow.
            if os.getenv("CI"):
                raise RuntimeError(
                    "Refresh token is missing/dead and CI=true — no browser available here to "
                    "run the interactive OAuth flow. Re-authenticate locally and update the "
                    "token secret/file this environment reads, then re-run."
                )
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_PATH, "w") as fh:
            fh.write(creds.to_json())

    return creds


def _calendar_service():
    global _service
    if _service is None:
        _service = build("calendar", "v3", credentials=_get_credentials(), cache_discovery=False)
    return _service


def create_event(summary: str, description: str, start_iso: str, end_iso: str, popup_minutes_before: int = 0) -> str:
    """Creates an event on the primary calendar with a popup reminder override.
    Returns the new event's ID (needed later to delete it)."""
    body = {
        "summary": summary,
        "description": description,
        "start": {"dateTime": start_iso},
        "end": {"dateTime": end_iso},
        "reminders": {"useDefault": False, "overrides": [{"method": "popup", "minutes": popup_minutes_before}]},
    }
    event = _calendar_service().events().insert(calendarId="primary", body=body).execute()
    return event["id"]


def delete_event(event_id: str) -> None:
    """No-ops (doesn't raise) if the event is already gone (404/410) —
    someone may have deleted it manually, which is fine."""
    try:
        _calendar_service().events().delete(calendarId="primary", eventId=event_id).execute()
    except HttpError as exc:
        if exc.resp.status not in (404, 410):
            raise


DONE_MARKER = "✅ [DONE"  # summaries starting with this are treated as already marked done


def mark_event_done(event_id: str, resolution: str | None = None) -> None:
    """
    Relabel a resolved loan's reminder event instead of deleting it, so past
    reminders stay visible on the calendar as a trail rather than vanishing.
    Prepends a done tag (plus the resolution — "repaid"/"defaulted" — if
    known) to the summary, and clears the popup override so it can't still
    fire for something that's already resolved.

    No-ops (doesn't raise) if the event is already gone (404/410, e.g.
    deleted manually) or already marked done (idempotent — safe to call more
    than once for the same event_id).
    """
    try:
        service = _calendar_service()
        event = service.events().get(calendarId="primary", eventId=event_id).execute()
        summary = event.get("summary", "")
        if summary.startswith(DONE_MARKER):
            return
        tag = f"{DONE_MARKER} — {resolution}] " if resolution else f"{DONE_MARKER}] "
        event["summary"] = f"{tag}{summary}"
        event["reminders"] = {"useDefault": False, "overrides": []}
        service.events().patch(calendarId="primary", eventId=event_id, body=event).execute()
    except HttpError as exc:
        if exc.resp.status not in (404, 410):
            raise
