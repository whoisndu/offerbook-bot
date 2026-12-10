"""
Offerbook Breakeven Check
==================================
For your own lending exposure — live (unfilled/partially-filled) lending
offers, plus active loans where you're the lender — shows how far the
collateral price can fall before the position "breaks even": the price at
which collateral value drops to equal your PRINCIPAL. Below that price, a
default leaves you with collateral worth less than what you actually lent
— same `LTV >= 100%` threshold `portfolio_health.py`'s UNDERWATER_LTV
uses, just expressed as a price level and a % drop instead of an LTV
percentage.

Deliberately measured against PRINCIPAL ONLY, not principal + interest.
The interest-inclusive price is a higher threshold reached FIRST as
collateral falls, and it marks something different: the point past which
it stops being rational for the BORROWER to repay at all (repaying costs
more than redeeming the collateral is worth, so a rational borrower walks
instead). By the time price reaches that line, you should already expect
non-repayment regardless of how much further it falls — it doesn't tell
you anything new about YOUR capital. What actually matters for your own
risk is the principal line: that's the point where a default would mean
losing part of what you originally put in, not just missing out on the
interest you were hoping to earn.

Scoped to your LENDING side only (offerType="lending" offers you created,
and loans where you're the `lender`) — collateral-price risk is a lender
concern; a borrowing-side offer/loan has the opposite exposure (you'd be
the one posting collateral) and isn't what this answers. Only USDC-
principal positions are supported, matching every other script here.

--token is the one exception to all of the above: a platform-wide,
loan-by-loan breakeven table for EVERY open active loan backed by a given
collateral token, regardless of lender — e.g. every USELESS-backed loan on
the platform right now, not just yours. Each row shows the lender,
duration, principal, collateral amount, current collateral $ value, and
breakeven price/cushion, sorted by least cushion first, followed by a
book-wide summary (blended breakeven = total principal / total collateral,
plus the single most/least exposed loan).

Read-only: never signs or submits anything.

Usage:
  python breakeven_check.py --offer <pubkey>      # a single offer OR loan pubkey, auto-detected
  python breakeven_check.py --address <wallet>    # every live offer + active loan for this wallet
  python breakeven_check.py --token USELESS       # platform-wide loan-by-loan breakeven for this collateral
  python breakeven_check.py                       # defaults to every wallet in OFFERBOOK_PORTFOLIO_WALLETS
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()

# Shared modules live in ../lib — see README's repo-layout note.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import offerbook_common as _common
from offerbook_common import _mint_from_asset

API_BASE = os.getenv("OFFERBOOK_API_BASE", "https://api.offerbook.jup.ag/api/v1")
PAGE_SIZE = 100

JUPITER_PRICE_API = "https://api.jup.ag/price/v3"
JUPITER_API_KEY = os.getenv("JUPITER_API_KEY", "")
DEXSCREENER_API = "https://api.dexscreener.com/latest/dex/tokens"
GECKOTERMINAL_API = "https://api.geckoterminal.com/api/v2"
PRICE_HISTORY_LOOKBACK_DAYS = 90

# Macro context banner — broader risk-on/risk-off read, not specific to any
# one offer/loan. Yahoo's chart endpoint is unauthenticated but blocks the
# default `requests` user-agent, hence the browser-like headers.
YAHOO_CHART_API = "https://query1.finance.yahoo.com/v8/finance/chart"
YAHOO_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
MACRO_SYMBOLS = [
    ("ES=F", "S&P 500 fut"),
    ("NQ=F", "Nasdaq fut"),
    ("YM=F", "Dow fut"),
    ("^VIX", "VIX"),
    ("^VFTW1", "VIX fut"),
    ("^FVX", "5Y yield"),
    ("^TNX", "10Y yield"),
    ("^TYX", "30Y yield"),
    ("GC=F", "Gold fut"),
    ("SI=F", "Silver fut"),
    ("CL=F", "WTI Crude fut"),
    ("BTC-USD", "BTC"),
]

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6

KNOWN_SYMBOLS = _common.KNOWN_SYMBOLS
KNOWN_DECIMALS = _common.KNOWN_DECIMALS

PORTFOLIO_WALLETS = [w.strip() for w in os.getenv("OFFERBOOK_PORTFOLIO_WALLETS", "").split(",") if w.strip()]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("breakeven_check")

SESSION = requests.Session()


def symbol_for(mint: str) -> str:
    return KNOWN_SYMBOLS.get(mint, mint[:6] + "…" if mint else "?")


def _fetch_dexscreener_top_pair(mint: str) -> dict | None:
    """The deepest-liquidity Solana pair for this mint, per DexScreener —
    used both as the price fallback and as the pool lookup for the
    GeckoTerminal OHLCV history behind the 7-day-drop metric."""
    try:
        resp = SESSION.get(f"{DEXSCREENER_API}/{mint}", timeout=10)
        if not resp.ok:
            return None
        pairs = resp.json().get("pairs") or []
        sol_pairs = [p for p in pairs if p.get("chainId") == "solana" and p.get("priceUsd")]
        if not sol_pairs:
            return None
        sol_pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0), reverse=True)
        return sol_pairs[0]
    except Exception:
        return None


def _fetch_dexscreener_price(mint: str) -> float | None:
    pair = _fetch_dexscreener_top_pair(mint)
    return float(pair["priceUsd"]) if pair else None


def _largest_window_drop_pct(closes: list[float], window: int) -> float | None:
    """Worst peak-to-trough % decline found in any span of `window`
    consecutive candles, scanning the whole series (not just trailing)."""
    worst = None
    for start in range(len(closes)):
        peak = closes[start]
        for close in closes[start : start + window]:
            if close > peak:
                peak = close
            drop = (peak - close) / peak * 100 if peak else 0
            if worst is None or drop > worst:
                worst = drop
    return worst


def fetch_price_history_metrics(pair_address: str) -> dict | None:
    """Pulls PRICE_HISTORY_LOOKBACK_DAYS of daily candles for this pool from
    GeckoTerminal's free OHLCV endpoint (no API key required) and derives:
      - largest_7d_drop_pct: worst peak-to-trough % decline in any 7-day span
      - period_low / period_high: the lookback's price extremes, used
        upstream to show how close the live price is to either edge."""
    try:
        resp = SESSION.get(
            f"{GECKOTERMINAL_API}/networks/solana/pools/{pair_address}/ohlcv/day",
            params={"aggregate": 1, "limit": PRICE_HISTORY_LOOKBACK_DAYS},
            headers={"Accept": "application/json;version=20230302"},
            timeout=15,
        )
        if not resp.ok:
            return None
        candles = resp.json()["data"]["attributes"]["ohlcv_list"]
        if not candles:
            return None
        # GeckoTerminal returns newest-first; closes chronological (oldest first).
        closes = [c[4] for c in reversed(candles)]
        lows = [c[3] for c in candles]
        highs = [c[2] for c in candles]
        return {
            "largest_7d_drop_pct": _largest_window_drop_pct(closes, window=7),
            "period_low": min(lows),
            "period_high": max(highs),
        }
    except Exception:
        return None


def fetch_price_history_batched(mints: list[str]) -> dict[str, dict | None]:
    history: dict[str, dict | None] = {}
    for mint in mints:
        pair = _fetch_dexscreener_top_pair(mint)
        history[mint] = fetch_price_history_metrics(pair["pairAddress"]) if pair else None
    return history


def fetch_current_prices_batched(mints: list[str]) -> tuple[dict[str, float], dict[str, int]]:
    """Same approach as defaulter_capture.py's helper of the same name —
    one batched Jupiter request, DexScreener fallback for whatever Jupiter
    doesn't have."""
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
        log.warning("Could not fetch batched Jupiter prices: %s", exc)

    missing = [m for m in mints if m not in prices]
    for mint in missing:
        price = _fetch_dexscreener_price(mint)
        if price:
            prices[mint] = price
        decimals.setdefault(mint, KNOWN_DECIMALS.get(mint))
    return prices, decimals


# ---------------------------------------------------------------------------
# Macro snapshot — equities/VIX/metals/oil/BTC context, independent of any
# single collateral position.
# ---------------------------------------------------------------------------

def fetch_macro_quote(symbol: str) -> dict | None:
    try:
        resp = SESSION.get(f"{YAHOO_CHART_API}/{symbol}", headers=YAHOO_HEADERS, timeout=10)
        if not resp.ok:
            return None
        meta = resp.json()["chart"]["result"][0]["meta"]
        price = meta.get("regularMarketPrice")
        change_pct = meta.get("regularMarketChangePercent")
        prev_close = meta.get("previousClose", meta.get("chartPreviousClose"))
        if price is None or change_pct is None:
            return None
        return {"price": price, "change_pct": change_pct, "prev_close": prev_close}
    except Exception:
        return None


def fetch_macro_snapshot() -> list[dict]:
    rows = []
    for symbol, label in MACRO_SYMBOLS:
        quote = fetch_macro_quote(symbol)
        rows.append({
            "label": label,
            "price": quote["price"] if quote else None,
            "change_pct": quote["change_pct"] if quote else None,
            "prev_close": quote["prev_close"] if quote else None,
        })
    return rows


def print_macro_snapshot(rows: list[dict]) -> None:
    known = [r for r in rows if r["change_pct"] is not None]
    if not known:
        log.warning("Macro snapshot unavailable (Yahoo Finance fetch failed for every symbol).")
        return

    log.info("")
    log.info("Macro snapshot:")
    for r in rows:
        if r["change_pct"] is None:
            log.info("  %-14s —", r["label"])
            continue
        arrow = "▲" if r["change_pct"] > 0 else "▼" if r["change_pct"] < 0 else "—"
        prev_close_str = f"{r['prev_close']:,.2f}" if r["prev_close"] is not None else "—"
        log.info("  {:<14}{:>14,.2f}  {}{:>6.2f}%   last close {:>12}".format(
            r["label"], r["price"], arrow, r["change_pct"], prev_close_str,
        ))

    equities = [r["change_pct"] for r in known if r["label"] in ("S&P 500 fut", "Nasdaq fut", "Dow fut")]
    vix = next((r["change_pct"] for r in known if r["label"] == "VIX"), None)
    if equities and vix is not None:
        avg_equity = sum(equities) / len(equities)
        if avg_equity < 0 and vix > 0:
            read = "risk-off — equity futures down, VIX up"
        elif avg_equity > 0 and vix < 0:
            read = "risk-on — equity futures up, VIX down"
        else:
            read = "mixed — equity futures and VIX not moving together"
        log.info("  → %s", read)

    # VIX term structure: front-month future (^VFTW1) priced BELOW spot VIX
    # is backwardation — a stress signature, since spot has spiked faster
    # than the futures curve. Priced ABOVE spot (the normal state) is
    # contango — the market expects today's vol level to fade/mean-revert.
    vix_spot = next((r["price"] for r in known if r["label"] == "VIX"), None)
    vix_fut = next((r["price"] for r in known if r["label"] == "VIX fut"), None)
    if vix_spot is not None and vix_fut is not None:
        spread_pct = (vix_fut - vix_spot) / vix_spot * 100
        structure = "backwardation (stress signature)" if vix_fut < vix_spot else "contango (normal)" if vix_fut > vix_spot else "flat"
        log.info("  → VIX term structure: %s — fut %+.2f%% vs spot", structure, spread_pct)
    log.info("")


def fetch_offer(pubkey: str) -> dict | None:
    try:
        return _common.api_get(SESSION, API_BASE, f"/offer/{pubkey}")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise


def fetch_loan(pubkey: str) -> dict | None:
    try:
        return _common.api_get(SESSION, API_BASE, f"/loan/{pubkey}")
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return None
        raise


def fetch_lending_offers_for(address: str) -> list[dict]:
    return _common.fetch_all_pages(
        SESSION, API_BASE, "/offers",
        {
            "offerType": "lending", "status": "Active,PartiallyFilled", "creator": address,
            "showUnverified": "true", "includeUnderfunded": "true",
        },
        PAGE_SIZE,
    )


def fetch_active_loans_for(address: str) -> list[dict]:
    """Platform-wide active loans, filtered client-side to this address as
    lender — same approach portfolio_health.py/address_snapshot.py use
    (no creator/lender filter exists on this endpoint)."""
    loans = _common.fetch_all_pages(SESSION, API_BASE, "/loans/status/active", None, PAGE_SIZE)
    return [l for l in loans if l.get("lender") == address]


# Reverse of KNOWN_SYMBOLS — lets --token take a human ticker ("USELESS")
# instead of requiring the raw mint address every time.
_SYMBOL_TO_MINT = {sym.upper(): mint for mint, sym in KNOWN_SYMBOLS.items()}


def resolve_token_mint(token: str) -> str:
    """--token accepts either a known ticker (case-insensitive) or a raw
    mint address directly — anything not found in KNOWN_SYMBOLS is assumed
    to already be a mint."""
    return _SYMBOL_TO_MINT.get(token.upper(), token)


def fetch_active_loans_for_token(collateral_mint: str) -> list[dict]:
    """Platform-wide active loans backed by `collateral_mint`, regardless
    of lender — the one mode in this script that looks beyond your own
    wallets, for gauging book-wide risk on a specific collateral token
    (e.g. every open USELESS-backed loan on the platform, not just yours).

    De-duped by pubkey: a loan extended/rolled over mid-fetch can shift
    position across pages and get returned twice by /loans/status/active's
    pagination (confirmed live — same pubkey, identical fields, both pages).
    Harmless for a display-only list, but would double-count this
    function's book-wide summary totals if left in."""
    loans = _common.fetch_all_pages(SESSION, API_BASE, "/loans/status/active", None, PAGE_SIZE)
    matched = {}
    for l in loans:
        if _mint_of(l, "collateralMint", "collateral") == collateral_mint:
            matched[l.get("pubkey")] = l
    return list(matched.values())


# ---------------------------------------------------------------------------
# Row construction
# ---------------------------------------------------------------------------

def _mint_of(obj: dict, field: str, asset_key: str) -> str:
    return obj.get(field) or _mint_from_asset(obj.get(asset_key, {}))


def row_from_offer(offer: dict) -> dict | None:
    if offer.get("offerType") != "lending":
        return None
    principal_mint = _mint_of(offer, "principalMint", "principal")
    if principal_mint != USDC_MINT:
        return None
    collateral_mint = _mint_of(offer, "collateralMint", "collateral")
    principal_raw = offer.get("remainingPrincipal", offer.get("principalAmount", 0))
    collateral_raw = offer.get("remainingCollateral", offer.get("collateralAmount", 0))
    if principal_raw <= 0 or collateral_raw <= 0:
        return None
    return {
        "kind": "OFFER",
        "pubkey": offer.get("pubkey", ""),
        "collateral_mint": collateral_mint,
        "principal_usd": principal_raw / 10 ** USDC_DECIMALS,
        "collateral_raw": collateral_raw,
        "due": offer.get("expiredAt", ""),
        "lender": offer.get("creator", ""),
        "duration_secs": offer.get("duration") or 0,
    }


def row_from_loan(loan: dict) -> dict | None:
    principal_mint = _mint_of(loan, "principalMint", "principal")
    if principal_mint != USDC_MINT:
        return None
    collateral_mint = _mint_of(loan, "collateralMint", "collateral")
    principal_raw = loan.get("outstandingPrincipal", loan.get("principalAmount", 0))
    collateral_raw = loan.get("outstandingCollateral", loan.get("collateralAmount", 0))
    if principal_raw <= 0 or collateral_raw <= 0:
        return None
    return {
        "kind": "LOAN",
        "pubkey": loan.get("pubkey", ""),
        "collateral_mint": collateral_mint,
        "principal_usd": principal_raw / 10 ** USDC_DECIMALS,
        "collateral_raw": collateral_raw,
        "due": loan.get("expiredAt", ""),
        "lender": loan.get("lender", ""),
        "duration_secs": loan.get("duration") or 0,
    }


def finalize_row(row: dict, price: float | None, decimals: int | None, history: dict | None) -> dict:
    """Fill in the derived fields (collateral whole amount, current value,
    breakeven price vs principal, % drop needed, price-history metrics)
    once a live price is known. Mutates and returns `row`."""
    collateral_whole = row["collateral_raw"] / 10 ** decimals if decimals is not None else None
    row["collateral_symbol"] = symbol_for(row["collateral_mint"])
    row["collateral_whole"] = collateral_whole
    row["largest_7d_drop_pct"] = history["largest_7d_drop_pct"] if history else None

    if price and collateral_whole:
        row["collateral_usd_now"] = collateral_whole * price
        row["current_ltv_pct"] = row["principal_usd"] / row["collateral_usd_now"] * 100
        row["price_now"] = price
        row["breakeven_principal"] = row["principal_usd"] / collateral_whole
        row["drop_pct_principal"] = (1 - row["breakeven_principal"] / price) * 100
    else:
        for k in ("collateral_usd_now", "current_ltv_pct", "price_now",
                   "breakeven_principal", "drop_pct_principal"):
            row[k] = None

    if price and history and history["period_low"] and history["period_high"]:
        row["pct_above_period_low"] = (price - history["period_low"]) / history["period_low"] * 100
        row["pct_below_period_high"] = (history["period_high"] - price) / history["period_high"] * 100
    else:
        row["pct_above_period_low"] = None
        row["pct_below_period_high"] = None
    return row


# A repeat of the token's own worst 7-day move needs at least this much
# more cushion than that worst move to not count as "tight".
TIGHT_CUSHION_MULTIPLIER = 1.25
# "Near its floor" — within this % of the 90-day low.
NEAR_LOW_PCT = 20
# "Falling knife" pattern — still at least this far above the 90-day low
# (so the low hasn't been retested) while also down at least this much
# from the 90-day high (so it's mid-correction, not sitting at the top).
FALLING_KNIFE_ABV_LOW_PCT = 100
FALLING_KNIFE_BLW_HIGH_PCT = 30


def renewal_call(row: dict) -> tuple[str, str]:
    """A rough renew/hold-off call from cushion vs. this token's own price
    history. Not a prediction — a heuristic for where to spend scrutiny:
    - AVOID: the cushion to principal-breakeven is no bigger than (or only
      barely bigger than) the worst 7-day move this token has already
      made — i.e. a repeat of its own history alone could breach breakeven.
    - CAUTION: cushion clears that bar, but either it's tight, or the
      token is still well above its 90-day low despite being well off its
      90-day high (a correction that hasn't found a floor yet).
    - RENEW: cushion comfortably clears the worst-case history, and
      (if known) the token is already trading near its 90-day low, where
      a repeat of its worst week is less likely to carve out a new one.
    """
    cushion = row["drop_pct_principal"]
    worst_7d = row["largest_7d_drop_pct"]
    abv_low = row["pct_above_period_low"]
    blw_high = row["pct_below_period_high"]

    if worst_7d is None or abv_low is None or blw_high is None:
        return "MANUAL", "no price history available — judge on cushion alone"

    if cushion <= worst_7d:
        return "AVOID", (
            f"cushion ({cushion:.0f}%) is at or below this token's worst 7-day drop on "
            f"record ({worst_7d:.0f}%) — a repeat of that alone could breach breakeven"
        )

    tight = cushion <= worst_7d * TIGHT_CUSHION_MULTIPLIER
    falling_knife = abv_low >= FALLING_KNIFE_ABV_LOW_PCT and blw_high >= FALLING_KNIFE_BLW_HIGH_PCT
    near_low = abv_low <= NEAR_LOW_PCT

    if falling_knife and tight:
        return "AVOID", (
            f"cushion is tight against the worst 7-day move on record AND the token is still "
            f"{abv_low:.0f}% above its 90-day low despite being {blw_high:.0f}% off its high — "
            f"no floor established yet"
        )
    if falling_knife:
        return "CAUTION", (
            f"still {abv_low:.0f}% above its 90-day low despite correcting {blw_high:.0f}% off "
            f"its high — hasn't proven a floor yet"
        )
    if tight:
        return "CAUTION", f"cushion ({cushion:.0f}%) is close to the worst 7-day move on record ({worst_7d:.0f}%)"
    if near_low:
        return "RENEW", f"cushion clears worst-case history and it's already trading near its 90-day low ({abv_low:.0f}% above it)"
    return "RENEW", f"cushion ({cushion:.0f}%) comfortably clears the worst 7-day move on record ({worst_7d:.0f}%)"


def _fmt_due(due: str) -> str:
    if not due:
        return "—"
    try:
        dt = datetime.fromisoformat(due.replace("Z", "+00:00"))
        hrs = (dt - datetime.now(timezone.utc)).total_seconds() / 3600
        return f"{hrs:.0f}h" if hrs >= 0 else "overdue"
    except ValueError:
        return "—"


def print_rows(rows: list[dict]) -> None:
    if not rows:
        log.info("No live lending offers or active loans found.")
        return

    priced = [r for r in rows if r["price_now"] is not None]
    unpriced = [r for r in rows if r["price_now"] is None]
    # Most at-risk first — smallest cushion to the principal-only breakeven.
    priced.sort(key=lambda r: r["drop_pct_principal"])

    log.info("")
    col = "{:<6}{:<10}{:>11}{:>10}{:>11}{:>12}{:>8}{:>10}{:>9}{:>9}{:>9}{:>8}"
    log.info(col.format(
        "type", "collat", "principal", "price", "LTV", "breakeven", "drop%", "worst 7d", "abv low", "blw high", "call", "due",
    ))
    calls = {}
    for r in priced:
        worst_7d = f"{r['largest_7d_drop_pct']:.1f}%" if r["largest_7d_drop_pct"] is not None else "—"
        abv_low = f"{r['pct_above_period_low']:.1f}%" if r["pct_above_period_low"] is not None else "—"
        blw_high = f"{r['pct_below_period_high']:.1f}%" if r["pct_below_period_high"] is not None else "—"
        label, reason = renewal_call(r)
        calls[r["pubkey"]] = (label, reason)
        log.info(
            "{:<6}{:<10}{:>11}{:>10}{:>10.1f}%{:>12}{:>7.1f}%{:>10}{:>9}{:>9}{:>9}{:>8}".format(
                r["kind"], r["collateral_symbol"],
                f"${r['principal_usd']:,.0f}",
                f"${r['price_now']:.4g}", r["current_ltv_pct"],
                f"${r['breakeven_principal']:.4g}", r["drop_pct_principal"],
                worst_7d, abv_low, blw_high, label,
                _fmt_due(r["due"]),
            )
        )
    if unpriced:
        log.info("")
        log.info("No live price available (skipped breakeven calc) for:")
        for r in unpriced:
            log.info("  %s  %s  principal $%s  (%s)", r["kind"], r["collateral_symbol"], f"{r['principal_usd']:,.2f}", r["pubkey"])

    log.info("")
    log.info("Sorted by least cushion first (smallest % drop to breakeven) — these are the most exposed to a price drop.")
    log.info(f"\"worst 7d\" = the largest 7-day peak-to-trough decline seen in the trailing {PRICE_HISTORY_LOOKBACK_DAYS} days — a feel for how violent this collateral's moves can get.")
    log.info(f"\"abv low\"/\"blw high\" = how far the live price sits above its {PRICE_HISTORY_LOOKBACK_DAYS}-day low / below its {PRICE_HISTORY_LOOKBACK_DAYS}-day high — near 0% on \"abv low\" means it's already revisiting its floor; large and growing on \"blw high\" means it's still falling from a peak with no floor established yet.")
    log.info("\"call\" is a heuristic, not a prediction — why for each row:")
    for r in priced:
        label, reason = calls[r["pubkey"]]
        log.info("  %-6s %-10s $%-8s (%s): %s — %s", r["kind"], r["collateral_symbol"], f"{r['principal_usd']:,.0f}", _fmt_due(r["due"]), label, reason)


def process_pubkey(pubkey: str) -> list[dict]:
    log.info("Looking up %s …", pubkey)
    offer = fetch_offer(pubkey)
    if offer is not None:
        if offer.get("status") not in ("active", "partiallyFilled"):
            log.error("Offer %s is %s, not live.", pubkey, offer.get("status"))
            return []
        row = row_from_offer(offer)
        if row is None:
            log.error("Offer %s isn't a USDC-principal lending offer — out of scope for this tool.", pubkey)
            return []
        return [row]

    loan = fetch_loan(pubkey)
    if loan is not None:
        if loan.get("status") != "active":
            log.error("Loan %s is %s, not active.", pubkey, loan.get("status"))
            return []
        row = row_from_loan(loan)
        if row is None:
            log.error("Loan %s isn't a USDC-principal loan — out of scope for this tool.", pubkey)
            return []
        return [row]

    log.error("%s wasn't found as either an offer or a loan.", pubkey)
    return []


def process_address(address: str) -> list[dict]:
    log.info("Fetching live lending offers and active loans for %s …", address)
    offers = fetch_lending_offers_for(address)
    loans = fetch_active_loans_for(address)
    log.info("  → %d live lending offer(s), %d active loan(s) as lender", len(offers), len(loans))

    rows = []
    for o in offers:
        r = row_from_offer(o)
        if r:
            rows.append(r)
    for l in loans:
        r = row_from_loan(l)
        if r:
            rows.append(r)
    return rows


def process_token(token: str) -> list[dict]:
    """Platform-wide: every open (active) loan backed by `token`'s
    collateral, regardless of lender — unlike every other mode in this
    script, NOT scoped to your own wallets. `token` can be a known ticker
    (e.g. "USELESS") or a raw mint address."""
    mint = resolve_token_mint(token)
    log.info("Fetching active loans backed by %s (%s) platform-wide …", symbol_for(mint), mint)
    loans = fetch_active_loans_for_token(mint)
    log.info("  → %d active loan(s)", len(loans))

    rows = []
    for l in loans:
        r = row_from_loan(l)
        if r:
            rows.append(r)
    return rows


def print_token_breakeven_table(rows: list[dict]) -> None:
    """Loan-by-loan breakeven breakdown for a --token scan: every open loan
    on this collateral platform-wide, with lender/duration/current
    collateral value alongside the breakeven price and cushion, sorted by
    least cushion first — then a book-wide summary (blended breakeven =
    total principal / total collateral, plus the single most/least exposed
    loan). Deliberately a plain per-loan table, not print_rows' wider
    history/call-heuristic columns — those lean on a token's OWN price
    history, which is a different question from "where does this specific
    book of loans sit today"."""
    if not rows:
        log.info("No active loans found for this token.")
        return

    priced = [r for r in rows if r["price_now"] is not None]
    unpriced = [r for r in rows if r["price_now"] is None]
    priced.sort(key=lambda r: r["drop_pct_principal"])

    log.info("")
    col = "{:<46}{:<14}{:>10}{:>14}{:>20}{:>16}{:>14}{:>8}"
    log.info(col.format(
        "loan", "lender", "duration", "principal $", "collateral", "collateral $", "breakeven $", "drop%",
    ))
    log.info("-" * 142)
    for r in priced:
        duration_days = r["duration_secs"] / 86400 if r.get("duration_secs") else None
        duration_str = f"{duration_days:.1f}d" if duration_days else "—"
        lender = r.get("lender") or ""
        lender_short = f"{lender[:6]}…{lender[-4:]}" if lender else "—"
        collateral_str = f"{r['collateral_whole']:,.2f} {r['collateral_symbol']}"
        log.info(col.format(
            r["pubkey"], lender_short, duration_str, f"${r['principal_usd']:,.2f}",
            collateral_str, f"${r['collateral_usd_now']:,.2f}",
            f"${r['breakeven_principal']:.6g}", f"{r['drop_pct_principal']:.1f}%",
        ))

    if unpriced:
        log.info("")
        log.info("No live price available (skipped breakeven calc) for:")
        for r in unpriced:
            log.info("  principal $%s  (%s)", f"{r['principal_usd']:,.2f}", r["pubkey"])

    if not priced:
        return

    total_principal = sum(r["principal_usd"] for r in priced)
    total_collateral = sum(r["collateral_whole"] for r in priced)
    blended_breakeven = total_principal / total_collateral if total_collateral else None
    symbol = priced[0]["collateral_symbol"]

    log.info("")
    log.info("-" * 142)
    log.info(
        "TOTAL  %d loan(s)  principal $%s  collateral %s %s",
        len(priced), f"{total_principal:,.2f}", f"{total_collateral:,.2f}", symbol,
    )
    if blended_breakeven is not None:
        log.info("Blended (book-wide) breakeven price: $%.6g", blended_breakeven)
        worst, best = priced[0], priced[-1]
        log.info(
            "Least cushion (most exposed) : $%.6g breakeven  (%s, drop %.1f%%)",
            worst["breakeven_principal"], worst["pubkey"], worst["drop_pct_principal"],
        )
        log.info(
            "Most cushion  (safest)       : $%.6g breakeven  (%s, drop %.1f%%)",
            best["breakeven_principal"], best["pubkey"], best["drop_pct_principal"],
        )
    log.info("")
    log.info("Sorted by least cushion first — platform-wide, not scoped to your own wallets.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--offer", default=None, help="A single offer or loan pubkey (auto-detected).")
    target.add_argument("--address", default=None, help="A wallet address — every live offer + active loan for it.")
    target.add_argument("--token", default=None, help="A collateral ticker (e.g. USELESS) or mint address — platform-wide, loan-by-loan breakeven for EVERY open loan backed by it (lender, duration, current collateral value included), not just your own wallets.")
    parser.add_argument("--no-macro", action="store_true", help="Skip the equities/VIX/metals/oil/BTC macro snapshot.")
    args = parser.parse_args()

    if not args.no_macro:
        print_macro_snapshot(fetch_macro_snapshot())

    if args.offer:
        rows = process_pubkey(args.offer)
    elif args.address:
        rows = process_address(args.address)
    elif args.token:
        rows = process_token(args.token)
    else:
        if not PORTFOLIO_WALLETS:
            log.error("No --offer/--address/--token given and OFFERBOOK_PORTFOLIO_WALLETS isn't set in .env.")
            sys.exit(1)
        rows = []
        for w in PORTFOLIO_WALLETS:
            rows.extend(process_address(w))

    if not rows:
        log.info("Nothing to check.")
        return

    mints = sorted({r["collateral_mint"] for r in rows if r["collateral_mint"]})
    prices, decimals = fetch_current_prices_batched(mints)
    log.info("Live prices resolved for %d/%d collateral mint(s)", len(prices), len(mints))
    history = fetch_price_history_batched(mints)

    finalized = [
        finalize_row(r, prices.get(r["collateral_mint"]), decimals.get(r["collateral_mint"]), history.get(r["collateral_mint"]))
        for r in rows
    ]
    if args.token:
        print_token_breakeven_table(finalized)
    else:
        print_rows(finalized)


if __name__ == "__main__":
    main()
