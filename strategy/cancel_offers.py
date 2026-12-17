"""
Offerbook Kill Switch — Cancel Open Offers
==========================================
Asks which strategy to cancel (1-day, 3-day, 7-day, 15-day, all, or
expired-only), then fetches and cancels matching offers in batches.

"expired" targets offers whose `expiredAt` has already passed, regardless
of duration — these commonly linger because the API doesn't promptly
relabel a past-expiry offer's status away from "active"/"partiallyFilled"
on its own (confirmed live: offers well past their `expiredAt` still report
status "active"), so a plain `status=expired` filter alone would miss them.
Detection is therefore done client-side by comparing each offer's own
`expiredAt` to now (same approach `soon_to_expire.py` uses for loans), not
by trusting the status label. These are worth cleaning up specifically
because a still-`isFunded:true` expired offer keeps its escrow backing
claimed — see [strategy/README.md's "Offer funding: topup modes"](README.md#offer-funding-topup-modes)
for why that silently starves any NEW offer creation of capital it looks
like you should have.

Handles "underfunded" offers (orphaned on-chain PDAs that the API won't list)
by scanning on-chain accounts directly via getProgramAccounts — except in
`--days expired` mode, where orphans are skipped rather than assumed
expired, since their account data isn't decoded here and there's no
`expiredAt` to check them against.

Signing modes:
  --ledger        Sign with a Ledger hardware wallet (default). Requires the
                   Solana app open on-device; you approve each transaction
                   with a button press. In Ledger mode you're interactively
                   prompted which account to cancel offers on (see
                   KNOWN_LEDGER_ACCOUNTS below) unless --ledger-path is given —
                   there's no single "default" account here, unlike
                   create_targeted_offers.py, since this script is meant to
                   operate on whichever wallet's offers you're cleaning up.
  --private-key   Sign with OFFERBOOK_PRIVATE_KEY from .env (hot wallet).

Collateral filtering (--collateral / --exclude-collateral, mutually
exclusive): layers on top of whichever --days strategy is picked, same
symbol-or-mint resolution every strategy/ script uses (curated table →
allocation_config.yaml's comments → assumed-raw-mint). --collateral keeps
ONLY offers on that collateral; --exclude-collateral keeps everything
EXCEPT that collateral (e.g. "cancel everything except USELESS" ==
--days all --exclude-collateral USELESS). If neither flag is given, you're
prompted interactively (same as the strategy/account prompts above) —
"no filter" is the default there, just press enter. On-chain orphan PDAs
(see above) are always skipped when a collateral filter is active,
regardless of --days — an orphan's collateral mint isn't decoded here, so
there's no way to verify it belongs in a collateral-filtered cancel, and
silently guessing wrong would mean cancelling (or sparing) the wrong offer.

Usage:
  python cancel_offers.py                   # prompts for strategy AND which account, Ledger signing
  python cancel_offers.py --ledger-path "44'/501'/1'"  # skip the account prompt
  python cancel_offers.py --private-key     # sign with the hot wallet key instead
  python cancel_offers.py --days 7          # skip the strategy prompt, cancel 7-day offers
  python cancel_offers.py --days all        # skip the strategy prompt, cancel everything
  python cancel_offers.py --days expired    # skip the strategy prompt, cancel only offers past their expiredAt (any duration)
  python cancel_offers.py --days all --collateral USELESS          # cancel ALL offers, but only on USELESS collateral
  python cancel_offers.py --days all --exclude-collateral USELESS  # cancel ALL offers EXCEPT those on USELESS collateral
  python cancel_offers.py --withdraw        # also pull funds back to wallet
  python cancel_offers.py --yes             # skip the signing-mode confirmation prompt
  DRY_RUN=true python cancel_offers.py      # preview without submitting
"""
from __future__ import annotations

from dotenv import load_dotenv
load_dotenv()

import argparse
import base64
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import base58
import requests

# Shared modules live in ../lib — see README's repo-layout note.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import offerbook_common as _common

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

API_BASE      = os.getenv("OFFERBOOK_API_BASE",    "https://api.offerbook.jup.ag/api/v1")
TX_API_BASE   = os.getenv("OFFERBOOK_TX_API_BASE", "https://builder.offerbook.jup.ag/api/v1")
SOLANA_RPC    = os.getenv("SOLANA_RPC",            "https://api.mainnet-beta.solana.com")
WALLET_PUBKEY = os.getenv("OFFERBOOK_WALLET",      "")
PRIVATE_KEY_B58 = os.getenv("OFFERBOOK_PRIVATE_KEY", "")
DRY_RUN       = os.getenv("DRY_RUN", "false").lower() in ("1", "true", "yes")

# "ledger" or "private_key" — Ledger is the default signing mode.
SIGNING_MODE   = os.getenv("OFFERBOOK_SIGNING_MODE", "ledger").strip().lower()
LEDGER_PATH    = os.getenv("OFFERBOOK_LEDGER_PATH", "44'/501'/0'")

# Named Ledger accounts in use, for the interactive account-picker prompt below.
# Purely a labeling convenience — any derivation path works via --ledger-path
# or the prompt's "custom" option, this dict just saves re-typing/misremembering
# the known ones.
KNOWN_LEDGER_ACCOUNTS: dict[str, tuple[str, str]] = {
    "1": ("44'/501'/0'", "Original / general strategy account"),
    "2": ("44'/501'/1'", "Targeted-offers account"),
    "3": ("44'/501'/2'", "Third wallet account"),
}

BATCH_SIZE = 15   # offers per cancel tx -- tested against the live builder API at
                  # 955 bytes/tx (Solana's 1232-byte tx limit), ~23% headroom left
PAGE_SIZE  = 100

KNOWN_SYMBOLS = _common.KNOWN_SYMBOLS
SYMBOL_TO_MINT = {sym.upper(): mint for mint, sym in KNOWN_SYMBOLS.items()}

# strategy.py's allocation_config.yaml lists far more tokens (with symbols in
# its own comments) than the curated KNOWN_SYMBOLS table — second-tier
# symbol->mint lookup, same approach create_manual_offer.py/fixed_terms_offers.py use.
ALLOCATION_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "allocation_config.yaml")
_allocation_symbol_to_mint_cache: dict[str, str] | None = None


def is_valid_pubkey(s: str) -> bool:
    """A Solana pubkey base58-decodes to exactly 32 bytes."""
    try:
        return len(base58.b58decode(s)) == 32
    except Exception:
        return False


def resolve_collateral_token(tok: str) -> str:
    """
    Resolve a symbol (e.g. "USELESS") or raw mint address to a mint address:
      1. SYMBOL_TO_MINT (curated table) — fastest, most common.
      2. allocation_config.yaml's own comments (scraped, same as
         strategy.py's resolve_collateral_token) — covers the longer tail of
         tokens configured there but not in the curated table.
      3. Otherwise assumed to already be a raw mint address — validated as a
         plausible base58 pubkey; exits with a clear error instead of
         silently filtering against a malformed mint that would never match.
    """
    global _allocation_symbol_to_mint_cache
    tok = tok.strip()
    upper = tok.upper()
    if upper in SYMBOL_TO_MINT:
        return SYMBOL_TO_MINT[upper]

    if _allocation_symbol_to_mint_cache is None:
        _allocation_symbol_to_mint_cache = _common.build_symbol_to_mint_from_allocation_config(ALLOCATION_CONFIG_PATH)
    if upper in _allocation_symbol_to_mint_cache:
        return _allocation_symbol_to_mint_cache[upper]

    if not is_valid_pubkey(tok):
        log.error(
            "%r isn't a known symbol or a valid mint address (checked the curated table and "
            "allocation_config.yaml's comments). If it's a typo, fix it; otherwise pass the raw mint.",
            tok,
        )
        sys.exit(1)
    return tok

# Duration in seconds for each strategy — used to filter offers by type.
# "expired" has no duration of its own (it cuts across every duration) —
# None here just means "don't filter by duration"; it's distinguished from
# "all" in main() via the strategy_key string itself, not this value.
STRATEGIES: dict[str, int | None] = {
    "1":   1  * 24 * 60 * 60,   # 86 400
    "3":   3  * 24 * 60 * 60,   # 259 200
    "7":   7  * 24 * 60 * 60,   # 604 800
    "15":  15 * 24 * 60 * 60,   # 1 296 000
    "all": None,                 # no filter — cancel everything
    "expired": None,             # no duration filter — filtered by expiredAt instead, see fetch_my_offers()
}

STRATEGY_LABELS = {
    "1":   "1-day  strategy  (70% max LTV, 86 400 s duration)",
    "3":   "3-day  strategy  (65% max LTV, 259 200 s duration)",
    "7":   "7-day  strategy  (45% max LTV, 604 800 s duration)",
    "15":  "15-day strategy  (25% max LTV, 1 296 000 s duration)",
    "all": "ALL open offers  (every strategy)",
    "expired": "EXPIRED offers only  (any duration — past expiredAt, regardless of status label)",
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

SESSION = requests.Session()
SESSION.headers["Content-Type"] = "application/json"


def _get(path: str, **params) -> Any:
    return _common.api_get(SESSION, API_BASE, path, params)


def _post_tx(endpoint: str, payload: dict) -> dict:
    return _common.post_tx(SESSION, TX_API_BASE, endpoint, payload)

# ---------------------------------------------------------------------------
# Signer (lazy — only needed when DRY_RUN=false)
# ---------------------------------------------------------------------------

_keypair = None


def _get_keypair():
    global _keypair
    if _keypair is not None:
        return _keypair
    try:
        import base58
        from solders.keypair import Keypair  # type: ignore
    except ImportError:
        log.error("Missing dependencies: pip install solders base58")
        sys.exit(1)
    _keypair = Keypair.from_bytes(base58.b58decode(PRIVATE_KEY_B58))
    return _keypair


def resolve_signer_wallet() -> str:
    """Thin wrapper: delegates to offerbook_common, updates this module's WALLET_PUBKEY."""
    global WALLET_PUBKEY
    WALLET_PUBKEY = _common.resolve_signer_wallet(SIGNING_MODE, WALLET_PUBKEY, LEDGER_PATH)
    return WALLET_PUBKEY


def confirm_signing_mode(skip_prompt: bool) -> None:
    _common.confirm_signing_mode(SIGNING_MODE, WALLET_PUBKEY, LEDGER_PATH, DRY_RUN, skip_prompt)

# ---------------------------------------------------------------------------
# Account selection prompt (Ledger mode only)
# ---------------------------------------------------------------------------

def prompt_ledger_path() -> str:
    """
    Interactively ask which Ledger account to cancel offers on. Unlike
    create_targeted_offers.py (which always targets its own dedicated
    account), this script is a general cleanup tool meant to run against
    whichever wallet you're pointed at — so it always asks rather than
    silently defaulting, to avoid cancelling (or worse, failing to find)
    offers on the wrong account.
    """
    print()
    print("Which account do you want to cancel offers on?")
    print()
    for key, (path, label) in KNOWN_LEDGER_ACCOUNTS.items():
        print(f"  [{key}]  {label}  ({path})")
    print(f"  [c]  Custom derivation path")
    print()
    while True:
        choice = input("Choice: ").strip().lower()
        if choice in KNOWN_LEDGER_ACCOUNTS:
            return KNOWN_LEDGER_ACCOUNTS[choice][0]
        if choice == "c":
            custom = input("Enter derivation path (e.g. \"44'/501'/2'\"): ").strip()
            if custom:
                return custom
            print("  Path can't be empty")
            continue
        print(f"  Please enter one of: {', '.join(KNOWN_LEDGER_ACCOUNTS)}, or 'c' for custom")

# ---------------------------------------------------------------------------
# Strategy selection prompt
# ---------------------------------------------------------------------------

def prompt_strategy() -> tuple[str, str | None, str | None]:
    """
    Interactively ask which offers to cancel. "only"/"except" sit right in
    this same menu (not a separate followup question) since "cancel all
    offers except USELESS" is one decision, not two — picking either
    immediately asks which collateral, right here, and implies every
    duration (strategy_key "all"; there's no standalone duration to combine
    with a collateral choice made at this level — --days + --collateral/
    --exclude-collateral together is still available non-interactively, see
    module docstring).

    Returns (strategy_key, collateral_tok, exclude_collateral_tok) — one of
    '1'/'3'/'7'/'15'/'all'/'expired' for strategy_key; the latter two are
    both None unless "only"/"except" was picked (at most one non-None), as
    the raw symbol/mint string typed, NOT yet resolved to a mint
    (resolve_collateral_token() happens once in main(), same as the
    CLI-flag path, so every path goes through identical resolution).
    """
    print()
    print("Which offers do you want to cancel?")
    print()
    for key, label in STRATEGY_LABELS.items():
        print(f"  [{key:8s}]  {label}")
    print(f"  [{'only':8s}]  ONLY a specific collateral  (every duration)")
    print(f"  [{'except':8s}]  ALL offers EXCEPT a specific collateral  (every duration)")
    print()
    while True:
        choice = input("Choice: ").strip().lower()
        if choice in STRATEGIES:
            return choice, None, None
        if choice == "only":
            tok = input("  Collateral symbol or mint to ONLY cancel: ").strip()
            if tok:
                return "all", tok, None
            print("  Can't be blank")
            continue
        if choice == "except":
            tok = input("  Collateral symbol or mint to EXCLUDE: ").strip()
            if tok:
                return "all", None, tok
            print("  Can't be blank")
            continue
        print("  Please enter 1, 3, 7, 15, all, expired, only, or except")

# ---------------------------------------------------------------------------
# Collateral filter prompt
# ---------------------------------------------------------------------------

def prompt_collateral_filter() -> tuple[str | None, str | None]:
    """
    Interactively ask whether to additionally filter by collateral, on top
    of whichever strategy was picked above. Only asked when neither
    --collateral nor --exclude-collateral was given on the command line.
    Unlike the strategy/account prompts, "no filter" is the default (just
    press enter) — most cancel runs don't care about collateral at all, so
    this shouldn't force an extra decision on the common path.

    Returns (collateral, exclude_collateral) — at most one is non-None —
    as the raw symbol/mint string the user typed, NOT yet resolved to a
    mint (resolve_collateral_token() happens once in main(), same as the
    CLI-flag path, so both paths go through identical resolution/validation).
    """
    print()
    print("Filter by collateral? (optional — on top of the strategy above)")
    print()
    print("  [n]  No filter — cancel across all collateral  (default)")
    print("  [o]  Only a specific collateral")
    print("  [e]  Exclude a specific collateral")
    print()
    while True:
        choice = input("Choice [n]: ").strip().lower()
        if choice in ("", "n"):
            return None, None
        if choice == "o":
            tok = input("  Collateral symbol or mint to ONLY cancel: ").strip()
            if tok:
                return tok, None
            print("  Can't be blank")
            continue
        if choice == "e":
            tok = input("  Collateral symbol or mint to EXCLUDE: ").strip()
            if tok:
                return None, tok
            print("  Can't be blank")
            continue
        print("  Please enter n, o, or e")

# ---------------------------------------------------------------------------
# Fetch offers
# ---------------------------------------------------------------------------

OFFERBOOK_PROGRAM_ID = "offerbkFMvVfpQhL8ZQ5iromnjct5rz3r52B9ewu3ie"


def _offer_is_expired(offer: dict, now: datetime) -> bool:
    """True if `offer` is past its own expiredAt, OR already literally
    labeled status "expired" — checked both ways since live data shows the
    API doesn't reliably relabel a past-expiry offer's status away from
    "active"/"partiallyFilled" on its own, so the status label alone can't
    be trusted (confirmed: offers minutes past their expiredAt still report
    status "active")."""
    if str(offer.get("status", "")).lower() == "expired":
        return True
    expired_at = offer.get("expiredAt")
    if not expired_at:
        return False
    return datetime.fromisoformat(expired_at.replace("Z", "+00:00")) <= now


def fetch_my_offers(duration_filter: int | None, expired_only: bool = False) -> list[dict]:
    """
    Return lending offers for WALLET_PUBKEY, filtered either by duration
    (duration_filter, in seconds) or by expiry (expired_only — offers past
    their own expiredAt, regardless of duration; see _offer_is_expired()).
    The two modes are mutually exclusive — expired_only ignores
    duration_filter entirely, since "expired" cuts across every duration.

    showUnverified=true and includeUnderfunded=true are both required — the API
    hides offers whose collateral isn't Jupiter-verified, and separately hides
    underfunded ones, by default. Missing either would mean "cancel all my
    offers" silently leaves some of them live. (fetch_onchain_orphans() below
    also catches whatever this still misses, as a second line of defense.)

    In expired_only mode the status filter also includes "Expired" (on top
    of "Active,PartiallyFilled") to catch any offer the API HAS already
    relabeled, even though in practice the still-"active"-labeled stragglers
    caught by the expiredAt comparison below are the common case.
    """
    status = "Active,PartiallyFilled,Expired" if expired_only else "Active,PartiallyFilled"
    offers: list[dict] = []
    offset = 0
    while True:
        page = _get(
            "/offers",
            creator=WALLET_PUBKEY,
            offerType="lending",
            status=status,
            showUnverified="true",
            includeUnderfunded="true",
            limit=PAGE_SIZE,
            offset=offset,
        )
        items = page.get("data", page) if isinstance(page, dict) else page
        if not items:
            break
        offers.extend(items)
        if len(items) < PAGE_SIZE:
            break
        offset += PAGE_SIZE

    if expired_only:
        before = len(offers)
        now = datetime.now(timezone.utc)
        offers = [o for o in offers if _offer_is_expired(o, now)]
        log.info(
            "Filtered to %d expired offer(s)  (%d total fetched across active/partiallyFilled/expired)",
            len(offers), before,
        )
    elif duration_filter is not None:
        before = len(offers)
        offers = [o for o in offers if o.get("duration") == duration_filter]
        log.info(
            "Filtered to %d offer(s) with duration=%d s  (%d total fetched)",
            len(offers), duration_filter, before,
        )
    return offers


def fetch_onchain_orphans(api_pubkeys: set[str]) -> list[str]:
    """
    Use getProgramAccounts to find offer PDAs on-chain that the API doesn't
    list (underfunded / orphaned accounts). Returns pubkeys not in api_pubkeys.
    """
    payload = {
        "jsonrpc": "2.0", "id": 1,
        "method": "getProgramAccounts",
        "params": [
            OFFERBOOK_PROGRAM_ID,
            {
                "encoding": "base64",
                "filters": [
                    # Offerbook offer accounts store the creator pubkey at offset 8
                    # (after the 8-byte Anchor discriminator).
                    {"memcmp": {"offset": 8, "bytes": WALLET_PUBKEY}},
                ],
            },
        ],
    }
    try:
        resp = requests.post(SOLANA_RPC, json=payload, timeout=30)
        resp.raise_for_status()
        accounts = resp.json().get("result", [])
    except Exception as exc:
        log.warning("On-chain scan failed: %s", exc)
        return []

    orphans = [
        acct["pubkey"]
        for acct in accounts
        if acct["pubkey"] not in api_pubkeys
    ]
    if orphans:
        log.info("Found %d on-chain orphan offer(s) not in API:", len(orphans))
        for pk in orphans:
            log.info("  %s", pk)
    return orphans

# ---------------------------------------------------------------------------
# Sign + submit
# ---------------------------------------------------------------------------

def _sign_and_send(tx_b64: str) -> str:
    if SIGNING_MODE == "ledger":
        from ledger_signer import LedgerError

        signer = _common.get_ledger_signer(LEDGER_PATH)
        log.info("  Awaiting approval on Ledger device …")
        try:
            signed_b64 = signer.sign_transaction(tx_b64, expected_signer=WALLET_PUBKEY)
        except LedgerError as exc:
            raise RuntimeError(str(exc)) from exc
    else:
        from solders.transaction import VersionedTransaction  # type: ignore
        keypair = _get_keypair()
        raw_tx = base64.b64decode(tx_b64)
        tx = VersionedTransaction.from_bytes(raw_tx)
        signed_tx = VersionedTransaction(tx.message, [keypair])
        signed_b64 = base64.b64encode(bytes(signed_tx)).decode()

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "sendTransaction",
        "params": [signed_b64, {"encoding": "base64", "skipPreflight": False}],
    }
    resp = requests.post(SOLANA_RPC, json=payload, timeout=30)
    resp.raise_for_status()
    result = resp.json()
    if "error" in result:
        raise RuntimeError(f"RPC error: {result['error']}")
    return result["result"]

# ---------------------------------------------------------------------------
# Cancel batch
# ---------------------------------------------------------------------------

# The builder API names the specific offer in its error, e.g. "Offer <pubkey>
# does not exist anymore" — used to drop just that one and re-batch the rest
# instead of falling back to fully-individual retries for the whole batch.
_MISSING_OFFER_RE = re.compile(r"Offer\s+([1-9A-HJ-NP-Za-km-z]{32,44})\s+does not exist")


def _extract_missing_offer(exc: Exception) -> str | None:
    m = _MISSING_OFFER_RE.search(str(exc))
    return m.group(1) if m else None


def cancel_batch(pubkeys: list[str], withdraw_mode: str) -> None:
    payload: dict = {"signer": WALLET_PUBKEY, "withdraw": withdraw_mode}
    if len(pubkeys) == 1:
        payload["offer"] = pubkeys[0]
    else:
        payload["offers"] = pubkeys

    if DRY_RUN:
        log.info("[DRY RUN] Would cancel %d offer(s): %s", len(pubkeys), pubkeys)
        return

    data = _post_tx("/cancel-offer", payload)

    txs: list[str] = []
    if data.get("transactions"):
        txs = data["transactions"]
    elif data.get("transaction"):
        txs = [data["transaction"]]
    elif data.get("tx"):
        txs = [data["tx"]]
    else:
        raise ValueError(f"Unexpected cancel-offer response: {data}")

    for tx_b64 in txs:
        sig = _sign_and_send(tx_b64)
        log.info("Cancel tx submitted — sig: %s", sig)
        time.sleep(0.3)
    log.info("Cancelled batch of %d offer(s)", len(pubkeys))

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    global SIGNING_MODE, WALLET_PUBKEY, LEDGER_PATH

    parser = argparse.ArgumentParser(description="Cancel Offerbook lending offers by strategy")
    parser.add_argument(
        "--days",
        choices=["1", "3", "7", "15", "all", "expired"],
        default=None,
        help="Strategy to cancel (1, 3, 7, 15, all, or expired — offers past their expiredAt, "
             "any duration). Omit to be prompted interactively.",
    )
    parser.add_argument(
        "--withdraw",
        action="store_true",
        help="Withdraw funds back to wallet after cancellation (default: leave in escrow)",
    )
    parser.add_argument(
        "--ledger-path",
        default=None,
        help="Ledger derivation path to cancel offers on (e.g. \"44'/501'/1'\"). "
             "Omit to be prompted interactively (Ledger mode only).",
    )
    collateral_group = parser.add_mutually_exclusive_group()
    collateral_group.add_argument(
        "--collateral",
        default=None,
        help="Only cancel offers on this collateral (symbol e.g. USELESS, or raw mint address).",
    )
    collateral_group.add_argument(
        "--exclude-collateral",
        default=None,
        help="Cancel all matching offers EXCEPT those on this collateral (symbol or raw mint address).",
    )
    _common.add_signing_args(parser)
    args = parser.parse_args()

    SIGNING_MODE = _common.resolve_signing_mode(args.signing_mode, SIGNING_MODE)

    if SIGNING_MODE == "private_key":
        if not WALLET_PUBKEY:
            log.error("OFFERBOOK_WALLET is not set")
            sys.exit(1)
        if not DRY_RUN and not PRIVATE_KEY_B58:
            log.error("OFFERBOOK_PRIVATE_KEY is not set (required for live private-key mode)")
            sys.exit(1)
    else:
        LEDGER_PATH = args.ledger_path or prompt_ledger_path()
        resolve_signer_wallet()  # queries the Ledger device, sets WALLET_PUBKEY

    confirm_signing_mode(skip_prompt=args.yes)

    # Determine strategy (+ possibly collateral filter, if "only"/"except"
    # was picked right in that same interactive menu). --days on the CLI
    # stays fully non-interactive here — respects --collateral/
    # --exclude-collateral exactly as given (including "neither" = no
    # filter), same as before this feature, so scripted/cron usage never
    # gets an unexpected prompt.
    if args.days:
        strategy_key = args.days
        collateral_tok, exclude_collateral_tok = args.collateral, args.exclude_collateral
    else:
        strategy_key, collateral_tok, exclude_collateral_tok = prompt_strategy()
        if collateral_tok is None and exclude_collateral_tok is None:
            # Plain duration picked ("1"/"3"/"7"/"15"/"all"/"expired"), not
            # "only"/"except" — offer the optional secondary prompt so a
            # duration + collateral combo is still reachable interactively
            # (e.g. "7-day offers, but only USELESS"). "No filter" is the
            # easy default there, just press enter.
            collateral_tok, exclude_collateral_tok = prompt_collateral_filter()

    is_expired_mode = strategy_key == "expired"
    duration_filter = None if is_expired_mode else STRATEGIES[strategy_key]
    withdraw_mode   = "offerAmount" if args.withdraw else "none"
    collateral_filter_mint = resolve_collateral_token(collateral_tok) if collateral_tok else None
    exclude_collateral_mint = resolve_collateral_token(exclude_collateral_tok) if exclude_collateral_tok else None
    collateral_filter_active = collateral_filter_mint is not None or exclude_collateral_mint is not None

    log.info("Strategy : %s", STRATEGY_LABELS[strategy_key])
    if collateral_filter_mint:
        log.info("Collateral : ONLY %s (%s)", collateral_tok, collateral_filter_mint)
    elif exclude_collateral_mint:
        log.info("Collateral : everything EXCEPT %s (%s)", exclude_collateral_tok, exclude_collateral_mint)
    log.info("Withdraw : %s", withdraw_mode)
    log.info("Dry run  : %s", DRY_RUN)
    log.info("Fetching open offers for %s …", WALLET_PUBKEY)

    offers = fetch_my_offers(duration_filter, expired_only=is_expired_mode)

    if collateral_filter_active:
        before = len(offers)

        def _offer_collateral_mint(o: dict) -> str:
            return o.get("collateralMint") or _common._mint_from_asset(o.get("collateral", {}))

        if collateral_filter_mint:
            offers = [o for o in offers if _offer_collateral_mint(o) == collateral_filter_mint]
        else:
            offers = [o for o in offers if _offer_collateral_mint(o) != exclude_collateral_mint]
        log.info("Filtered to %d offer(s) by collateral  (%d before collateral filter)", len(offers), before)

    pubkeys = [o["pubkey"] for o in offers if o.get("pubkey")]

    # Also scan on-chain for underfunded/orphaned PDAs that the API won't list.
    # These arise when a strategy run crashes or when USDC balance drops below
    # the offer's minimum — the account stays on-chain but the API hides it.
    # When cancelling all strategies we always scan; for a specific strategy we
    # still scan (the orphan count is small and cancelling extras is harmless).
    api_pubkey_set = set(pubkeys)
    orphans = fetch_onchain_orphans(api_pubkey_set)
    if orphans:
        if is_expired_mode:
            # Can't tell whether an orphan is actually expired without
            # decoding its account data (no expiredAt available here) — so
            # unlike "all"/a specific duration, never assume these belong
            # in an expired-only cancel; skip them rather than risk
            # cancelling a still-live offer the user didn't ask to touch.
            log.info(
                "Skipping %d on-chain orphan(s) — can't verify expiry without decoding account "
                "data; run with --days all to clean those up too",
                len(orphans),
            )
        elif collateral_filter_active:
            # Same reasoning — an orphan's collateral mint isn't decoded here
            # either, so there's no safe way to know whether it belongs in
            # (or must be spared from) a collateral-filtered cancel.
            log.info(
                "Skipping %d on-chain orphan(s) — can't verify collateral without decoding "
                "account data; run without --collateral/--exclude-collateral to clean those up too",
                len(orphans),
            )
        elif duration_filter is None or not pubkeys:
            # For orphans we can't filter by duration (account data not decoded), so we
            # include them when --days all is selected or when there are no API offers
            # (meaning everything is orphaned and belongs to us).
            pubkeys.extend(orphans)
            log.info("Added %d orphan(s) to cancel list", len(orphans))
        else:
            log.info(
                "Skipping %d orphan(s) — run with --days all to cancel them too",
                len(orphans),
            )

    if not pubkeys:
        log.info("No matching offers found — nothing to cancel.")
        return

    log.info("Found %d offer(s) to cancel", len(pubkeys))

    cancelled = 0
    errors    = 0
    for i in range(0, len(pubkeys), BATCH_SIZE):
        batch = pubkeys[i : i + BATCH_SIZE]
        while batch:
            try:
                cancel_batch(batch, withdraw_mode)
                cancelled += len(batch)
                break
            except Exception as exc:
                bad_pk = _extract_missing_offer(exc)
                if bad_pk and bad_pk in batch:
                    # The API told us exactly which offer is gone — drop just that one
                    # and re-batch the rest, instead of falling back to fully-individual
                    # retries (and Ledger prompts) for the whole batch.
                    log.warning(
                        "Skipping %s — no longer exists or already cancelled (retrying remaining %d in batch)",
                        bad_pk, len(batch) - 1,
                    )
                    batch = [pk for pk in batch if pk != bad_pk]
                    errors += 1
                    continue
                if len(batch) == 1:
                    log.warning("Skipping offer %s — no longer exists or already cancelled: %s", batch[0], exc)
                    errors += 1
                    break
                log.warning("Batch of %d failed (%s) — retrying individually …", len(batch), exc)
                for pk in batch:
                    try:
                        cancel_batch([pk], withdraw_mode)
                        cancelled += 1
                    except Exception as inner:
                        log.warning("Skipping %s — no longer exists or already cancelled: %s", pk, inner)
                        errors += 1
                break

    log.info("Done.  Cancelled=%d  Errors=%d", cancelled, errors)


if __name__ == "__main__":
    main()
