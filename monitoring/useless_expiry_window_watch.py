"""
Offerbook USELESS Expiry-Window Watch
========================================
Daily digest: of every currently-ACTIVE USDC-principal loan against USELESS
collateral (platform-wide, any lender), which ones expire inside a given
time-of-day window in US Eastern time (default 01:00-07:00 ET)?

Matching is on time-of-day only, not a specific calendar date -- a loan
expiring at 04:30 ET three weeks from now matches just as much as one
expiring tonight.

Two sections, always both sent (this is a status report, not an
alert-on-event -- silence would be indistinguishable from "didn't run"):
  - YOUR LOANS IN THE WINDOW: active loans where the lender is one of
    OFFERBOOK_PORTFOLIO_WALLETS (.env, comma-separated -- same var
    breakeven_check.py/portfolio_health.py/liquidity_check.py read).
  - EVERY loan in the window, any lender -- the platform-wide picture.

Meant to run once a day (see .github/workflows/useless_expiry_window_watch.yml)
well before the window itself so there's lead time to react -- no dedup
state is kept, since a daily status report is supposed to repeat itself
when nothing's changed, unlike loan_watch_notify.py's alert-once pattern.

Usage:
  python useless_expiry_window_watch.py
  python useless_expiry_window_watch.py --window-start 2 --window-end 7
  python useless_expiry_window_watch.py --no-email        # console only

Required env vars for email (set as GitHub Actions secrets -- never committed):
  SMTP_FROM_EMAIL    - Gmail address to send from     (skipped with a warning if unset)
  SMTP_APP_PASSWORD  - Gmail App Password for that address
  NOTIFY_EMAIL_TO    - recipient address
  OFFERBOOK_PORTFOLIO_WALLETS - comma-separated wallets to check as "yours" (lender side)
"""
from __future__ import annotations

import argparse
import logging
import os
import smtplib
import sys
from datetime import datetime
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

load_dotenv()

# Shared modules live in ../lib — see README's repo-layout note.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import offerbook_common as _common

API_BASE = os.getenv("OFFERBOOK_API_BASE", "https://api.offerbook.jup.ag/api/v1")
PAGE_SIZE = 100

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USELESS_MINT = "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk"
ET = ZoneInfo("America/New_York")

WINDOW_START_HOUR_DEFAULT = 1  # inclusive, ET
WINDOW_END_HOUR_DEFAULT = 7    # exclusive, ET

PORTFOLIO_WALLETS = [w.strip() for w in os.getenv("OFFERBOOK_PORTFOLIO_WALLETS", "").split(",") if w.strip()]

SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD")
NOTIFY_EMAIL_TO = os.getenv("NOTIFY_EMAIL_TO")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("useless_expiry_window_watch")

SESSION = requests.Session()


def _fetch_all_pages(endpoint: str, params: dict | None = None) -> list[dict]:
    return _common.fetch_all_pages(SESSION, API_BASE, endpoint, params, PAGE_SIZE)


def _parse_ts(t: str) -> datetime:
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def fetch_active_useless_loans() -> list[dict]:
    """Every currently-active USDC-principal loan against USELESS collateral,
    platform-wide, any lender."""
    loans = []
    for l in _fetch_all_pages("/loans/status/active"):
        pmint = l.get("principalMint") or _common._mint_from_asset(l.get("principal", {}))
        cmint = l.get("collateralMint") or _common._mint_from_asset(l.get("collateral", {}))
        if pmint == USDC_MINT and cmint == USELESS_MINT:
            loans.append(l)
    return loans


def build_rows(loans: list[dict], window_start: int, window_end: int) -> list[dict]:
    """One row per active loan whose expiredAt falls in [window_start,
    window_end) ET, by hour-of-day only -- the calendar date doesn't
    matter, only what time it expires at. Sorted soonest-to-expire first."""
    rows = []
    for l in loans:
        expires = _parse_ts(l["expiredAt"])
        expires_et = expires.astimezone(ET)
        if not (window_start <= expires_et.hour < window_end):
            continue
        created_et = _parse_ts(l["createdAt"]).astimezone(ET)
        meta = l.get("metadata") or {}
        rows.append({
            "pubkey": l.get("pubkey", ""),
            "borrower": l.get("borrower", ""),
            "lender": l.get("lender", ""),
            "principal_usd": meta.get("startPrincipalAmountUsd") or 0.0,
            "created_et": created_et,
            "expires_et": expires_et,
            "extendable": l.get("extendable", False),
            "rollover_count": len(meta.get("extensions") or []),
            "is_mine": l.get("lender") in PORTFOLIO_WALLETS,
        })
    rows.sort(key=lambda r: r["expires_et"])
    return rows


def _describe_row(r: dict) -> str:
    return (
        f"  pubkey      : {r['pubkey']}\n"
        f"  borrower    : {r['borrower']}\n"
        f"  lender      : {r['lender']}{'  <-- YOURS' if r['is_mine'] else ''}\n"
        f"  principal   : ${r['principal_usd']:,.2f}\n"
        f"  originated  : {r['created_et'].strftime('%Y-%m-%d %H:%M %Z')}\n"
        f"  expires     : {r['expires_et'].strftime('%Y-%m-%d %H:%M %Z')}\n"
        f"  extendable  : {r['extendable']}   rollovers so far: {r['rollover_count']}\n"
    )


def build_report(rows: list[dict], window_start: int, window_end: int) -> tuple[str, str]:
    """(subject, body) for the daily email/console report."""
    mine = [r for r in rows if r["is_mine"]]
    window_label = f"{window_start:02d}:00-{window_end:02d}:00 ET"

    lines = [
        f"USELESS expiry-window watch -- {window_label}",
        f"({len(rows)} active loan(s) platform-wide currently land in this window, "
        f"{len(mine)} of them yours)",
        "",
    ]

    lines.append("=" * 70)
    lines.append(f"YOUR LOANS IN THE WINDOW ({len(mine)})")
    lines.append("=" * 70)
    if mine:
        for r in mine:
            lines.append("")
            lines.append(_describe_row(r).rstrip())
    else:
        lines.append("  None -- nothing of yours currently expires in this window.")

    lines.append("")
    lines.append("=" * 70)
    lines.append(f"ALL LOANS IN THE WINDOW, ANY LENDER ({len(rows)})")
    lines.append("=" * 70)
    if rows:
        for r in rows:
            lines.append("")
            lines.append(_describe_row(r).rstrip())
    else:
        lines.append("  None -- no active USELESS loan currently expires in this window.")

    body = "\n".join(lines)
    subject = (
        f"Offerbook: {len(rows)} USELESS loan(s) in the {window_label} window"
        + (f" -- {len(mine)} YOURS" if mine else " -- none yours")
    )
    return subject, body


def send_email(subject: str, body: str) -> None:
    if not (SMTP_FROM_EMAIL and SMTP_APP_PASSWORD and NOTIFY_EMAIL_TO):
        log.warning("SMTP env vars not set — skipping email: %s", subject)
        return
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = SMTP_FROM_EMAIL
    msg["To"] = NOTIFY_EMAIL_TO
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(SMTP_FROM_EMAIL, SMTP_APP_PASSWORD)
        server.send_message(msg)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--window-start", type=int, default=WINDOW_START_HOUR_DEFAULT,
                         help=f"Window start hour, ET, inclusive (default {WINDOW_START_HOUR_DEFAULT}).")
    parser.add_argument("--window-end", type=int, default=WINDOW_END_HOUR_DEFAULT,
                         help=f"Window end hour, ET, exclusive (default {WINDOW_END_HOUR_DEFAULT}).")
    parser.add_argument("--no-email", action="store_true", help="Console output only — skip email.")
    args = parser.parse_args()

    if not PORTFOLIO_WALLETS:
        log.warning("OFFERBOOK_PORTFOLIO_WALLETS is unset — the 'YOUR LOANS' section will always be empty.")

    log.info("Fetching active USELESS/USDC loans …")
    loans = fetch_active_useless_loans()
    log.info("  → %d active loan(s) on this pair", len(loans))

    rows = build_rows(loans, args.window_start, args.window_end)
    subject, body = build_report(rows, args.window_start, args.window_end)

    print(body)

    if not args.no_email:
        send_email(subject, body)
        log.info("Emailed: %s", subject)


if __name__ == "__main__":
    main()
