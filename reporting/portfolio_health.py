"""
Offerbook Portfolio Health Check
==================================
Read-only lender-side report across one or more of your own wallets:

  - Open loan risk: live LTV (recomputed from current prices, not the
    stale LTV at origination) vs. AT_RISK_LTV / UNDERWATER_LTV thresholds,
    plus days-to-expiry (or already-overdue) flagging.
  - Realized performance: net interest earned on repaid loans (interest
    converted to USD via the platform's proportional formula, minus the
    actual repay fee charged) plus collateral kept on defaulted loans
    (valued at default time) minus the principal lost — same formula
    pnl_leaderboard.py uses platform-wide, scoped here to your wallets.
    PLUS interest actually collected on in-place loan extensions/rollovers
    (see compute_realized_pnl / _extension_events): Offerbook lets a loan's
    term be extended in place — same pubkey, stays (or, if since resolved,
    stayed) "active" through the extension, expiredAt pushed forward — and
    the borrower pays the full completed term's interest to the lender AT
    that moment (metadata.extensions[].interestPaid/repayFee), same as a
    real repayment. That money is real and already in your escrow, but the
    loan's top-level interest/repaymentAmount fields only ever describe its
    CURRENT (if still active) or FINAL (if since repaid/defaulted) term, so
    without this it's silently dropped from realized PNL forever — not
    delayed, just gone, for every rolled-over loan. Confirmed against live
    data to affect ~12% of active loans at any given time, not an edge case.
    Also broken out into trailing realized-earnings windows (last 24h/7d/
    14d/YTD) using each resolved loan's updatedAt (repaid/defaulted) or each
    extension's own "at" timestamp (rollovers) as a proxy for when it was
    actually earned (the API has no dedicated repaidAt/defaultedAt field),
    alongside the existing all-time total.
  - ROI: realized PNL (all-time and YTD) as a % of your capital base —
    from Offerbook's own /users/{address}/escrow-summary endpoint
    (netDepositedUsd = lifetime deposits minus withdrawals, in USD at each
    movement's own price; interest credited to a lender is deliberately
    excluded from this figure by the platform itself, so yield never gets
    counted as capital). Summed across every wallet checked this run. If any
    wallet has unpriced capital movements (a deposit/withdrawal the platform
    couldn't price), that wallet's contribution is flagged as an
    understatement rather than silently treated as complete. YTD = resolved
    since Jan 1 of the current year — currently equal to all-time, since
    Offerbook itself is younger than a year, but computed properly so it's
    correct once that stops being true.

    If you also spend out of the same wallet(s) (not just lending capital),
    raw netDepositedUsd is misleading: every personal withdrawal shrinks it,
    which inflates PNL/deposited even though nothing about trading
    performance changed. Pass --reset-capital-baseline to lock in a snapshot
    instead — from that point on, withdrawals are treated as coming out of
    profit, not capital (new deposits still count), until you reset again.
    State lives in portfolio_capital_baseline.json (gitignored, wallet-keyed
    — same privacy treatment as portfolio_reminder_state.json).
  - Portfolio size: open principal (live value) + accrued interest owed on
    active loans - current underwater losses + idle balance (USDC, SOL, and
    every OTHER token sitting in wallet + escrow — e.g. collateral kept
    after a default, priced live). A single mark-to-market figure for total
    value under your control right now — capital actively lent out plus
    capital just sitting idle, in whatever form — not just the raw
    active-loan principal.
  - Wallet/escrow balances (SOL for gas, USDC for capital on hand), plus a
    breakdown of every OTHER token held (any nonzero balance, wallet or
    escrow, that isn't SOL/USDC) with its live USD value — this is what
    picks up default-seized collateral you're holding onto rather than
    immediately selling.
  - Capital freeing up: principal (USD) of active loans due within the next
    24h / 48h / 72h — an optimistic estimate (assumes on-schedule repayment,
    not default) of how much capital should become available to redeploy,
    for planning ahead on new lending.
  - Projected weekly earnings: each active loan's own accrued interest (net
    of repay fee) normalized to a 7-day rate off its own duration, then
    summed — "if every currently-open loan kept renewing forever at exactly
    its current principal/APY/duration, what would the whole book earn per
    week". A run-rate snapshot of CURRENT terms, not a forecast: it assumes
    every renewal reprices identically and nothing defaults, neither of
    which is realistic over any real stretch of time — treat it as "what
    I'm on pace for right now," not a guarantee.
  - Volume: total USD principal (at origination) of every loan lent,
    counted the moment it's created regardless of current status —
    VOLUME_WINDOW_DAYS (7) trailing-day rolling total and all-time, per
    wallet and combined across the portfolio.
  - Google Calendar reminder sync: diffs currently-active loans against
    portfolio_reminder_state.json (last-known set of tracked reminders)
    and, by default, directly syncs the result to your Google Calendar via
    google_calendar_client.py (its own OAuth client, independent of any
    Claude/MCP connector) — creating an "expires in 30min" popup reminder
    for every active loan that doesn't have one yet, and marking the
    reminder done (relabeled, popup cleared — not deleted, so there's still
    a trail of past loans on the calendar) for any previously-tracked loan
    that's since resolved (repaid/defaulted).

    Also detects RENEWED loans: Offerbook lets a loan's term be extended in
    place (same pubkey, stays "active", expiredAt/updatedAt move forward,
    extensionCount ticks up) — confirmed against live data to affect ~12%
    of active loans at any given time, not an edge case. A loan whose
    tracked expiry no longer matches its current expiredAt gets its old
    reminder marked done (tagged "renewed", not repaid/defaulted) AND a
    fresh reminder created for the new deadline — otherwise the original
    reminder silently keeps pointing at a date that no longer applies.

    Requires one-time setup — see google_calendar_client.py's docstring.
    Pass --no-calendar-sync to just refresh portfolio_reminder_sync_plan.json
    without touching Calendar (e.g. before you've done that setup).

Never signs or submits anything on Offerbook — read-only there, no private
key needed. (It does create/update Google Calendar events, per the above.)

Wallets to check come from OFFERBOOK_PORTFOLIO_WALLETS in .env (comma-
separated addresses) so the addresses themselves never appear in this
file — .env is gitignored, so this script stays safe to commit publicly
even though it's your own wallets being reported on. Override with
--wallets for a one-off check without touching .env.

Emails the same content that's printed to console once the run finishes, so
a scheduled/unattended run (see
.github/workflows/portfolio_health_report.yml) is actually observable
without SSHing in to read logs — but reformatted for reading in an inbox
rather than a terminal (see format_report_for_email): no per-line
timestamp/log-level prefix, no bare "="-repeated divider lines — console
output itself is completely unchanged, this only affects the emailed copy.
Pass --no-email to skip emailing and just print to console. Requires
SMTP_FROM_EMAIL / SMTP_APP_PASSWORD / NOTIFY_EMAIL_TO (same vars
loan_watch_notify.py/competitor_timing_report.py use) — skipped with a
warning if unset, same as those scripts. If the run raises partway through,
whatever was logged up to that point is still emailed (with the traceback
appended) before the exception propagates — an unattended run failing
silently is worse than one that emails you why.

Usage:
  python portfolio_health.py
  python portfolio_health.py --wallets <addr1>,<addr2>
  python portfolio_health.py --risk-ltv 0.80 --expiry-hours 24
  python portfolio_health.py --no-calendar-sync
  python portfolio_health.py --no-email
  python portfolio_health.py --reset-capital-baseline   # lock in today's net deposited as the ROI baseline
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText

import requests
from dotenv import load_dotenv

load_dotenv()

# Shared modules live in ../lib (including google_calendar_client, imported
# lazily further down) — see README's repo-layout note.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import offerbook_common as _common
from offerbook_common import _mint_from_asset

API_BASE = os.getenv("OFFERBOOK_API_BASE", "https://api.offerbook.jup.ag/api/v1")
SOLANA_RPC = os.getenv("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
JUPITER_PRICE_API = "https://api.jup.ag/price/v3"
JUPITER_API_KEY = os.getenv("JUPITER_API_KEY", "")
DEXSCREENER_API = "https://api.dexscreener.com/latest/dex/tokens"

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6
SOL_MINT = "So11111111111111111111111111111111111111112"
SOL_DECIMALS = 9
PAGE_SIZE = 100

# Both classic SPL and Token-2022 mints show up as "other holdings" (e.g. a
# defaulted loan's seized collateral) — getTokenAccountsByOwner needs a
# separate call per token program, there's no single filter that covers both.
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

KNOWN_DECIMALS = _common.KNOWN_DECIMALS
KNOWN_SYMBOLS = _common.KNOWN_SYMBOLS

AT_RISK_LTV = 0.85       # live LTV at/above this: approaching underwater, flagged as a warning
UNDERWATER_LTV = 1.0     # live LTV at/above this: collateral is worth less than principal
EXPIRY_WARNING_HOURS = 48  # active loans due within this window (or already overdue) get flagged
DISPLAY_TZ = timezone(timedelta(hours=1))  # exact expiry timestamps in the expiring-soon table are
                                             # shown in this timezone (UTC+1) alongside the relative
                                             # countdown, since "due in 4.2h" alone doesn't tell you
                                             # the actual clock time to plan around

REMINDER_MINUTES_BEFORE = 30  # how far ahead of a loan's expiry its calendar reminder should fire
REMINDER_STATE_PATH = os.path.join(os.path.dirname(__file__), "portfolio_reminder_state.json")
REMINDER_SYNC_PLAN_PATH = os.path.join(os.path.dirname(__file__), "portfolio_reminder_sync_plan.json")

# {wallet: {"baseline_deposited_usd", "baseline_withdrawn_usd", "baseline_net_usd",
# "captured_at"}} — a per-wallet snapshot of escrow-summary totals at the moment
# --reset-capital-baseline was last run for that wallet. See compute_capital_base()
# for how this turns "withdrawals don't reduce invested capital going forward"
# into an actual number.
CAPITAL_BASELINE_PATH = os.path.join(os.path.dirname(__file__), "portfolio_capital_baseline.json")

VOLUME_WINDOW_DAYS = 7  # "this week" volume = capital committed (originated OR rolled over via an
                          # in-place extension — see compute_volume) in the trailing N days (rolling
                          # window from now, not calendar-week-aligned)

INTEREST_REPAY_FEE_RATE = 0.10  # platform fee taken from interest at repayment — measured directly
                                  # off 158 of your own repaid loans (mean/median both 0.100001,
                                  # range 0.09992-0.10005 — a flat 10%, not APY/market dependent).
                                  # Applied to active loans' committed interest since Offerbook makes
                                  # the full term's interest due regardless of early repayment.

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("portfolio_health")

SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL")
SMTP_APP_PASSWORD = os.getenv("SMTP_APP_PASSWORD")
NOTIFY_EMAIL_TO = os.getenv("NOTIFY_EMAIL_TO")

SESSION = requests.Session()

# ---------------------------------------------------------------------------
# Fetch helpers
# ---------------------------------------------------------------------------

def _fetch_all_pages(endpoint: str, params: dict | None = None) -> list[dict]:
    return _common.fetch_all_pages(SESSION, API_BASE, endpoint, params, PAGE_SIZE, sleep_secs=0.1)


SOLANA_RPC_MAX_RETRIES = 6

def _solana_rpc(payload: dict) -> dict:
    """POST to SOLANA_RPC with retry/backoff on 429 — the public
    mainnet-beta endpoint rate-limits aggressively, and every wallet checked
    costs 4+ sequential RPC calls (getBalance, getTokenAccountsByOwner x3),
    so a 2-wallet run alone is enough to trip it. Honors a Retry-After
    header if the endpoint sends one, otherwise backs off exponentially
    (1s, 2s, 4s, 8s, 16s, 32s). Raises on the final attempt or any
    non-429 error, same as a bare requests.post(...).raise_for_status()."""
    delay = 1.0
    for attempt in range(SOLANA_RPC_MAX_RETRIES):
        resp = requests.post(SOLANA_RPC, json=payload, timeout=15)
        if resp.status_code == 429 and attempt < SOLANA_RPC_MAX_RETRIES - 1:
            retry_after = resp.headers.get("Retry-After")
            wait = float(retry_after) if retry_after else delay
            log.warning(
                "Solana RPC rate-limited (429) — retrying in %.1fs (attempt %d/%d) …",
                wait, attempt + 1, SOLANA_RPC_MAX_RETRIES,
            )
            time.sleep(wait)
            delay *= 2
            continue
        resp.raise_for_status()
        return resp.json()
    raise AssertionError("unreachable")  # loop always returns or raises above


def symbol_for(mint: str | None) -> str:
    if not mint:
        return "NFT"
    return KNOWN_SYMBOLS.get(mint, f"{mint[:6]}…{mint[-4:]}")


def fetch_wallet_sol_balance(wallet: str) -> int:
    """Lamports."""
    payload = {"jsonrpc": "2.0", "id": 1, "method": "getBalance", "params": [wallet]}
    return _solana_rpc(payload).get("result", {}).get("value", 0)


def fetch_wallet_token_balance(wallet: str, mint: str) -> int:
    """Raw token units, summed across every token account this wallet holds for `mint`."""
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
        "params": [wallet, {"mint": mint}, {"encoding": "jsonParsed"}],
    }
    accounts = _solana_rpc(payload).get("result", {}).get("value", [])
    return sum(
        int(a.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
             .get("tokenAmount", {}).get("amount", "0"))
        for a in accounts
    )


def fetch_escrow_balance(wallet: str, mint: str) -> int:
    resp = SESSION.get(f"{API_BASE}/escrows/holdings/{wallet}", timeout=30)
    resp.raise_for_status()
    for entry in resp.json():
        if entry.get("asset", {}).get("mint") == mint:
            return int(entry.get("amount", 0))
    return 0


def fetch_wallet_all_token_balances(wallet: str) -> dict[str, int]:
    """{mint: raw_amount} for every SPL/Token-2022 token account this wallet
    holds, any mint — used to value "other holdings" (e.g. collateral kept
    after a default) that aren't SOL or USDC. Zero-balance accounts are
    skipped (a closed/emptied token account still shows up from the RPC
    otherwise)."""
    balances: dict[str, int] = {}
    for program_id in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "getTokenAccountsByOwner",
            "params": [wallet, {"programId": program_id}, {"encoding": "jsonParsed"}],
        }
        for a in _solana_rpc(payload).get("result", {}).get("value", []):
            info = a.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
            mint = info.get("mint")
            amount = int(info.get("tokenAmount", {}).get("amount", "0"))
            if mint and amount > 0:
                balances[mint] = balances.get(mint, 0) + amount
    return balances


def fetch_escrow_all_holdings(wallet: str) -> dict[str, int]:
    """{mint: raw_amount} for every asset this wallet has sitting in
    Offerbook escrow, any mint. In practice this is only ever non-USDC if
    you've posted a borrowing-type offer (collateral backing a borrow
    proposal) — a lender who never borrows will only ever see USDC/SOL here,
    same as fetch_escrow_balance's single-mint version, just all at once."""
    resp = SESSION.get(f"{API_BASE}/escrows/holdings/{wallet}", timeout=30)
    resp.raise_for_status()
    balances: dict[str, int] = {}
    for entry in resp.json():
        mint = entry.get("asset", {}).get("mint")
        amount = int(entry.get("amount", 0))
        if mint and amount > 0:
            balances[mint] = balances.get(mint, 0) + amount
    return balances


def fetch_escrow_summary(wallet: str) -> dict | None:
    """Offerbook's own rollup of this wallet's lifetime capital movements —
    GET /users/{address}/escrow-summary. netDepositedUsd = lifetime deposits
    minus withdrawals in USD (interest credited to a lender is deliberately
    excluded from this figure by the platform itself, so it's a genuine
    cost-basis figure, not conflated with yield). Returns None (not zeros)
    if the request fails, so a transient error can't be mistaken for a
    wallet that's never deposited anything."""
    try:
        resp = SESSION.get(f"{API_BASE}/users/{wallet}/escrow-summary", timeout=30)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.warning("Couldn't fetch escrow summary for %s: %s", wallet, exc)
        return None


def fetch_user_yield_enabled(wallet: str) -> bool | None:
    """Whether this wallet has opted into Offerbook's JupLend escrow-yield
    feature (User.yieldEnabled — GET /user/{address}; toggled via POST
    /escrow-yield/enable|disable, not something this read-only script ever
    calls). Once on, idle escrow is swept into JupLend automatically and
    swept back automatically whenever a fill/withdrawal needs the cash —
    opt-in is per-wallet, not a platform default, so this is checked fresh
    per wallet rather than assumed. Returns None (not False) on a fetch
    failure, so a transient error can't be mistaken for "not enabled"."""
    try:
        resp = SESSION.get(f"{API_BASE}/user/{wallet}", timeout=30)
        resp.raise_for_status()
        return resp.json().get("yieldEnabled")
    except Exception as exc:
        log.warning("Couldn't fetch yield-enabled status for %s: %s", wallet, exc)
        return None


def fetch_yield_markets() -> list[dict]:
    """Platform-wide (not per-wallet) live JupLend rates Offerbook's escrow
    yield can currently earn — GET /yield/markets. Each entry's
    totalRateBps is supply + rewards APY for that market's underlying
    (USDC, USDT once it exists); same for every wallet, so fetched once per
    run rather than per wallet."""
    try:
        resp = SESSION.get(f"{API_BASE}/yield/markets", timeout=30)
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        log.warning("Couldn't fetch JupLend yield markets: %s", exc)
        return []


def _yield_apy_bps_for_mint(yield_markets: list[dict], mint: str) -> float | None:
    return next((m["totalRateBps"] for m in yield_markets if m.get("mint") == mint), None)


def fetch_escrow_transactions(wallet: str) -> list[dict]:
    """Every capital-movement row for this wallet's escrow, any kind —
    GET /users/{address}/escrow-transactions. Used here for the
    "yieldDeposited"/"yieldWithdrawn" rows specifically (see
    compute_yield_earned); the bulk of this list is the userFunded/
    userWithdrawn/loan-related rows fetch_escrow_summary() already
    aggregates platform-side, re-fetched per-row here only because that's
    the one place the actual JupLend sweep events live."""
    return _fetch_all_pages(f"/users/{wallet}/escrow-transactions")


def fetch_mint_decimals_onchain(mint: str) -> int | None:
    """Last-resort decimals lookup straight from the mint account, for a
    token neither Jupiter's price response nor KNOWN_DECIMALS covers —
    common for a long-tail/pump.fun token you only hold because you seized
    it as collateral. Works for both classic SPL and Token-2022 mints."""
    payload = {
        "jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }
    try:
        value = (_solana_rpc(payload).get("result") or {}).get("value")
        if value:
            return value["data"]["parsed"]["info"]["decimals"]
    except Exception as exc:
        log.warning("Couldn't fetch decimals on-chain for %s…: %s", mint[:8], exc)
    return None


def fetch_current_prices(mints: list[str]) -> tuple[dict[str, float], dict[str, int]]:
    """({mint: usd_price_per_whole_token}, {mint: decimals}), Jupiter batch first,
    DexScreener per-mint fallback for anything Jupiter doesn't cover."""
    mints = [m for m in dict.fromkeys(mints) if m]  # de-dupe, preserve order
    if not mints:
        return {}, {}

    prices: dict[str, float] = {}
    decimals: dict[str, int] = {}
    try:
        headers = {"x-api-key": JUPITER_API_KEY} if JUPITER_API_KEY else {}
        resp = SESSION.get(JUPITER_PRICE_API, params={"ids": ",".join(mints)}, headers=headers, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        prices = {mint: float(info["usdPrice"]) for mint, info in data.items() if info.get("usdPrice")}
        decimals = {mint: int(info["decimals"]) for mint, info in data.items() if info.get("decimals") is not None}
    except Exception as exc:
        log.warning("Jupiter batch price fetch failed: %s", exc)

    for mint in mints:
        if mint in prices:
            continue
        try:
            resp = SESSION.get(f"{DEXSCREENER_API}/{mint}", timeout=10)
            if not resp.ok:
                continue
            pairs = [p for p in (resp.json().get("pairs") or []) if p.get("chainId") == "solana" and p.get("priceUsd")]
            if not pairs:
                continue
            pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
            prices[mint] = float(pairs[0]["priceUsd"])
        except Exception:
            continue

    for mint in mints:
        if mint not in decimals:
            d = KNOWN_DECIMALS.get(mint)
            if d is not None:
                decimals[mint] = d
    return prices, decimals


def compute_live_ltv(
    principal_mint: str, collateral_mint: str, principal_raw: int, collateral_raw: int,
    prices: dict[str, float], decimals: dict[str, int],
) -> tuple[float | None, float | None, float | None]:
    """(ltv, principal_usd, collateral_usd) at CURRENT market prices — None,None,None
    if a price/decimals figure is missing for either side."""
    p_price = 1.0 if principal_mint == USDC_MINT else prices.get(principal_mint)
    c_price = prices.get(collateral_mint)
    p_decimals = USDC_DECIMALS if principal_mint == USDC_MINT else decimals.get(principal_mint)
    c_decimals = decimals.get(collateral_mint)
    if p_price is None or c_price is None or p_decimals is None or c_decimals is None:
        return None, None, None

    principal_usd = (principal_raw / 10 ** p_decimals) * p_price
    collateral_usd = (collateral_raw / 10 ** c_decimals) * c_price
    if collateral_usd <= 0:
        return None, principal_usd, collateral_usd
    return principal_usd / collateral_usd, principal_usd, collateral_usd

# ---------------------------------------------------------------------------
# Per-loan / per-wallet stats
# ---------------------------------------------------------------------------

def _resolved_at(l: dict) -> datetime | None:
    """When a repaid/defaulted loan was resolved. The API has no dedicated
    repaidAt/defaultedAt field, so updatedAt is used as the proxy — same
    convention defaulter_watch.py relies on for repaid loans."""
    try:
        return datetime.fromisoformat(l["updatedAt"].replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        return None


def _extension_at(ext: dict) -> datetime | None:
    try:
        return datetime.fromisoformat(ext["at"].replace("Z", "+00:00"))
    except (KeyError, ValueError, AttributeError):
        return None


def _extension_events(loans: list[dict], wallet: str) -> list[dict]:
    """Every in-place term extension ("rollover") across `wallet`'s loans,
    regardless of that loan's current status. Offerbook lets a loan's term be
    extended in place — same pubkey, expiredAt pushed forward, extensionCount
    ticks up — and the borrower actually pays the full term's interest to the
    lender AT that moment (metadata.extensions[].interestPaid /
    repayFee), same as a real repayment. A loan that's been extended keeps
    that history in metadata.extensions[] permanently, including AFTER it
    finally repays/defaults for good — so this must be scanned across
    active+repaid+defaulted, not just active, or every earlier term's
    interest on a loan that was rolled over before its final resolution is
    silently dropped. See build_reminder_sync_plan's docstring for the
    same underlying mechanism (there used to retarget calendar reminders,
    here used to not lose the interest actually collected)."""
    return [
        ext
        for l in loans if l.get("lender") == wallet
        for ext in (l.get("metadata") or {}).get("extensions") or []
    ]


def compute_realized_pnl(
    repaid: list[dict], defaulted: list[dict], active: list[dict], wallet: str, since: datetime | None = None,
) -> dict:
    """Realized PNL for one wallet as lender — same formula as pnl_leaderboard.py:
    net interest on repaid loans (interest/principalAmount * startPrincipalAmountUsd,
    minus the actual repay fee charged), plus kept collateral on defaults (valued at
    default time) minus the principal lost, PLUS interest actually collected on
    any in-place loan extension/rollover (see _extension_events) — real money paid
    to the lender that a loan's top-level `interest`/`repaymentAmount` fields never
    reflect once it's been rolled over, since those only ever describe the loan's
    CURRENT (for active) or FINAL (for repaid) term.

    If `since` is given, only counts loans resolved (see _resolved_at) / extensions
    that happened on/after that time — used for the trailing 24h/7d/14d
    realized-earnings windows, as opposed to the default all-time figure (since=None).
    """
    mine_repaid = [l for l in repaid if l.get("lender") == wallet]
    mine_defaulted = [l for l in defaulted if l.get("lender") == wallet]
    if since is not None:
        mine_repaid = [l for l in mine_repaid if (ts := _resolved_at(l)) is not None and ts >= since]
        mine_defaulted = [l for l in mine_defaulted if (ts := _resolved_at(l)) is not None and ts >= since]

    interest_usd = fees_usd = defaulted_pnl_usd = principal_repaid_usd = 0.0
    for l in mine_repaid:
        principal_amount = l.get("principalAmount") or 0
        if principal_amount == 0:
            continue
        meta = l.get("metadata") or {}
        start_principal_usd = meta.get("startPrincipalAmountUsd") or 0.0
        principal_repaid_usd += start_principal_usd
        interest = l.get("interest") or 0
        gross = (interest / principal_amount) * start_principal_usd
        repay_fee_usd = ((meta.get("fees") or {}).get("repay") or {}).get("amountUsd") or 0.0
        interest_usd += gross
        fees_usd += repay_fee_usd

    for l in mine_defaulted:
        meta = l.get("metadata") or {}
        start_principal_usd = meta.get("startPrincipalAmountUsd") or 0.0
        end_collateral_usd = meta.get("endCollateralAmountUsd")
        if end_collateral_usd is None:
            end_collateral_usd = meta.get("startCollateralAmountUsd") or 0.0
        defaulted_pnl_usd += end_collateral_usd - start_principal_usd

    extension_events = _extension_events(repaid + defaulted + active, wallet)
    if since is not None:
        extension_events = [e for e in extension_events if (ts := _extension_at(e)) is not None and ts >= since]
    extension_interest_usd = sum(e.get("interestPaidUsd") or 0.0 for e in extension_events)
    extension_fees_usd = sum(((e.get("repayFee") or {}).get("amountUsd")) or 0.0 for e in extension_events)
    interest_usd += extension_interest_usd
    fees_usd += extension_fees_usd

    net_pnl_usd = interest_usd - fees_usd + defaulted_pnl_usd
    resolved_count = len(mine_repaid) + len(mine_defaulted)
    default_rate = (len(mine_defaulted) / resolved_count * 100) if resolved_count else None

    return {
        "repaid_count": len(mine_repaid),
        "defaulted_count": len(mine_defaulted),
        "principal_repaid_usd": principal_repaid_usd,
        "interest_usd": interest_usd,
        "fees_usd": fees_usd,
        "defaulted_pnl_usd": defaulted_pnl_usd,
        "net_pnl_usd": net_pnl_usd,
        "default_rate": default_rate,
        "extension_count": len(extension_events),
        "extension_interest_usd": extension_interest_usd,
    }


def compute_yield_earned(escrow_txs: list[dict], usdc_apy_bps: float | None, now: datetime, since: datetime | None = None) -> dict:
    """Estimated USD earned from Offerbook's JupLend escrow-yield opt-in
    (see fetch_user_yield_enabled / POST /escrow-yield/enable) — a
    SEPARATE income stream from lending PNL above: interest on idle
    escrow cash sitting in JupLend between fills, not interest from an
    active loan.

    NOT computed as Σwithdrawn − Σdeposited (that was tried first and is
    wrong): idle escrow is swept into JupLend continuously as a side
    effect of NORMAL operation ("yieldDeposited") and swept straight back
    out the moment ANY fill/offer/withdrawal needs the cash
    ("yieldWithdrawn") — this isn't one deposit-then-withdraw cycle, it's
    dozens of overlapping ones. That delta is dominated by PRINCIPAL
    moving back and forth (thousands of dollars), not yield (actually
    tens of dollars at these APYs/durations), and swings wildly positive
    or negative purely depending on whether more happens to be parked
    than withdrawn at the moment you happen to look — not a meaningful
    profit figure at all.

    Instead: replay every yieldDeposited/yieldWithdrawn row in
    chronological order to reconstruct the actual JupLend-parked balance
    over time (+amountUsd on deposit into JupLend, -amountUsd on
    withdrawal back to escrow), then integrate balance x elapsed-time x
    APY across every interval the position was actually sitting parked —
    real interest, not principal float. Uses TODAY's live APY
    (usdc_apy_bps, from GET /yield/markets) applied across the whole
    history, since JupLend rates float with utilisation and historical
    rate snapshots aren't in this log — an ESTIMATE, not an exact
    reconciliation, but not swamped by principal churn the way the naive
    delta was.

    If `since` is given, only the portion of each parked interval on/after
    that time is counted — same trailing-window convention
    compute_realized_pnl's `since` uses — but the running balance itself
    is still reconstructed from the FULL history (a window can't tell how
    much was parked at its own start otherwise)."""
    if usdc_apy_bps is None:
        return {"estimated_earned_usd": None, "currently_parked_usd": 0.0, "sweep_count": 0}

    events = []
    for t in escrow_txs:
        kind = t.get("kind")
        if kind not in ("yieldDeposited", "yieldWithdrawn"):
            continue
        at = t.get("at")
        try:
            ts = datetime.fromisoformat(at.replace("Z", "+00:00")) if at else None
        except ValueError:
            ts = None
        if ts is None:
            continue
        delta = (t.get("amountUsd") or 0.0) * (1 if kind == "yieldDeposited" else -1)
        events.append((ts, delta))
    events.sort(key=lambda e: e[0])

    apy = usdc_apy_bps / 10000
    year_secs = 365 * 86400
    balance = 0.0
    earned = 0.0
    sweep_count = 0
    prev_ts = None
    for ts, delta in events:
        if prev_ts is not None and balance > 0:
            interval_start = max(prev_ts, since) if since else prev_ts
            if ts > interval_start:
                earned += balance * apy * (ts - interval_start).total_seconds() / year_secs
        if since is None or ts >= since:
            sweep_count += 1
        balance += delta
        prev_ts = ts
    if prev_ts is not None and balance > 0:
        interval_start = max(prev_ts, since) if since else prev_ts
        if now > interval_start:
            earned += balance * apy * (now - interval_start).total_seconds() / year_secs

    return {
        "estimated_earned_usd": earned,
        "currently_parked_usd": max(0.0, balance),
        "sweep_count": sweep_count,
    }


def compute_volume(all_loans: list[dict], wallet: str, since: datetime | None) -> float:
    """
    Total USD principal this wallet has ever put to work as lender,
    optionally restricted to capital committed on/after `since`. Counts
    TWO kinds of events, each the moment capital was actually committed
    for a new term, regardless of the loan's current status
    (active/repaid/defaulted) — this measures capital put to work, not
    capital currently at risk or already resolved:

      1. Origination — startPrincipalAmountUsd, dated by the loan's own
         createdAt.
      2. Each in-place extension/rollover — that extension's own
         principalAmountUsd (same shape as startPrincipalAmountUsd, just
         re-committed for the NEW term rather than the first; falls back
         to the loan's own startPrincipalAmountUsd if an individual
         extension is missing it — same convention pnl_leaderboard.py's
         rollover-volume column uses), dated by that extension's own "at"
         timestamp (same convention compute_realized_pnl/_extension_events
         use for extension interest) — otherwise a loan rolled over 4
         times (real example: re-committing the same ~$1,900 principal 4
         extra times) would only ever count as ONE origination's worth of
         volume, even though 5x the capital was actually redeployed.

    `all_loans` should be active+defaulted+repaid combined for a true
    total (extensions on a loan that's since resolved are still in its
    metadata.extensions[] permanently, same as compute_realized_pnl relies
    on).
    """
    total = 0.0
    for l in all_loans:
        if l.get("lender") != wallet:
            continue
        if since is None:
            created_at = None
        else:
            try:
                created_at = datetime.fromisoformat(l["createdAt"].replace("Z", "+00:00"))
            except (KeyError, ValueError):
                created_at = None
        if since is None or (created_at is not None and created_at >= since):
            meta = l.get("metadata") or {}
            total += meta.get("startPrincipalAmountUsd") or 0.0

        start_principal_usd = (l.get("metadata") or {}).get("startPrincipalAmountUsd") or 0.0
        for ext in (l.get("metadata") or {}).get("extensions") or []:
            if since is not None:
                ext_at = _extension_at(ext)
                if ext_at is None or ext_at < since:
                    continue
            total += ext.get("principalAmountUsd") or start_principal_usd
    return total


def build_active_loan_rows(active: list[dict], wallet: str, prices: dict, decimals: dict, now: datetime) -> list[dict]:
    rows = []
    for l in active:
        if l.get("lender") != wallet:
            continue
        pmint = l.get("principalMint") or _mint_from_asset(l.get("principal", {}))
        cmint = l.get("collateralMint") or _mint_from_asset(l.get("collateral", {}))
        principal_raw = l.get("principalAmount") or 0
        collateral_raw = l.get("collateralAmount") or 0

        live_ltv, live_principal_usd, live_collateral_usd = compute_live_ltv(
            pmint, cmint, principal_raw, collateral_raw, prices, decimals
        )
        meta = l.get("metadata") or {}
        start_principal_usd = meta.get("startPrincipalAmountUsd")
        start_collateral_usd = meta.get("startCollateralAmountUsd")
        origination_ltv = (
            start_principal_usd / start_collateral_usd
            if start_principal_usd and start_collateral_usd else None
        )

        expired_at = None
        hrs_left = None
        try:
            expired_at = datetime.fromisoformat(l["expiredAt"].replace("Z", "+00:00"))
            hrs_left = (expired_at - now).total_seconds() / 3600.0
        except (KeyError, ValueError):
            pass

        # Unrealized profit: interest on this platform is NOT prorated by
        # elapsed time — a borrower owes the FULL interest for the loan's
        # whole term regardless of when (or whether, before default) they
        # repay. So the entire committed interest counts from the moment the
        # loan is active, net of the platform's repay fee (a flat 10% of
        # gross interest — confirmed empirically across historical repaid
        # loans, see INTEREST_REPAY_FEE_RATE), only lost — replaced by
        # whatever collateral is seized instead — if the loan defaults.
        interest = l.get("interest") or 0
        accrued_interest_usd = None
        if principal_raw > 0 and start_principal_usd and interest:
            gross_interest_usd = (interest / principal_raw) * start_principal_usd
            accrued_interest_usd = gross_interest_usd * (1 - INTEREST_REPAY_FEE_RATE)

        principal_usd = live_principal_usd if live_principal_usd is not None else start_principal_usd

        # Current underwater loss: if this position had to be closed out right
        # now (borrower defaults, collateral seized at today's price), this is
        # how much of the principal wouldn't be covered by the collateral —
        # zero for healthy (non-underwater) positions. Only computable when a
        # live collateral price is available.
        underwater_loss_usd = 0.0
        if principal_usd is not None and live_collateral_usd is not None:
            underwater_loss_usd = max(0.0, principal_usd - live_collateral_usd)

        rows.append({
            "loan_id": l.get("pubkey", ""),
            "wallet": wallet,
            "borrower": l.get("borrower", ""),
            "collateral_symbol": symbol_for(cmint),
            "principal_usd": principal_usd,
            "apy_bps": l.get("apy", 0),
            "duration_secs": l.get("duration") or 0,
            "origination_ltv": origination_ltv,
            "live_ltv": live_ltv,
            "expired_at": expired_at,
            "hrs_left": hrs_left,
            "accrued_interest_usd": accrued_interest_usd,
            "underwater_loss_usd": underwater_loss_usd,
        })
    return rows

# ---------------------------------------------------------------------------
# Capital baseline (for ROI that isn't inflated by personal-spending withdrawals)
# ---------------------------------------------------------------------------
#
# Offerbook's own escrow-summary netDepositedUsd (deposits - withdrawals)
# treats every withdrawal as reducing invested capital — fine if the only
# withdrawals are ever "pulling my principal back out," but not if you also
# run personal spending out of the same wallet: pnl / netDepositedUsd then
# inflates as netDepositedUsd shrinks with every grocery run, even though
# nothing about trading performance changed.
#
# The fix: let the user "lock in" a baseline (via --reset-capital-baseline)
# — a snapshot of escrow-summary's raw totals at that moment. From then on,
# withdrawals are assumed to come out of profit, not capital, and are simply
# not subtracted; only NEW deposits (totalDepositedUsd rising above the
# snapshot) still add to the capital base. Re-running --reset-capital-baseline
# at any point re-anchors to the then-current live figure — e.g. right after
# a withdrawal you actually DO want to count as pulling capital out.
#
# Every run also auto-ratchets an EXISTING baseline forward on its own, no
# flag needed: if live netDepositedUsd has climbed above the currently locked
# baseline_net_usd, the only way that's possible is a genuine new deposit
# that outpaced any withdrawals since the last lock (withdrawals alone can
# only ever push netDepositedUsd down, never up) — so it's always safe to
# fold in. This doesn't change the CURRENT run's capital-base number
# (compute_capital_base's baseline + max(0, new deposits) formula already
# credits that deposit either way) — it just keeps the persisted baseline
# file from drifting further behind reality with every deposit, instead of
# silently relying on the delta from an ever-older anchor point. A wallet
# with no baseline yet is left alone either way (opting in is still an
# explicit --reset-capital-baseline decision).

def load_capital_baseline() -> dict:
    """{wallet: {"baseline_deposited_usd", "baseline_withdrawn_usd",
    "baseline_net_usd", "captured_at"}} for every wallet that's ever had
    --reset-capital-baseline run for it."""
    if not os.path.exists(CAPITAL_BASELINE_PATH):
        return {}
    try:
        with open(CAPITAL_BASELINE_PATH) as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {}


def save_capital_baseline(state: dict) -> None:
    with open(CAPITAL_BASELINE_PATH, "w") as fh:
        json.dump(state, fh, indent=2)


def _baseline_snapshot(summary: dict, now: datetime) -> dict:
    return {
        "baseline_deposited_usd": summary.get("totalDepositedUsd", 0.0),
        "baseline_withdrawn_usd": summary.get("totalWithdrawnUsd", 0.0),
        "baseline_net_usd": summary.get("netDepositedUsd", 0.0),
        "captured_at": now.isoformat(),
    }


def reset_capital_baseline(wallets: list[str], state: dict, now: datetime) -> dict:
    """Snapshots each wallet's CURRENT escrow-summary totals as its new
    baseline, overwriting any previous one (unconditionally — this is the
    explicit, manual --reset-capital-baseline path; see
    advance_capital_baseline_if_higher for the automatic every-run ratchet).
    Mutates and returns `state`; caller is responsible for calling
    save_capital_baseline() with it."""
    for wallet in wallets:
        summary = fetch_escrow_summary(wallet)
        if summary is None:
            log.warning("  %s: couldn't fetch escrow-summary — baseline NOT reset for this wallet.", wallet)
            continue
        state[wallet] = _baseline_snapshot(summary, now)
        log.info("  %s: baseline set to $%s net deposited (as of now).", wallet, f"{state[wallet]['baseline_net_usd']:,.2f}")
    return state


def advance_capital_baseline_if_higher(wallet: str, escrow_summary: dict | None, state: dict, now: datetime) -> bool:
    """Ratchets `wallet`'s locked baseline forward to the current live
    escrow-summary snapshot IF live netDepositedUsd has climbed above the
    currently locked baseline_net_usd — see section docstring above for why
    that's always safe to do unconditionally, every run, no flag needed.
    No-ops (returns False) for a wallet with no existing baseline, a failed
    escrow-summary fetch, or if netDepositedUsd hasn't cleared the locked
    value. Mutates `state` in place when it does advance; caller is
    responsible for calling save_capital_baseline() if this returns True for
    any wallet."""
    baseline = state.get(wallet)
    if baseline is None or escrow_summary is None:
        return False
    if escrow_summary.get("netDepositedUsd", 0.0) <= baseline["baseline_net_usd"]:
        return False
    state[wallet] = _baseline_snapshot(escrow_summary, now)
    return True


def compute_capital_base(wallet: str, escrow_summary: dict | None, baseline_state: dict) -> tuple[float | None, bool]:
    """The capital-base figure to use for THIS wallet's ROI denominator, and
    whether a baseline is actually active for it (vs. falling back to the
    raw live netDepositedUsd, pre-reset behavior).

    With a baseline: baseline_net + max(0, current_total_deposited -
    baseline_total_deposited) — the frozen baseline, plus credit for any
    genuinely NEW deposits made since the snapshot. Withdrawals since the
    snapshot are NOT subtracted, by design (see section docstring above).

    Without one (wallet was never reset, or the summary fetch failed):
    falls back to escrow_summary's raw netDepositedUsd (or None if that
    fetch also failed) — same as before this feature existed."""
    baseline = baseline_state.get(wallet)
    if escrow_summary is None:
        return (baseline["baseline_net_usd"] if baseline else None), bool(baseline)
    if baseline is None:
        return escrow_summary.get("netDepositedUsd"), False

    new_deposits = max(0.0, escrow_summary.get("totalDepositedUsd", 0.0) - baseline["baseline_deposited_usd"])
    return baseline["baseline_net_usd"] + new_deposits, True

# ---------------------------------------------------------------------------
# Calendar reminder sync plan
# ---------------------------------------------------------------------------
#
# This script never talks to Google Calendar directly — it has no OAuth
# credentials of its own. Instead it computes what WOULD need to change
# (given the loans that are currently active vs. REMINDER_STATE_PATH, the
# record of reminders already created) and writes that as a plan to
# REMINDER_SYNC_PLAN_PATH. Whatever actually has Calendar access reads that
# plan, creates new events and marks resolved loans' events done (never
# deletes them — see mark_event_done), and is responsible for writing the
# updated REMINDER_STATE_PATH back with the real event IDs — this script
# only ever reads that state file, never writes it.

def load_reminder_state() -> dict:
    """{loan_id: {"event_id": ..., "wallet": ..., "expires_at": ...}} for
    every loan that currently has a tracked Google Calendar reminder."""
    if not os.path.exists(REMINDER_STATE_PATH):
        return {}
    try:
        with open(REMINDER_STATE_PATH) as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError):
        return {}


def _build_reminder_create_entry(loan_id: str, r: dict, now: datetime) -> dict | None:
    """The "create" plan entry for one active loan row, or None if its
    reminder window (expiry - REMINDER_MINUTES_BEFORE) has already passed —
    creating a reminder for a window that's already gone would just be a
    calendar event that never fires. Shared by brand-new loans and loans
    that just got extended (see build_reminder_sync_plan)."""
    if r["expired_at"] is None:
        return None
    reminder_time = r["expired_at"] - timedelta(minutes=REMINDER_MINUTES_BEFORE)
    if reminder_time <= now:
        return None
    borrower = r["borrower"]
    borrower_short = f"{borrower[:6]}…{borrower[-4:]}" if borrower else "unknown"
    return {
        "loan_id": loan_id,
        "wallet": r["wallet"],
        "summary": f"Offerbook loan expiring in {REMINDER_MINUTES_BEFORE}min — {r['collateral_symbol']} ({borrower_short})",
        "description": (
            f"Wallet: {r['wallet']}\nBorrower: {borrower}\nCollateral: {r['collateral_symbol']}\n"
            f"Principal: ${r['principal_usd']:,.2f}\nAPY: {r['apy_bps']/100:.2f}%\n"
            f"Live LTV: {_fmt_pct(r['live_ltv'])}\nExpires: {_fmt_utc1(r['expired_at'])}"
        ),
        "reminder_time_utc": reminder_time.isoformat(),
        "expires_at_utc": r["expired_at"].isoformat(),
    }


def build_reminder_sync_plan(all_active_rows: list[dict], state: dict, now: datetime, resolutions: dict[str, str] | None = None) -> dict:
    """
    Diff every currently-active loan (across all wallets checked this run)
    against the last-known reminder state:
      - "create": active loans with no tracked reminder yet (brand new, OR
        just extended — see "renewed" below), whose
        (expiry - REMINDER_MINUTES_BEFORE) hasn't already passed.
      - "resolve": previously-tracked loans no longer in the active list —
        they must have resolved (repaid or defaulted) since the state was
        last updated, so their reminder is now stale. Rather than deleting
        it, it gets relabeled done on the calendar (see mark_event_done) so
        there's still a visible trail of past loans instead of the event
        just disappearing. `resolutions` (loan_id -> "repaid"/"defaulted"),
        when given, tags each entry with how it actually resolved.
      - Renewed loans: Offerbook lets a loan's term be EXTENDED in place —
        same pubkey, same "active" status throughout, extensionCount ticks
        up and expiredAt/updatedAt move forward (confirmed against live
        loans: ~12% of active loans on the platform have extensionCount > 0
        at any given time — not a rare edge case). A loan_id staying in
        `state` while its expiredAt changes is exactly this: the OLD
        calendar reminder now points at a deadline that no longer applies.
        These loan_ids get BOTH a "resolve" entry (old reminder relabeled
        done, tagged "renewed" — not repaid/defaulted, since the loan is
        still very much open) AND a fresh "create" entry for the new expiry.
    """
    active_by_id = {r["loan_id"]: r for r in all_active_rows if r.get("loan_id")}

    renewed_ids = {
        loan_id for loan_id, r in active_by_id.items()
        if loan_id in state and r["expired_at"] is not None
        and state[loan_id].get("expires_at") != r["expired_at"].isoformat()
    }

    to_create = []
    for loan_id, r in active_by_id.items():
        if loan_id in state and loan_id not in renewed_ids:
            continue
        entry = _build_reminder_create_entry(loan_id, r, now)
        if entry is not None:
            to_create.append(entry)

    resolutions = resolutions or {}
    to_resolve = [
        {
            "loan_id": loan_id, "event_id": entry.get("event_id"), "wallet": entry.get("wallet"),
            "resolution": resolutions.get(loan_id),
        }
        for loan_id, entry in state.items()
        if loan_id not in active_by_id
    ]
    to_resolve += [
        {
            "loan_id": loan_id, "event_id": state[loan_id].get("event_id"), "wallet": state[loan_id].get("wallet"),
            "resolution": "renewed",
        }
        for loan_id in renewed_ids
    ]

    return {"generated_at": now.isoformat(), "create": to_create, "resolve": to_resolve}


def write_reminder_sync_plan(plan: dict) -> None:
    with open(REMINDER_SYNC_PLAN_PATH, "w") as fh:
        json.dump(plan, fh, indent=2)


def save_reminder_state(state: dict) -> None:
    with open(REMINDER_STATE_PATH, "w") as fh:
        json.dump(state, fh, indent=2)


def sync_reminders_to_calendar(plan: dict, state: dict) -> None:
    """
    Actually creates new Google Calendar events and relabels resolved ones
    for `plan` (see build_reminder_sync_plan) via google_calendar_client,
    then updates and persists REMINDER_STATE_PATH to match — this is the
    only place that file gets written. Requires google_calendar_client's
    one-time OAuth setup (see that module's docstring); the very first call
    may open a browser window for you to grant access.

    Resolved loans are marked done (relabeled, reminder popup cleared) via
    mark_event_done rather than deleted — the event stays on the calendar
    as a trail of past loans instead of disappearing. Either way the loan
    is dropped from `state` once handled — EXCEPT a "renewed" resolution
    (see build_reminder_sync_plan), where the same loan_id also appears in
    plan["create"] for its new expiry. Resolve runs BEFORE create for
    exactly this reason: popping the old entry first, then letting create
    set the fresh one straight after, avoids the fresh entry getting
    immediately wiped by its own loan_id's resolve step.
    """
    try:
        import google_calendar_client as gcal
    except ImportError as exc:
        log.error(
            "Can't sync to Google Calendar — missing dependency (%s). Run: "
            "pip install google-auth google-auth-oauthlib google-api-python-client", exc,
        )
        return

    created = resolved = errors = 0
    for entry in plan["resolve"]:
        try:
            if entry.get("event_id"):
                gcal.mark_event_done(entry["event_id"], entry.get("resolution"))
            state.pop(entry["loan_id"], None)
            resolved += 1
        except Exception as exc:
            log.error("Failed to mark reminder done for loan %s: %s", entry["loan_id"], exc)
            errors += 1

    for entry in plan["create"]:
        try:
            start_dt = datetime.fromisoformat(entry["reminder_time_utc"])
            end_dt = start_dt + timedelta(minutes=5)
            event_id = gcal.create_event(entry["summary"], entry["description"], start_dt.isoformat(), end_dt.isoformat())
            state[entry["loan_id"]] = {
                "event_id": event_id, "wallet": entry["wallet"], "expires_at": entry["expires_at_utc"],
            }
            created += 1
        except Exception as exc:
            log.error("Failed to create reminder for loan %s: %s", entry["loan_id"], exc)
            errors += 1

    save_reminder_state(state)
    log.info("Calendar sync: created=%d  marked done=%d  errors=%d", created, resolved, errors)

# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------

def _fmt_hrs(hrs: float | None) -> str:
    if hrs is None:
        return "n/a"
    if hrs < 0:
        return f"OVERDUE {abs(hrs):.1f}h"
    if hrs < 48:
        return f"{hrs:.1f}h"
    return f"{hrs / 24:.1f}d"


def _fmt_pct(x: float | None) -> str:
    return f"{x * 100:.1f}%" if x is not None else "n/a"


def _fmt_utc1(dt: datetime | None) -> str:
    if dt is None:
        return "n/a"
    return dt.astimezone(DISPLAY_TZ).strftime("%Y-%m-%d %H:%M") + " UTC+1"


def compute_capital_freeing_up(active_rows: list[dict], window_hours: float) -> float:
    """Total principal (USD) of active loans due within `window_hours` (an
    already-overdue loan counts too, since it's due now) — an estimate of how
    much capital should become available to redeploy if those loans resolve
    on schedule. Doesn't distinguish repayment from default: a defaulted loan
    returns seized collateral, not principal, so this is an optimistic
    estimate for any at-risk loans caught in the window."""
    return sum(
        r["principal_usd"] or 0 for r in active_rows
        if r["hrs_left"] is not None and r["hrs_left"] <= window_hours
    )


def compute_projected_weekly_earnings(active_rows: list[dict]) -> float:
    """Sum of each active loan's own accrued interest (net of repay fee,
    same figure the "unrealized profit" line uses) spread evenly across its
    duration and scaled to a week — i.e. "if every currently-open loan kept
    renewing forever at exactly its current principal/APY/duration, what
    would the whole book earn per week". A loan whose term isn't 7 days
    doesn't actually pay out weekly; this is a run-rate normalization for
    comparing across loans of different durations, not a cash-flow
    forecast. It also silently assumes every renewal repeats at today's
    terms and nothing defaults — real renewals reprice to whatever's
    competitive then, so this is a snapshot of current terms, not a
    guarantee. Loans missing a duration or accrued-interest figure are
    excluded rather than contributing a divide-by-zero or a None."""
    total = 0.0
    for r in active_rows:
        duration_secs = r.get("duration_secs") or 0
        interest_usd = r.get("accrued_interest_usd")
        if duration_secs <= 0 or interest_usd is None:
            continue
        duration_days = duration_secs / 86400
        total += interest_usd / duration_days * 7
    return total


def print_other_holdings_table(other_holdings: list[dict]) -> None:
    """`other_holdings` entries: {mint, symbol, raw_amount, decimals, price, usd}
    — usd/price/decimals may be None (unpriced). Skips printing entirely if
    there's nothing to show."""
    if not other_holdings:
        return
    log.info("")
    log.info("Other holdings (non-SOL/USDC, wallet + escrow):")
    col = "{:<16}{:<46}{:>18}{:>14}{:>16}"
    log.info(col.format("symbol", "mint", "amount", "price $", "value $"))
    unpriced = 0
    for h in other_holdings:
        amount_str = f"{h['raw_amount'] / 10 ** h['decimals']:,.4f}" if h["decimals"] is not None else f"{h['raw_amount']:,} (raw)"
        if h["usd"] is not None:
            log.info(col.format(h["symbol"], h["mint"], amount_str, f"{h['price']:,.6g}", f"{h['usd']:,.2f}"))
        else:
            log.info(col.format(h["symbol"], h["mint"], amount_str, "?", "?") + "  *** NO PRICE ***")
            unpriced += 1
    total_usd = sum(h["usd"] or 0 for h in other_holdings)
    log.info("Other holdings total: $%s%s", f"{total_usd:,.2f}", f"  ({unpriced} unpriced, excluded)" if unpriced else "")


def print_wallet_report(
    wallet: str, sol_balance: int, sol_escrow: int, usdc_wallet: int, usdc_escrow: int,
    other_holdings: list[dict], idle_balance_usd: float,
    active_rows: list[dict], pnl: dict, risk_ltv: float, underwater_ltv: float, expiry_hours: float,
    volume_week_usd: float, volume_all_time_usd: float,
    pnl_24h: dict, pnl_7d: dict, pnl_14d: dict, pnl_ytd: dict,
    yield_enabled: bool | None, yield_markets: list[dict],
    yield_all: dict, yield_24h: dict, yield_7d: dict, yield_14d: dict, yield_ytd: dict,
) -> None:
    log.info("")
    log.info("=" * 100)
    log.info("WALLET: %s", wallet)
    log.info("=" * 100)
    log.info(
        "Balances — SOL wallet: %s   SOL escrow: %s   SOL total: %s   "
        "USDC wallet: %s   USDC escrow: %s   USDC total: %s",
        f"{sol_balance / 10 ** SOL_DECIMALS:,.4f}", f"{sol_escrow / 10 ** SOL_DECIMALS:,.4f}",
        f"{(sol_balance + sol_escrow) / 10 ** SOL_DECIMALS:,.4f}",
        f"{usdc_wallet / 10 ** USDC_DECIMALS:,.2f}",
        f"{usdc_escrow / 10 ** USDC_DECIMALS:,.2f}", f"{(usdc_wallet + usdc_escrow) / 10 ** USDC_DECIMALS:,.2f}",
    )
    print_other_holdings_table(other_holdings)
    log.info("Idle balance (USDC + SOL + other holdings, wallet + escrow, at current prices): $%s", f"{idle_balance_usd:,.2f}")
    log.info(
        "Volume (incl. rollovers) — last %d days: $%s   all-time: $%s",
        VOLUME_WINDOW_DAYS, f"{volume_week_usd:,.2f}", f"{volume_all_time_usd:,.2f}",
    )

    total_active_principal = sum(r["principal_usd"] or 0 for r in active_rows)
    total_unrealized_usd = sum(r["accrued_interest_usd"] or 0 for r in active_rows)
    total_underwater_loss_usd = sum(r["underwater_loss_usd"] or 0 for r in active_rows)
    freeing_24h_usd = compute_capital_freeing_up(active_rows, 24)
    freeing_48h_usd = compute_capital_freeing_up(active_rows, 48)
    freeing_72h_usd = compute_capital_freeing_up(active_rows, 72)
    projected_weekly_usd = compute_projected_weekly_earnings(active_rows)
    log.info("Active loans: %d   Outstanding principal: $%s", len(active_rows), f"{total_active_principal:,.2f}")
    log.info(
        "Capital freeing up — next 24h: $%s   next 48h: $%s   next 72h: $%s",
        f"{freeing_24h_usd:,.2f}", f"{freeing_48h_usd:,.2f}", f"{freeing_72h_usd:,.2f}",
    )
    log.info(
        "Projected weekly earnings if every active loan renews indefinitely at its current terms: $%s",
        f"{projected_weekly_usd:,.2f}",
    )
    log.info("Unrealized profit (interest owed on active loans, net of repay fee, not yet collected): $%s", f"{total_unrealized_usd:,.2f}")
    log.info(
        "Unrealized profit net of current underwater losses (-$%s): $%s",
        f"{total_underwater_loss_usd:,.2f}", f"{total_unrealized_usd - total_underwater_loss_usd:,.2f}",
    )
    log.info(
        "Portfolio size (open principal + accrued interest - underwater losses + idle balance): $%s",
        f"{total_active_principal + total_unrealized_usd - total_underwater_loss_usd + idle_balance_usd:,.2f}",
    )

    at_risk = [r for r in active_rows if r["live_ltv"] is not None and r["live_ltv"] >= risk_ltv]
    expiring = [r for r in active_rows if r["hrs_left"] is not None and r["hrs_left"] <= expiry_hours]
    if at_risk:
        log.info("")
        log.info("AT-RISK active loans (live LTV >= %.0f%%, underwater >= %.0f%%):", risk_ltv * 100, underwater_ltv * 100)
        col = "{:<14}{:<46}{:>10}{:>12}{:>12}{:>10}"
        log.info(col.format("collateral", "borrower", "APY", "orig LTV", "live LTV", "due"))
        for r in sorted(at_risk, key=lambda r: -(r["live_ltv"] or 0)):
            flag = " *** UNDERWATER ***" if (r["live_ltv"] or 0) >= underwater_ltv else ""
            log.info(
                col.format(
                    r["collateral_symbol"], r["borrower"], f"{r['apy_bps']/100:.2f}%",
                    _fmt_pct(r["origination_ltv"]), _fmt_pct(r["live_ltv"]), _fmt_hrs(r["hrs_left"]),
                ) + flag
            )
    else:
        log.info("No active loans at/above the %.0f%% risk LTV threshold.", risk_ltv * 100)

    if expiring:
        log.info("")
        log.info("EXPIRING SOON / OVERDUE (within %.0fh):", expiry_hours)
        col = "{:<14}{:<46}{:>10}{:>12}{:>10}  {:>22}"
        log.info(col.format("collateral", "borrower", "APY", "live LTV", "due", "expires at"))
        for r in sorted(expiring, key=lambda r: (r["hrs_left"] if r["hrs_left"] is not None else 1e9)):
            log.info(col.format(
                r["collateral_symbol"], r["borrower"], f"{r['apy_bps']/100:.2f}%",
                _fmt_pct(r["live_ltv"]), _fmt_hrs(r["hrs_left"]), _fmt_utc1(r["expired_at"]),
            ))

    log.info("")
    log.info(
        "Realized PNL — repaid: %d   defaulted: %d   default rate: %s   rolled over (interest collected, loan still open): %d for $%s",
        pnl["repaid_count"], pnl["defaulted_count"],
        f"{pnl['default_rate']:.1f}%" if pnl["default_rate"] is not None else "n/a",
        pnl["extension_count"], f"{pnl['extension_interest_usd']:,.2f}",
    )
    log.info(
        "  Interest earned (gross, incl. rollovers): $%s   Repay fees paid: $%s   Collateral-kept-on-default net: $%s",
        f"{pnl['interest_usd']:,.2f}", f"{pnl['fees_usd']:,.2f}", f"{pnl['defaulted_pnl_usd']:,.2f}",
    )
    log.info("  NET REALIZED PNL: $%s", f"{pnl['net_pnl_usd']:,.2f}")
    log.info(
        "  Realized earnings — last 24h: $%s (%d resolved, %d rolled over)   last 7d: $%s (%d resolved, %d rolled over)   "
        "last 14d: $%s (%d resolved, %d rolled over)   YTD: $%s (%d resolved, %d rolled over)",
        f"{pnl_24h['net_pnl_usd']:,.2f}", pnl_24h["repaid_count"] + pnl_24h["defaulted_count"], pnl_24h["extension_count"],
        f"{pnl_7d['net_pnl_usd']:,.2f}", pnl_7d["repaid_count"] + pnl_7d["defaulted_count"], pnl_7d["extension_count"],
        f"{pnl_14d['net_pnl_usd']:,.2f}", pnl_14d["repaid_count"] + pnl_14d["defaulted_count"], pnl_14d["extension_count"],
        f"{pnl_ytd['net_pnl_usd']:,.2f}", pnl_ytd["repaid_count"] + pnl_ytd["defaulted_count"], pnl_ytd["extension_count"],
    )

    log.info("")
    if yield_enabled is None:
        log.info("JupLend escrow yield: status unknown (couldn't fetch GET /user/%s).", wallet)
    elif not yield_enabled:
        log.info("JupLend escrow yield: NOT enabled for this wallet — idle escrow earns nothing. Enable via POST /escrow-yield/enable.")
    else:
        rates = ", ".join(
            f"{symbol_for(m['mint'])} {m['totalRateBps'] / 100:.2f}%" for m in yield_markets
        ) or "n/a"
        log.info("JupLend escrow yield: enabled  (live rates — %s)", rates)
        if yield_all["estimated_earned_usd"] is None:
            log.info("  Estimated interest earned: n/a (no USDC yield-market rate available)")
        else:
            log.info(
                "  Estimated interest earned (time-weighted parked balance x today's APY) — "
                "last 24h: $%s (%d sweeps)   last 7d: $%s (%d sweeps)   "
                "last 14d: $%s (%d sweeps)   YTD: $%s (%d sweeps)   all-time: $%s (%d sweeps)",
                f"{yield_24h['estimated_earned_usd']:,.2f}", yield_24h["sweep_count"],
                f"{yield_7d['estimated_earned_usd']:,.2f}", yield_7d["sweep_count"],
                f"{yield_14d['estimated_earned_usd']:,.2f}", yield_14d["sweep_count"],
                f"{yield_ytd['estimated_earned_usd']:,.2f}", yield_ytd["sweep_count"],
                f"{yield_all['estimated_earned_usd']:,.2f}", yield_all["sweep_count"],
            )
        if yield_all["currently_parked_usd"] > 0.01:
            log.info(
                "  Currently parked in JupLend right now: $%s",
                f"{yield_all['currently_parked_usd']:,.2f}",
            )


def print_portfolio_summary(per_wallet: list[dict]) -> None:
    log.info("")
    log.info("=" * 100)
    log.info("PORTFOLIO SUMMARY (%d wallet(s))", len(per_wallet))
    log.info("=" * 100)
    total_usdc = sum(w["usdc_wallet"] + w["usdc_escrow"] for w in per_wallet)
    total_idle_balance = sum(w["idle_balance_usd"] for w in per_wallet)
    total_other_holdings_usd = sum(w["other_holdings_usd"] for w in per_wallet)
    total_active = sum(len(w["active_rows"]) for w in per_wallet)
    total_outstanding = sum(sum(r["principal_usd"] or 0 for r in w["active_rows"]) for w in per_wallet)
    total_unrealized = sum(sum(r["accrued_interest_usd"] or 0 for r in w["active_rows"]) for w in per_wallet)
    total_underwater_loss = sum(sum(r["underwater_loss_usd"] or 0 for r in w["active_rows"]) for w in per_wallet)
    total_freeing_24h = sum(compute_capital_freeing_up(w["active_rows"], 24) for w in per_wallet)
    total_freeing_48h = sum(compute_capital_freeing_up(w["active_rows"], 48) for w in per_wallet)
    total_freeing_72h = sum(compute_capital_freeing_up(w["active_rows"], 72) for w in per_wallet)
    total_projected_weekly = sum(compute_projected_weekly_earnings(w["active_rows"]) for w in per_wallet)
    total_at_risk = sum(
        len([r for r in w["active_rows"] if r["live_ltv"] is not None and r["live_ltv"] >= w["risk_ltv"]])
        for w in per_wallet
    )
    total_net_pnl = sum(w["pnl"]["net_pnl_usd"] for w in per_wallet)
    total_repaid = sum(w["pnl"]["repaid_count"] for w in per_wallet)
    total_defaulted = sum(w["pnl"]["defaulted_count"] for w in per_wallet)
    resolved = total_repaid + total_defaulted
    default_rate = (total_defaulted / resolved * 100) if resolved else None
    total_volume_week = sum(w["volume_week_usd"] for w in per_wallet)
    total_volume_all_time = sum(w["volume_all_time_usd"] for w in per_wallet)
    total_pnl_24h = sum(w["pnl_24h"]["net_pnl_usd"] for w in per_wallet)
    total_pnl_7d = sum(w["pnl_7d"]["net_pnl_usd"] for w in per_wallet)
    total_pnl_14d = sum(w["pnl_14d"]["net_pnl_usd"] for w in per_wallet)
    total_pnl_ytd = sum(w["pnl_ytd"]["net_pnl_usd"] for w in per_wallet)

    log.info("Total USDC on hand (wallet + escrow): $%s", f"{total_usdc / 10 ** USDC_DECIMALS:,.2f}")
    log.info("Total other holdings (non-SOL/USDC, wallet + escrow, at current prices): $%s", f"{total_other_holdings_usd:,.2f}")
    log.info("Total idle balance (USDC + SOL + other holdings, wallet + escrow, at current prices): $%s", f"{total_idle_balance:,.2f}")
    log.info(
        "Total volume (incl. rollovers) — last %d days: $%s   all-time: $%s",
        VOLUME_WINDOW_DAYS, f"{total_volume_week:,.2f}", f"{total_volume_all_time:,.2f}",
    )
    log.info("Total active loans: %d   Outstanding principal: $%s   At-risk: %d", total_active, f"{total_outstanding:,.2f}", total_at_risk)
    log.info(
        "Total capital freeing up — next 24h: $%s   next 48h: $%s   next 72h: $%s",
        f"{total_freeing_24h:,.2f}", f"{total_freeing_48h:,.2f}", f"{total_freeing_72h:,.2f}",
    )
    log.info(
        "TOTAL PROJECTED WEEKLY EARNINGS if every active loan renews indefinitely at its current terms: $%s",
        f"{total_projected_weekly:,.2f}",
    )
    log.info("Total unrealized profit (interest owed on active loans, net of repay fee): $%s", f"{total_unrealized:,.2f}")
    log.info(
        "Total unrealized profit net of current underwater losses (-$%s): $%s",
        f"{total_underwater_loss:,.2f}", f"{total_unrealized - total_underwater_loss:,.2f}",
    )
    log.info(
        "TOTAL PORTFOLIO SIZE (open principal + accrued interest - underwater losses + idle balance): $%s",
        f"{total_outstanding + total_unrealized - total_underwater_loss + total_idle_balance:,.2f}",
    )
    log.info(
        "All-time: repaid=%d  defaulted=%d  default rate=%s",
        total_repaid, total_defaulted, f"{default_rate:.1f}%" if default_rate is not None else "n/a",
    )
    log.info("TOTAL NET REALIZED PNL ACROSS PORTFOLIO: $%s", f"{total_net_pnl:,.2f}")
    log.info(
        "TOTAL realized earnings — last 24h: $%s   last 7d: $%s   last 14d: $%s   YTD: $%s",
        f"{total_pnl_24h:,.2f}", f"{total_pnl_7d:,.2f}", f"{total_pnl_14d:,.2f}", f"{total_pnl_ytd:,.2f}",
    )

    yield_enabled_wallets = [w["wallet"] for w in per_wallet if w.get("yield_enabled")]
    yield_disabled_wallets = [w["wallet"] for w in per_wallet if w.get("yield_enabled") is False]
    total_yield_all = sum(w["yield_all"]["estimated_earned_usd"] or 0.0 for w in per_wallet if w.get("yield_enabled"))
    total_yield_ytd = sum(w["yield_ytd"]["estimated_earned_usd"] or 0.0 for w in per_wallet if w.get("yield_enabled"))
    total_yield_parked = sum(w["yield_all"]["currently_parked_usd"] for w in per_wallet if w.get("yield_enabled"))
    if yield_enabled_wallets:
        log.info(
            "TOTAL JupLend yield earned (estimated) — all-time: $%s   YTD: $%s   (%d/%d wallet(s) opted in)",
            f"{total_yield_all:,.2f}", f"{total_yield_ytd:,.2f}", len(yield_enabled_wallets), len(per_wallet),
        )
        if total_yield_parked > 0.01:
            log.info("  Currently parked in JupLend across those wallets: $%s", f"{total_yield_parked:,.2f}")
    if yield_disabled_wallets:
        log.info(
            "  %d wallet(s) have JupLend yield OFF — idle escrow there earns nothing: %s",
            len(yield_disabled_wallets), ", ".join(yield_disabled_wallets),
        )
    log.info(
        "ALL-IN REALIZED INCOME (lending PNL + estimated JupLend yield), all-time: $%s",
        f"{total_net_pnl + total_yield_all:,.2f}",
    )
    log.info("=" * 100)


def print_roi_summary(per_wallet: list[dict], total_net_pnl_usd: float, total_pnl_ytd_usd: float) -> None:
    """Realized PNL as a % of capital base, summed across every wallet
    checked this run. Capital base is compute_capital_base()'s per-wallet
    figure — the frozen baseline (+ new deposits since) for a wallet that's
    had --reset-capital-baseline run, otherwise the raw live netDepositedUsd
    (pre-reset behavior). Skipped entirely if no wallet's capital base could
    be determined, or if the total is <= 0 (a portfolio that's a net
    withdrawer with no baseline set, or brand new, doesn't have a meaningful
    ROI %% yet)."""
    known = [w for w in per_wallet if w.get("capital_base_usd") is not None]
    if not known:
        log.info("")
        log.info("ROI: couldn't determine a capital base for any wallet this run — skipping.")
        return

    total_capital_base = sum(w["capital_base_usd"] for w in known)
    unpriced_wallets = [w["wallet"] for w in known if w.get("unpriced_movement_count")]
    missing_wallets = [w["wallet"] for w in per_wallet if w.get("capital_base_usd") is None]
    baselined_wallets = [w["wallet"] for w in known if w.get("has_baseline")]
    unbaselined_wallets = [w["wallet"] for w in known if not w.get("has_baseline")]

    log.info("")
    log.info("=" * 100)
    log.info("ROI (capital base, see --reset-capital-baseline)")
    log.info("=" * 100)
    log.info("Capital base (all-time deposits, net of withdrawals PRE-baseline only): $%s", f"{total_capital_base:,.2f}")
    if baselined_wallets:
        log.info(
            "  %d wallet(s) have a locked baseline — withdrawals since it was set don't reduce this: %s",
            len(baselined_wallets), ", ".join(baselined_wallets),
        )
    if unbaselined_wallets:
        log.info(
            "  %d wallet(s) have NO baseline — using raw net deposited (every withdrawal still reduces this). "
            "Run --reset-capital-baseline to lock one in: %s",
            len(unbaselined_wallets), ", ".join(unbaselined_wallets),
        )
    if missing_wallets:
        log.info("  (%d wallet(s) excluded above — escrow-summary fetch failed: %s)", len(missing_wallets), ", ".join(missing_wallets))
    if unpriced_wallets:
        log.info(
            "  *** %d wallet(s) have unpriced capital movements — the figure above UNDERSTATES: %s ***",
            len(unpriced_wallets), ", ".join(unpriced_wallets),
        )

    if total_capital_base <= 0:
        log.info("Capital base is <= $0 — ROI %% isn't meaningful.")
        log.info("=" * 100)
        return

    roi_all_time = total_net_pnl_usd / total_capital_base * 100
    roi_ytd = total_pnl_ytd_usd / total_capital_base * 100
    log.info("Realized PNL (all-time): $%s   -> ROI: %.1f%%", f"{total_net_pnl_usd:,.2f}", roi_all_time)
    log.info("Realized PNL (YTD):      $%s   -> ROI: %.1f%%", f"{total_pnl_ytd_usd:,.2f}", roi_ytd)
    log.info("=" * 100)

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

_LOG_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+(?:DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+")


def format_report_for_email(raw_log: str) -> str:
    """Turns the captured console log into something that reads like a
    report instead of a terminal dump — same section titles, tables, and
    numbers, just without the per-line timestamp/level prefix or the bare
    100-'='-character divider lines (the title line right between a pair
    of those is kept, so section headers still stand out on their own).
    The console itself is untouched; this only runs on the copy that gets
    emailed."""
    lines = []
    for raw_line in raw_log.splitlines():
        line = _LOG_PREFIX_RE.sub("", raw_line)
        stripped = line.strip()
        if stripped and len(stripped) >= 20 and set(stripped) == {"="}:
            continue
        lines.append(line)

    # Dropping those divider lines can leave 2-3 blank lines back to back
    # (one from the divider itself, one from the log.info("") spacer that
    # was already there) — collapse any run down to a single blank line.
    cleaned: list[str] = []
    prev_blank = False
    for line in lines:
        is_blank = line.strip() == ""
        if is_blank and prev_blank:
            continue
        cleaned.append(line)
        prev_blank = is_blank

    return "\n".join(cleaned).strip() + "\n"


def send_email(subject: str, body: str) -> None:
    """Same skip-with-a-warning-if-unset convention loan_watch_notify.py and
    competitor_timing_report.py use — never fails the whole run just
    because email isn't configured."""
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


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--wallets", default=None,
        help="Comma-separated wallet addresses to report on. Defaults to OFFERBOOK_PORTFOLIO_WALLETS in .env.",
    )
    parser.add_argument("--risk-ltv", type=float, default=AT_RISK_LTV, help=f"Flag active loans at/above this live LTV (default {AT_RISK_LTV})")
    parser.add_argument("--underwater-ltv", type=float, default=UNDERWATER_LTV, help=f"Live LTV considered fully underwater (default {UNDERWATER_LTV})")
    parser.add_argument("--expiry-hours", type=float, default=EXPIRY_WARNING_HOURS, help=f"Flag active loans due within this many hours, or already overdue (default {EXPIRY_WARNING_HOURS})")
    parser.add_argument(
        "--no-calendar-sync", action="store_true",
        help="Skip syncing reminders to Google Calendar — just refresh the local plan file.",
    )
    parser.add_argument(
        "--reset-capital-baseline", action="store_true",
        help="Lock in each wallet's CURRENT escrow-summary totals as the new ROI capital base — "
             "withdrawals from this point on are treated as profit distributions, not reductions "
             "in invested capital (new deposits still count). Re-run any time to re-anchor, e.g. "
             "right after a withdrawal you actually DO want to count as pulling capital out.",
    )
    parser.add_argument(
        "--no-email", action="store_true",
        help="Console output only — skip emailing the report.",
    )
    args = parser.parse_args()

    # Mirrors everything logged below into an in-memory buffer so the exact
    # console report can be emailed once the run finishes (or, in the
    # finally block, even if it crashes partway through) — see module
    # docstring for why.
    log_capture = io.StringIO()
    capture_handler = logging.StreamHandler(log_capture)
    capture_handler.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-8s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    logging.getLogger().addHandler(capture_handler)
    try:
        _run(args)
    except Exception:
        log.exception("portfolio_health run failed")
        raise
    finally:
        logging.getLogger().removeHandler(capture_handler)
        if not args.no_email:
            now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            subject = f"Offerbook portfolio health — {now_str}"
            header = f"Offerbook Portfolio Health Report\n{now_str}\n"
            body = header + "\n" + format_report_for_email(log_capture.getvalue())
            send_email(subject, body)


def _run(args: argparse.Namespace) -> None:
    raw_wallets = args.wallets or os.getenv("OFFERBOOK_PORTFOLIO_WALLETS", "")
    wallets = [w.strip() for w in raw_wallets.split(",") if w.strip()]
    if not wallets:
        log.error(
            "No wallets to check. Set OFFERBOOK_PORTFOLIO_WALLETS=addr1,addr2 in .env, "
            "or pass --wallets addr1,addr2. Aborting."
        )
        raise SystemExit(1)

    now = datetime.now(timezone.utc)
    capital_baseline = load_capital_baseline()
    if args.reset_capital_baseline:
        log.info("Resetting capital baseline for %d wallet(s) …", len(wallets))
        capital_baseline = reset_capital_baseline(wallets, capital_baseline, now)
        save_capital_baseline(capital_baseline)

    log.info("Checking portfolio health for %d wallet(s) …", len(wallets))
    log.info("Fetching full platform-wide loan history (active + defaulted + repaid) …")
    active = _fetch_all_pages("/loans/status/active")
    defaulted = _fetch_all_pages("/loans/status/defaulted")
    repaid = _fetch_all_pages("/loans/status/repaid")
    log.info("  → active=%d  defaulted=%d  repaid=%d (platform-wide)", len(active), len(defaulted), len(repaid))

    yield_markets = fetch_yield_markets()

    wallet_set = set(wallets)
    my_active = [l for l in active if l.get("lender") in wallet_set]
    collateral_mints = {
        l.get("collateralMint") or _mint_from_asset(l.get("collateral", {})) for l in my_active
    }
    collateral_mints.discard(None)

    all_loans = active + defaulted + repaid
    volume_since = now - timedelta(days=VOLUME_WINDOW_DAYS)
    since_ytd = datetime(now.year, 1, 1, tzinfo=timezone.utc)

    # First pass: fetch every wallet's raw balances (SOL, USDC, and every
    # OTHER token held in wallet+escrow — e.g. collateral kept after a
    # default) before pricing anything, so the batch price/decimals call
    # below can cover every mint across every wallet in one shot instead of
    # re-fetching prices per wallet.
    log.info("Fetching wallet + escrow balances for %d wallet(s) …", len(wallets))
    raw_balances: dict[str, dict] = {}
    other_mints: set[str] = set()
    for wallet in wallets:
        sol_balance = fetch_wallet_sol_balance(wallet)
        usdc_wallet = fetch_wallet_token_balance(wallet, USDC_MINT)
        wallet_tokens = fetch_wallet_all_token_balances(wallet)
        escrow_tokens = fetch_escrow_all_holdings(wallet)
        sol_escrow = escrow_tokens.get(SOL_MINT, 0)
        usdc_escrow = escrow_tokens.get(USDC_MINT, 0)

        other_raw: dict[str, int] = {
            mint: wallet_tokens.get(mint, 0) + escrow_tokens.get(mint, 0)
            for mint in set(wallet_tokens) | set(escrow_tokens)
            if mint not in (SOL_MINT, USDC_MINT)
        }
        other_mints.update(other_raw.keys())

        raw_balances[wallet] = {
            "sol_balance": sol_balance, "sol_escrow": sol_escrow,
            "usdc_wallet": usdc_wallet, "usdc_escrow": usdc_escrow,
            "other_raw": other_raw,
        }

    # SOL_MINT and every "other holdings" mint are fetched alongside
    # collateral mints (one batch call) so idle SOL / non-SOL-non-USDC
    # balances can be valued in USD for the idle-balance / portfolio-size
    # figures below — not because SOL is ever a collateral mint itself.
    prices, decimals = fetch_current_prices(list(collateral_mints | other_mints | {SOL_MINT}))
    sol_price = prices.get(SOL_MINT)
    if sol_price is None:
        log.warning("No live SOL price — idle SOL balances will be valued at $0 in the idle-balance/portfolio-size figures.")

    # Any "other holdings" mint neither Jupiter nor KNOWN_DECIMALS covered —
    # fall back to reading decimals straight off the mint account. A
    # long-tail/pump.fun token you only hold because you seized it as
    # collateral is exactly the case Jupiter's curated price list is least
    # likely to cover.
    for mint in other_mints:
        if mint not in decimals:
            d = fetch_mint_decimals_onchain(mint)
            if d is not None:
                decimals[mint] = d

    per_wallet = []
    capital_baseline_advanced = False
    for wallet in wallets:
        rb = raw_balances[wallet]
        sol_balance, sol_escrow = rb["sol_balance"], rb["sol_escrow"]
        usdc_wallet, usdc_escrow = rb["usdc_wallet"], rb["usdc_escrow"]
        idle_sol_usd = (sol_balance + sol_escrow) / 10 ** SOL_DECIMALS * (sol_price or 0.0)
        idle_usdc_usd = (usdc_wallet + usdc_escrow) / 10 ** USDC_DECIMALS

        other_holdings = []
        for mint, raw_amount in rb["other_raw"].items():
            price = prices.get(mint)
            dec = decimals.get(mint)
            usd = raw_amount / 10 ** dec * price if price is not None and dec is not None else None
            other_holdings.append({
                "mint": mint, "symbol": symbol_for(mint), "raw_amount": raw_amount,
                "decimals": dec, "price": price, "usd": usd,
            })
        other_holdings.sort(key=lambda h: -(h["usd"] or 0))
        other_holdings_usd = sum(h["usd"] or 0 for h in other_holdings)

        idle_balance_usd = idle_sol_usd + idle_usdc_usd + other_holdings_usd
        active_rows = build_active_loan_rows(active, wallet, prices, decimals, now)
        pnl = compute_realized_pnl(repaid, defaulted, active, wallet)
        pnl_24h = compute_realized_pnl(repaid, defaulted, active, wallet, since=now - timedelta(hours=24))
        pnl_7d = compute_realized_pnl(repaid, defaulted, active, wallet, since=now - timedelta(days=7))
        pnl_14d = compute_realized_pnl(repaid, defaulted, active, wallet, since=now - timedelta(days=14))
        pnl_ytd = compute_realized_pnl(repaid, defaulted, active, wallet, since=since_ytd)
        volume_week_usd = compute_volume(all_loans, wallet, volume_since)
        volume_all_time_usd = compute_volume(all_loans, wallet, None)

        yield_enabled = fetch_user_yield_enabled(wallet)
        escrow_txs = fetch_escrow_transactions(wallet) if yield_enabled else []
        usdc_apy_bps = _yield_apy_bps_for_mint(yield_markets, USDC_MINT)
        yield_all = compute_yield_earned(escrow_txs, usdc_apy_bps, now)
        yield_24h = compute_yield_earned(escrow_txs, usdc_apy_bps, now, since=now - timedelta(hours=24))
        yield_7d = compute_yield_earned(escrow_txs, usdc_apy_bps, now, since=now - timedelta(days=7))
        yield_14d = compute_yield_earned(escrow_txs, usdc_apy_bps, now, since=now - timedelta(days=14))
        yield_ytd = compute_yield_earned(escrow_txs, usdc_apy_bps, now, since=since_ytd)

        print_wallet_report(
            wallet, sol_balance, sol_escrow, usdc_wallet, usdc_escrow, other_holdings, idle_balance_usd,
            active_rows, pnl,
            args.risk_ltv, args.underwater_ltv, args.expiry_hours,
            volume_week_usd, volume_all_time_usd,
            pnl_24h, pnl_7d, pnl_14d, pnl_ytd,
            yield_enabled, yield_markets, yield_all, yield_24h, yield_7d, yield_14d, yield_ytd,
        )

        escrow_summary = fetch_escrow_summary(wallet)
        unpriced_movement_count = escrow_summary.get("unpricedMovementCount", 0) if escrow_summary else 0
        if advance_capital_baseline_if_higher(wallet, escrow_summary, capital_baseline, now):
            log.info(
                "  Baseline auto-advanced to $%s net deposited (a new deposit outpaced withdrawals since the last lock).",
                f"{capital_baseline[wallet]['baseline_net_usd']:,.2f}",
            )
            capital_baseline_advanced = True
        capital_base_usd, has_baseline = compute_capital_base(wallet, escrow_summary, capital_baseline)

        per_wallet.append({
            "wallet": wallet, "usdc_wallet": usdc_wallet, "usdc_escrow": usdc_escrow,
            "other_holdings_usd": other_holdings_usd, "idle_balance_usd": idle_balance_usd,
            "active_rows": active_rows, "pnl": pnl, "risk_ltv": args.risk_ltv,
            "volume_week_usd": volume_week_usd, "volume_all_time_usd": volume_all_time_usd,
            "pnl_24h": pnl_24h, "pnl_7d": pnl_7d, "pnl_14d": pnl_14d, "pnl_ytd": pnl_ytd,
            "capital_base_usd": capital_base_usd, "has_baseline": has_baseline,
            "unpriced_movement_count": unpriced_movement_count,
            "yield_enabled": yield_enabled, "yield_all": yield_all, "yield_ytd": yield_ytd,
        })

    if capital_baseline_advanced:
        save_capital_baseline(capital_baseline)

    if len(per_wallet) > 1:
        print_portfolio_summary(per_wallet)

    print_roi_summary(
        per_wallet,
        sum(w["pnl"]["net_pnl_usd"] for w in per_wallet),
        sum(w["pnl_ytd"]["net_pnl_usd"] for w in per_wallet),
    )

    all_active_rows = [r for w in per_wallet for r in w["active_rows"]]
    resolutions = {l["pubkey"]: "repaid" for l in repaid if l.get("pubkey")}
    resolutions.update({l["pubkey"]: "defaulted" for l in defaulted if l.get("pubkey")})
    reminder_state = load_reminder_state()
    reminder_plan = build_reminder_sync_plan(all_active_rows, reminder_state, now, resolutions)
    write_reminder_sync_plan(reminder_plan)
    log.info(
        "Reminder sync plan: %d to create, %d to mark done.",
        len(reminder_plan["create"]), len(reminder_plan["resolve"]),
    )

    if args.no_calendar_sync:
        log.info("Skipping Calendar sync (--no-calendar-sync).")
    else:
        sync_reminders_to_calendar(reminder_plan, reminder_state)


if __name__ == "__main__":
    main()
