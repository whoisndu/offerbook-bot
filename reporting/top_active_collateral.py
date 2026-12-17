"""
Offerbook Top Active Collateral
==================================
Platform-wide, right now: which collateral TOKENS/NFT collections have the
most loan size currently outstanding against them — every lender, not just
our own wallets. Ranked by total USD principal outstanding per collateral
category (not loan count), since the question here is "where's the money
actually out right now", not "which collateral gets borrowed against most
often" (see top_defaulted_collateral.py for the same ranking over defaults
instead of live loans).

Loan size = metadata.startPrincipalAmountUsd (the platform's own USD
pricing at origination), same convention every other script in this repo
uses (address_snapshot.py, pnl_leaderboard.py, portfolio_health.py, etc.) —
keeps this comparable across principal mints without a separate price
lookup.

Collateral isn't only fungible tokens — Offerbook also accepts NFT
collateral (classic/programmable/core). A fungible token's category is its
mint; an NFT's category is its COLLECTION (collateralCollectionId), not its
individual mint — grouping 50 different NFTs from the same collection
separately would bury the real exposure under one-off rows that are each
individually tiny. NFTs with no collection id (ungrouped/standalone) fall
back to their own asset id as a one-off category.

For each category, prints the top N borrowers by their own total loan size
within that category — "who's actually driving this number", since a $2M
category total could be one whale carrying all of it or 200 retail
borrowers spread thin, and that changes how exposed the book is to any
single default.

Also prints the plain comma-separated symbol list on its own line after the
table, same convention as top_defaulted_collateral.py — for scripting/
paste-elsewhere use (symbols only there, no kind/$ labels, so the list
stays a clean paste target).

Read-only: never signs or submits anything.

Usage:
  python top_active_collateral.py                # top 20 categories, top 3 borrowers each
  python top_active_collateral.py --top 50
  python top_active_collateral.py --borrowers 5   # top 5 borrowers per category instead of 3
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import defaultdict

import requests
from dotenv import load_dotenv

load_dotenv()

# Shared modules live in ../lib — see README's repo-layout note.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))

import offerbook_common as _common

API_BASE = os.getenv("OFFERBOOK_API_BASE", "https://api.offerbook.jup.ag/api/v1")
SOLANA_RPC = os.getenv("SOLANA_RPC", "https://api.mainnet-beta.solana.com")
PAGE_SIZE = 100

JUPITER_TOKEN_SEARCH_API = "https://api.jup.ag/tokens/v2/search"
JUPITER_SEARCH_BATCH_SIZE = 50
DAS_BATCH_SIZE = 50  # getAssetBatch technically allows up to 1000, but kept small/consistent with Jupiter's batching

TOP_DEFAULT = 20
BORROWERS_DEFAULT = 3

KNOWN_SYMBOLS = _common.KNOWN_SYMBOLS
_RESOLVED_SYMBOLS: dict[str, str] = {}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("top_active_collateral")

SESSION = requests.Session()


def _fetch_all_pages(endpoint: str, params: dict | None = None) -> list[dict]:
    return _common.fetch_all_pages(SESSION, API_BASE, endpoint, params, PAGE_SIZE, sleep_secs=0.1)


def fetch_active_loans() -> list[dict]:
    return _fetch_all_pages("/loans/status/active")


def resolve_nft_symbols(ids: list[str]) -> None:
    """Fallback for whatever Jupiter's (fungible-token-focused) search
    couldn't resolve. `ids` are DAS asset ids — either an individual NFT's
    mint (no-collection fallback case) or an NFT COLLECTION's own id (the
    common case here, since collections are themselves assets on Metaplex
    Core/pNFT and DAS's getAssetBatch resolves them the same way as any
    other asset). Falls back to a truncated name if symbol is missing/empty,
    since collections often reuse one generic symbol where the name is
    what's actually distinguishing (confirmed live: a card-collecting
    platform's collection has symbol "" but name "Phygitals")."""
    for i in range(0, len(ids), DAS_BATCH_SIZE):
        chunk = ids[i : i + DAS_BATCH_SIZE]
        try:
            resp = SESSION.post(
                SOLANA_RPC,
                json={"jsonrpc": "2.0", "id": 1, "method": "getAssetBatch", "params": {"ids": chunk}},
                timeout=15,
            )
            resp.raise_for_status()
            for asset in resp.json().get("result") or []:
                if not asset:
                    continue
                asset_id = asset.get("id")
                meta = (asset.get("content") or {}).get("metadata") or {}
                symbol = meta.get("symbol")
                name = meta.get("name")
                label = symbol or (name[:14] if name else None)
                if asset_id and label:
                    _RESOLVED_SYMBOLS[asset_id] = label
        except Exception as exc:
            log.warning("DAS NFT metadata lookup failed for a batch: %s", exc)


def resolve_collateral_symbols(categories: dict[str, bool]) -> None:
    """Look up real labels for every category not already in KNOWN_SYMBOLS —
    `categories` maps category key -> is_nft. Fungible mints go through
    Jupiter's token search (indexes far more than Offerbook's own registry);
    NFT collection/asset ids go through resolve_nft_symbols (Jupiter has no
    concept of NFTs)."""
    token_keys = sorted(k for k, is_nft in categories.items() if not is_nft and k not in KNOWN_SYMBOLS and k not in _RESOLVED_SYMBOLS)
    nft_keys = sorted(k for k, is_nft in categories.items() if is_nft and k not in _RESOLVED_SYMBOLS)

    for i in range(0, len(token_keys), JUPITER_SEARCH_BATCH_SIZE):
        chunk = token_keys[i : i + JUPITER_SEARCH_BATCH_SIZE]
        try:
            resp = SESSION.get(JUPITER_TOKEN_SEARCH_API, params={"query": ",".join(chunk)}, timeout=15)
            resp.raise_for_status()
            for t in resp.json():
                mint, symbol = t.get("id"), t.get("symbol")
                if mint and symbol:
                    _RESOLVED_SYMBOLS[mint] = symbol
        except Exception as exc:
            log.warning("Jupiter token symbol lookup failed for a batch: %s", exc)

    still_unresolved_tokens = [k for k in token_keys if k not in _RESOLVED_SYMBOLS]
    # NFT category keys are DAS asset ids directly (collection id with the
    # "collection:" prefix already stripped at group-key time below).
    resolve_nft_symbols(still_unresolved_tokens + nft_keys)


def symbol_for(key: str, is_nft: bool) -> str:
    if not is_nft and key in KNOWN_SYMBOLS:
        return KNOWN_SYMBOLS[key]
    if key in _RESOLVED_SYMBOLS:
        return _RESOLVED_SYMBOLS[key]
    return key[:6] + "…" if key else "?"


def category_key(loan: dict) -> tuple[str, bool]:
    """(key, is_nft) for a loan's collateral. Fungible tokens are keyed by
    mint. NFTs are keyed by their collection id (collateralCollectionId,
    format "collection:<pubkey>" — prefix stripped so it's a plain DAS asset
    id) so every NFT from the same collection lands in one category instead
    of one row each; an NFT with no collection id falls back to its own
    asset id as a standalone one-off category."""
    collateral = loan.get("collateral") or {}
    is_nft = collateral.get("kind") != "token"
    if not is_nft:
        mint = loan.get("collateralMint") or _common._mint_from_asset(collateral)
        return mint, False

    collection_id = loan.get("collateralCollectionId") or ""
    if collection_id.startswith("collection:"):
        return collection_id[len("collection:"):], True
    return collateral.get("asset", ""), True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--top", type=int, default=TOP_DEFAULT, help=f"How many collateral categories to show (default {TOP_DEFAULT}).")
    parser.add_argument("--borrowers", type=int, default=BORROWERS_DEFAULT, help=f"How many top borrowers to show per category (default {BORROWERS_DEFAULT}).")
    args = parser.parse_args()

    log.info("Fetching active loans platform-wide…")
    loans = fetch_active_loans()
    log.info("  → %d active loan(s)", len(loans))

    total_usd: defaultdict[str, float] = defaultdict(float)
    counts: defaultdict[str, int] = defaultdict(int)
    is_nft_for: dict[str, bool] = {}
    borrower_usd: defaultdict[str, defaultdict[str, float]] = defaultdict(lambda: defaultdict(float))

    for l in loans:
        key, is_nft = category_key(l)
        if not key:
            continue
        principal_usd = (l.get("metadata") or {}).get("startPrincipalAmountUsd") or 0.0
        total_usd[key] += principal_usd
        counts[key] += 1
        is_nft_for[key] = is_nft
        borrower_usd[key][l.get("borrower", "")] += principal_usd

    resolve_collateral_symbols(is_nft_for)

    ranked = sorted(total_usd.items(), key=lambda kv: -kv[1])[: args.top]

    log.info("")
    log.info("Top %d active collateral (by total loan size):", len(ranked))
    col = "{:<16}{:<7}{:>16}{:>8}"
    log.info(col.format("collat", "kind", "loan size $", "loans"))
    for key, usd in ranked:
        is_nft = is_nft_for[key]
        kind = "NFT" if is_nft else "TOKEN"
        log.info(col.format(symbol_for(key, is_nft), kind, f"${usd:,.2f}", counts[key]))

        top_borrowers = sorted(borrower_usd[key].items(), key=lambda kv: -kv[1])[: args.borrowers]
        for borrower, b_usd in top_borrowers:
            share_pct = b_usd / usd * 100 if usd else 0.0
            log.info("    %-44s $%-14s (%.1f%%)", borrower, f"{b_usd:,.2f}", share_pct)

    log.info("")
    log.info(", ".join(symbol_for(key, is_nft_for[key]) for key, _ in ranked))


if __name__ == "__main__":
    main()
