#!/usr/bin/env python3
"""
928818.py — Simple Polymarket trading bot (TEST / SCAFFOLD ONLY)
================================================================

A minimal, self-contained example bot for the Polymarket CLOB
(Central Limit Order Book) API. It is meant for **learning and testing**:
by default it runs in DRY-RUN mode and will NOT place real orders.

What it shows:
  * Loading configuration + the wallet private key from a `.env` file.
  * Connecting / authenticating against the Polymarket CLOB client.
  * Fetching markets and order books.
  * Analysing an order book (best bid/ask, midpoint, spread).
  * A tiny example strategy (passive limit buy below the midpoint).
  * A main loop with logging, position tracking and graceful shutdown.

IMPORTANT SAFETY NOTES
----------------------
  * NEVER commit your real `.env` / private key to version control.
  * Keep DRY_RUN=true until you fully understand the code.
  * This file is a teaching scaffold; it is intentionally conservative
    and many calls are wrapped so it degrades gracefully if the real
    `py-clob-client` package is not installed.

Install (optional, only needed for live mode):
    pip install py-clob-client python-dotenv

Run:
    python 928818.py --help
    python 928818.py status
    python 928818.py run --max-iterations 3
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional

# --------------------------------------------------------------------------- #
# Optional third-party imports.
#
# We import these lazily / defensively so the file can be read, imported and
# partially run even on a machine that does not have the real dependencies
# installed. That is what makes this a safe "test" scaffold.
# --------------------------------------------------------------------------- #
try:
    from dotenv import load_dotenv  # type: ignore

    _HAS_DOTENV = True
except Exception:  # pragma: no cover - dotenv is optional
    _HAS_DOTENV = False

    def load_dotenv(*_args: Any, **_kwargs: Any) -> bool:
        """Fallback no-op when python-dotenv is not installed."""
        return False


try:
    # The official Polymarket CLOB python client.
    from py_clob_client.client import ClobClient  # type: ignore
    from py_clob_client.clob_types import (  # type: ignore
        ApiCreds,
        OrderArgs,
        OrderType,
    )
    from py_clob_client.order_builder.constants import BUY, SELL  # type: ignore

    _HAS_CLOB = True
except Exception:  # pragma: no cover - clob client is optional
    _HAS_CLOB = False
    # Provide light-weight stand-ins so the rest of the module imports cleanly.
    ClobClient = None  # type: ignore
    ApiCreds = None  # type: ignore
    OrderArgs = None  # type: ignore
    OrderType = None  # type: ignore
    BUY, SELL = "BUY", "SELL"  # type: ignore


# Polygon main-net chain id — Polymarket settles on Polygon.
POLYGON_CHAIN_ID = 137
DEFAULT_HOST = "https://clob.polymarket.com"

LOG = logging.getLogger("polybot")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass
class BotConfig:
    """All tunable settings for the bot, mostly sourced from the environment."""

    # --- credentials -----------------------------------------------------
    private_key: str = ""           # POLYMARKET_PRIVATE_KEY (wallet key)
    api_key: str = ""               # CLOB_API_KEY (optional, can be derived)
    api_secret: str = ""            # CLOB_API_SECRET
    api_passphrase: str = ""        # CLOB_API_PASSPHRASE

    # --- connection ------------------------------------------------------
    host: str = DEFAULT_HOST        # CLOB_HOST
    chain_id: int = POLYGON_CHAIN_ID

    # --- behaviour -------------------------------------------------------
    dry_run: bool = True            # DRY_RUN — never place real orders
    poll_interval: float = 15.0     # seconds between loop iterations
    max_iterations: int = 0         # 0 == run forever

    # --- strategy parameters --------------------------------------------
    target_market: str = ""         # MARKET_TOKEN_ID to trade
    order_size: Decimal = Decimal("5")     # number of shares per order
    max_position: Decimal = Decimal("50")  # cap on shares we will hold
    buy_discount: Decimal = Decimal("0.02")  # bid this far below midpoint
    min_spread: Decimal = Decimal("0.01")    # skip if spread too tight

    # Keep an eye on any extra raw values without crashing.
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def has_credentials(self) -> bool:
        return bool(self.private_key)

    def masked_key(self) -> str:
        """Return a masked version of the private key for safe logging."""
        if not self.private_key:
            return "<missing>"
        key = self.private_key
        if len(key) <= 10:
            return "*" * len(key)
        return f"{key[:6]}…{key[-4:]}"


def _as_decimal(raw: Optional[str], fallback: Decimal) -> Decimal:
    """Parse a Decimal from an env string, falling back on error."""
    if raw is None or raw == "":
        return fallback
    try:
        return Decimal(str(raw))
    except (InvalidOperation, ValueError):
        LOG.warning("Could not parse decimal %r; using default %s", raw, fallback)
        return fallback


def _as_bool(raw: Optional[str], fallback: bool) -> bool:
    if raw is None:
        return fallback
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_float(raw: Optional[str], fallback: float) -> float:
    try:
        return float(raw) if raw not in (None, "") else fallback
    except (TypeError, ValueError):
        return fallback


def _as_int(raw: Optional[str], fallback: int) -> int:
    try:
        return int(raw) if raw not in (None, "") else fallback
    except (TypeError, ValueError):
        return fallback


def load_config(env_file: Optional[str] = ".env") -> BotConfig:
    """
    Build a :class:`BotConfig` from environment variables.

    The private key is read from ``POLYMARKET_PRIVATE_KEY`` (your wallet's
    key). It is never printed in full — only a masked version is ever logged.
    """
    if env_file and os.path.exists(env_file):
        load_dotenv(env_file)
        LOG.debug("Loaded environment file: %s", env_file)
    elif _HAS_DOTENV:
        # Still let dotenv search default locations.
        load_dotenv()

    cfg = BotConfig(
        private_key=os.getenv("POLYMARKET_PRIVATE_KEY", "").strip(),
        api_key=os.getenv("CLOB_API_KEY", "").strip(),
        api_secret=os.getenv("CLOB_API_SECRET", "").strip(),
        api_passphrase=os.getenv("CLOB_API_PASSPHRASE", "").strip(),
        host=os.getenv("CLOB_HOST", DEFAULT_HOST).strip(),
        chain_id=_as_int(os.getenv("CHAIN_ID"), POLYGON_CHAIN_ID),
        dry_run=_as_bool(os.getenv("DRY_RUN"), True),
        poll_interval=_as_float(os.getenv("POLL_INTERVAL"), 15.0),
        max_iterations=_as_int(os.getenv("MAX_ITERATIONS"), 0),
        target_market=os.getenv("MARKET_TOKEN_ID", "").strip(),
        order_size=_as_decimal(os.getenv("ORDER_SIZE"), Decimal("5")),
        max_position=_as_decimal(os.getenv("MAX_POSITION"), Decimal("50")),
        buy_discount=_as_decimal(os.getenv("BUY_DISCOUNT"), Decimal("0.02")),
        min_spread=_as_decimal(os.getenv("MIN_SPREAD"), Decimal("0.01")),
    )
    return cfg


# --------------------------------------------------------------------------- #
# Order book helpers
# --------------------------------------------------------------------------- #
@dataclass
class BookSnapshot:
    """A simplified view over a CLOB order book."""

    token_id: str
    best_bid: Optional[Decimal] = None
    best_ask: Optional[Decimal] = None
    bid_size: Decimal = Decimal("0")
    ask_size: Decimal = Decimal("0")
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def midpoint(self) -> Optional[Decimal]:
        if self.best_bid is None or self.best_ask is None:
            return None
        return (self.best_bid + self.best_ask) / Decimal("2")

    @property
    def spread(self) -> Optional[Decimal]:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    def describe(self) -> str:
        mid = self.midpoint
        spr = self.spread
        return (
            f"book[{self.token_id[:10]}…] "
            f"bid={self.best_bid} (x{self.bid_size}) "
            f"ask={self.best_ask} (x{self.ask_size}) "
            f"mid={mid} spread={spr}"
        )


def parse_book(token_id: str, raw_book: Any) -> BookSnapshot:
    """
    Convert whatever the client returns into a :class:`BookSnapshot`.

    The real client returns an object/dict with ``bids`` and ``asks`` lists,
    each entry having ``price`` and ``size``. Bids are sorted descending,
    asks ascending — but we defensively compute the best levels ourselves.
    """
    snap = BookSnapshot(token_id=token_id)

    def _levels(obj: Any, name: str) -> List[Dict[str, Any]]:
        if obj is None:
            return []
        if isinstance(obj, dict):
            data = obj.get(name, [])
        else:
            data = getattr(obj, name, [])
        out: List[Dict[str, Any]] = []
        for lvl in data or []:
            if isinstance(lvl, dict):
                out.append(lvl)
            else:
                out.append(
                    {
                        "price": getattr(lvl, "price", None),
                        "size": getattr(lvl, "size", None),
                    }
                )
        return out

    bids = _levels(raw_book, "bids")
    asks = _levels(raw_book, "asks")

    def _to_dec(value: Any) -> Optional[Decimal]:
        if value is None:
            return None
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None

    # Best bid = highest price; best ask = lowest price.
    best_bid: Optional[Decimal] = None
    best_bid_size = Decimal("0")
    for lvl in bids:
        price = _to_dec(lvl.get("price"))
        if price is None:
            continue
        if best_bid is None or price > best_bid:
            best_bid = price
            best_bid_size = _to_dec(lvl.get("size")) or Decimal("0")

    best_ask: Optional[Decimal] = None
    best_ask_size = Decimal("0")
    for lvl in asks:
        price = _to_dec(lvl.get("price"))
        if price is None:
            continue
        if best_ask is None or price < best_ask:
            best_ask = price
            best_ask_size = _to_dec(lvl.get("size")) or Decimal("0")

    snap.best_bid = best_bid
    snap.best_ask = best_ask
    snap.bid_size = best_bid_size
    snap.ask_size = best_ask_size
    return snap


# --------------------------------------------------------------------------- #
# Client wrapper
# --------------------------------------------------------------------------- #
class PolymarketBot:
    """
    Thin wrapper around the Polymarket CLOB client.

    Every network-touching method is guarded so that, when the real client is
    unavailable OR when ``dry_run`` is enabled, the bot logs what it *would*
    have done instead of doing it. That is what makes this safe to "just test".
    """

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.client: Optional[Any] = None
        self.position = Decimal("0")          # net shares currently held
        self.realised_pnl = Decimal("0")      # purely illustrative
        self.open_orders: List[Dict[str, Any]] = []
        self._iteration = 0

    # -- connection -------------------------------------------------------
    def connect(self) -> bool:
        """
        Initialise and authenticate the CLOB client.

        Returns True when a *live* client was created, False when running in
        offline / scaffold mode (missing deps, missing key, or dry-run with no
        key supplied).
        """
        if not _HAS_CLOB:
            LOG.warning(
                "py-clob-client is not installed — running in OFFLINE scaffold "
                "mode. Install it with `pip install py-clob-client` for live use."
            )
            return False

        if not self.config.has_credentials:
            LOG.warning(
                "No POLYMARKET_PRIVATE_KEY found in environment — staying in "
                "OFFLINE mode. Add it to your .env to connect."
            )
            return False

        try:
            LOG.info(
                "Creating CLOB client host=%s chain_id=%s key=%s",
                self.config.host,
                self.config.chain_id,
                self.config.masked_key(),
            )
            client = ClobClient(
                self.config.host,
                key=self.config.private_key,
                chain_id=self.config.chain_id,
            )

            # If explicit API creds were provided use them; otherwise derive.
            creds = self._resolve_api_creds(client)
            if creds is not None:
                client.set_api_creds(creds)

            self.client = client
            LOG.info("CLOB client ready.")
            return True
        except Exception as exc:  # pragma: no cover - network/credential errors
            LOG.error("Failed to initialise CLOB client: %s", exc)
            self.client = None
            return False

    def _resolve_api_creds(self, client: Any) -> Optional[Any]:
        """Use provided API creds, or ask the client to derive them."""
        cfg = self.config
        if cfg.api_key and cfg.api_secret and cfg.api_passphrase:
            LOG.info("Using API credentials from environment.")
            return ApiCreds(
                api_key=cfg.api_key,
                api_secret=cfg.api_secret,
                api_passphrase=cfg.api_passphrase,
            )
        try:
            LOG.info("Deriving API credentials from wallet key…")
            return client.create_or_derive_api_creds()
        except Exception as exc:  # pragma: no cover
            LOG.warning("Could not derive API creds: %s", exc)
            return None

    @property
    def is_live(self) -> bool:
        return self.client is not None and not self.config.dry_run

    # -- market data ------------------------------------------------------
    def list_markets(self, limit: int = 5) -> List[Dict[str, Any]]:
        """Fetch a handful of markets (best-effort)."""
        if self.client is None:
            LOG.info("[offline] would fetch markets here.")
            return _sample_markets(limit)
        try:
            resp = self.client.get_markets()
            markets = resp.get("data", resp) if isinstance(resp, dict) else resp
            markets = list(markets)[:limit]
            LOG.info("Fetched %d markets.", len(markets))
            return markets
        except Exception as exc:  # pragma: no cover
            LOG.error("get_markets failed: %s", exc)
            return []

    def fetch_book(self, token_id: str) -> Optional[BookSnapshot]:
        """Fetch and parse the order book for a token id."""
        if not token_id:
            LOG.error("fetch_book called with empty token_id.")
            return None
        if self.client is None:
            LOG.info("[offline] returning a synthetic order book for testing.")
            return _sample_book(token_id)
        try:
            raw = self.client.get_order_book(token_id)
            snap = parse_book(token_id, raw)
            LOG.debug("Parsed %s", snap.describe())
            return snap
        except Exception as exc:  # pragma: no cover
            LOG.error("get_order_book failed for %s: %s", token_id, exc)
            return None

    # -- trading ----------------------------------------------------------
    def place_limit_order(
        self,
        token_id: str,
        side: str,
        price: Decimal,
        size: Decimal,
    ) -> Optional[Dict[str, Any]]:
        """
        Place (or simulate) a single limit order.

        In dry-run / offline mode this only logs the intended order and records
        it locally so the rest of the loop behaves realistically.
        """
        price = _clamp_price(price)
        order = {
            "token_id": token_id,
            "side": side,
            "price": str(price),
            "size": str(size),
            "ts": datetime.now(timezone.utc).isoformat(),
        }

        if not self.is_live:
            LOG.info(
                "[DRY-RUN] %s %s @ %s on token %s…%s",
                side,
                size,
                price,
                token_id[:10],
                token_id[-4:],
            )
            self.open_orders.append({**order, "id": f"dry-{len(self.open_orders)+1}"})
            self._apply_fill(side, price, size)  # pretend it filled
            return order

        try:
            args = OrderArgs(
                price=float(price),
                size=float(size),
                side=BUY if side == BUY else SELL,
                token_id=token_id,
            )
            signed = self.client.create_order(args)
            resp = self.client.post_order(signed, OrderType.GTC)
            LOG.info("Placed order: %s", resp)
            if isinstance(resp, dict):
                self.open_orders.append({**order, "id": resp.get("orderID", "?")})
            return resp
        except Exception as exc:  # pragma: no cover
            LOG.error("Failed to place order: %s", exc)
            return None

    def cancel_all(self) -> None:
        """Cancel every open order we know about."""
        if not self.open_orders:
            LOG.info("No open orders to cancel.")
            return
        if not self.is_live:
            LOG.info("[DRY-RUN] cancelling %d simulated orders.", len(self.open_orders))
            self.open_orders.clear()
            return
        try:
            self.client.cancel_all()
            LOG.info("Cancelled all open orders.")
            self.open_orders.clear()
        except Exception as exc:  # pragma: no cover
            LOG.error("cancel_all failed: %s", exc)

    def _apply_fill(self, side: str, price: Decimal, size: Decimal) -> None:
        """Update local position/pnl as if an order filled (simulation only)."""
        if side == BUY:
            self.position += size
            self.realised_pnl -= price * size
        else:
            self.position -= size
            self.realised_pnl += price * size

    # -- strategy ---------------------------------------------------------
    def decide(self, book: BookSnapshot) -> Optional[Dict[str, Any]]:
        """
        A deliberately tiny example strategy.

        Rule: if the spread is wide enough and we are under our position cap,
        place a passive BUY limit a little below the midpoint. This is NOT
        financial advice — it is just enough logic to exercise the plumbing.
        """
        cfg = self.config
        mid = book.midpoint
        spread = book.spread

        if mid is None or spread is None:
            LOG.info("Order book is one-sided; skipping this iteration.")
            return None

        if spread < cfg.min_spread:
            LOG.info(
                "Spread %.4f below minimum %.4f; skipping.",
                float(spread),
                float(cfg.min_spread),
            )
            return None

        if self.position >= cfg.max_position:
            LOG.info(
                "Position %s at/over cap %s; not buying more.",
                self.position,
                cfg.max_position,
            )
            return None

        target_price = _clamp_price(mid - cfg.buy_discount)
        LOG.info(
            "Signal: BUY %s @ %s (mid=%s, discount=%s)",
            cfg.order_size,
            target_price,
            mid,
            cfg.buy_discount,
        )
        return {
            "token_id": book.token_id,
            "side": BUY,
            "price": target_price,
            "size": cfg.order_size,
        }

    # -- main loop --------------------------------------------------------
    def run_once(self) -> None:
        """Execute a single decision iteration."""
        self._iteration += 1
        token = self.config.target_market or _DEFAULT_SAMPLE_TOKEN
        LOG.info("--- iteration %d (token=%s…) ---", self._iteration, token[:10])

        book = self.fetch_book(token)
        if book is None:
            LOG.warning("No order book available; nothing to do.")
            return

        LOG.info(book.describe())
        decision = self.decide(book)
        if decision:
            self.place_limit_order(**decision)

        LOG.info(
            "State: position=%s simulated_pnl=%s open_orders=%d",
            self.position,
            self.realised_pnl,
            len(self.open_orders),
        )

    def run(self) -> None:
        """Run the main polling loop until stopped or max iterations reached."""
        cfg = self.config
        LOG.info(
            "Starting bot loop (dry_run=%s, live=%s, interval=%ss, max_iter=%s)",
            cfg.dry_run,
            self.is_live,
            cfg.poll_interval,
            cfg.max_iterations or "∞",
        )
        stop = _install_signal_handlers()
        try:
            while not stop.is_set():
                start = time.monotonic()
                try:
                    self.run_once()
                except Exception as exc:  # pragma: no cover - keep loop alive
                    LOG.exception("Iteration failed: %s", exc)

                if cfg.max_iterations and self._iteration >= cfg.max_iterations:
                    LOG.info("Reached max iterations (%d); stopping.", cfg.max_iterations)
                    break

                elapsed = time.monotonic() - start
                sleep_for = max(0.0, cfg.poll_interval - elapsed)
                # Sleep in small slices so Ctrl-C is responsive.
                slept = 0.0
                while slept < sleep_for and not stop.is_set():
                    time.sleep(min(0.5, sleep_for - slept))
                    slept += 0.5
        finally:
            LOG.info("Shutting down — cancelling outstanding orders.")
            self.cancel_all()
            self.print_summary()

    def print_summary(self) -> None:
        LOG.info("=" * 52)
        LOG.info("Session summary")
        LOG.info("  iterations  : %d", self._iteration)
        LOG.info("  position    : %s shares", self.position)
        LOG.info("  sim. pnl    : %s", self.realised_pnl)
        LOG.info("  open orders : %d", len(self.open_orders))
        LOG.info("  mode        : %s", "LIVE" if self.is_live else "DRY-RUN/OFFLINE")
        LOG.info("=" * 52)


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #
_DEFAULT_SAMPLE_TOKEN = "0xSAMPLE_TOKEN_ID_FOR_OFFLINE_TESTING_000000000000"


def _clamp_price(price: Decimal) -> Decimal:
    """Polymarket prices live in the open interval (0, 1)."""
    low, high = Decimal("0.001"), Decimal("0.999")
    if price < low:
        return low
    if price > high:
        return high
    # Round to 3 decimals (tick size on many markets is 0.001).
    return price.quantize(Decimal("0.001"))


def _sample_markets(limit: int) -> List[Dict[str, Any]]:
    """Return fake markets so offline runs have something to show."""
    base = [
        {"question": "Will it rain tomorrow?", "token_id": _DEFAULT_SAMPLE_TOKEN},
        {"question": "Will BTC close above $100k this year?", "token_id": "0xBTC100K"},
        {"question": "Will the home team win?", "token_id": "0xHOMEWIN"},
        {"question": "Will turnout exceed 60%?", "token_id": "0xTURNOUT60"},
        {"question": "Will the film gross $1B?", "token_id": "0xFILM1B"},
    ]
    return base[:limit]


def _sample_book(token_id: str) -> BookSnapshot:
    """A deterministic synthetic book for offline testing."""
    snap = BookSnapshot(token_id=token_id)
    snap.best_bid = Decimal("0.480")
    snap.best_ask = Decimal("0.520")
    snap.bid_size = Decimal("120")
    snap.ask_size = Decimal("95")
    return snap


class _StopFlag:
    """A tiny event-like object so we avoid importing threading.Event noise."""

    def __init__(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set


def _install_signal_handlers() -> _StopFlag:
    """Translate SIGINT / SIGTERM into a stop flag for clean shutdown."""
    flag = _StopFlag()

    def _handler(signum: int, _frame: Any) -> None:
        LOG.info("Received signal %s — finishing current iteration…", signum)
        flag.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handler)
        except (ValueError, OSError):  # pragma: no cover - e.g. non-main thread
            pass
    return flag


def setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="928818.py",
        description="Simple Polymarket test bot (dry-run by default).",
    )
    parser.add_argument("--env-file", default=".env", help="Path to .env file.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Debug logging.")

    sub = parser.add_subparsers(dest="command")

    sub.add_parser("status", help="Show config + connection status and exit.")

    p_markets = sub.add_parser("markets", help="List a few markets and exit.")
    p_markets.add_argument("--limit", type=int, default=5)

    p_book = sub.add_parser("book", help="Print the order book for a token.")
    p_book.add_argument("token_id", nargs="?", default="", help="CLOB token id.")

    p_run = sub.add_parser("run", help="Run the trading loop.")
    p_run.add_argument("--max-iterations", type=int, default=None)
    p_run.add_argument("--interval", type=float, default=None)
    p_run.add_argument(
        "--live",
        action="store_true",
        help="Disable dry-run (DANGER: will attempt real orders).",
    )
    return parser


def cmd_status(bot: PolymarketBot) -> int:
    cfg = bot.config
    connected = bot.connect()
    print("Polymarket test bot — status")
    print("-" * 36)
    print(f"  dotenv installed : {_HAS_DOTENV}")
    print(f"  clob client lib  : {_HAS_CLOB}")
    print(f"  host             : {cfg.host}")
    print(f"  chain id         : {cfg.chain_id}")
    print(f"  private key      : {cfg.masked_key()}")
    print(f"  api key set      : {bool(cfg.api_key)}")
    print(f"  dry run          : {cfg.dry_run}")
    print(f"  target market    : {cfg.target_market or '<none / sample>'}")
    print(f"  order size       : {cfg.order_size}")
    print(f"  max position     : {cfg.max_position}")
    print(f"  connected (live) : {connected}")
    if not cfg.has_credentials:
        print()
        print("  NOTE: set POLYMARKET_PRIVATE_KEY in your .env to connect.")
    return 0


def cmd_markets(bot: PolymarketBot, limit: int) -> int:
    bot.connect()
    markets = bot.list_markets(limit=limit)
    if not markets:
        print("No markets returned.")
        return 1
    for i, m in enumerate(markets, 1):
        q = m.get("question", "<no question>") if isinstance(m, dict) else str(m)
        tid = m.get("token_id", "?") if isinstance(m, dict) else "?"
        print(f"  {i:>2}. {q}  [{tid}]")
    return 0


def cmd_book(bot: PolymarketBot, token_id: str) -> int:
    bot.connect()
    token = token_id or bot.config.target_market or _DEFAULT_SAMPLE_TOKEN
    book = bot.fetch_book(token)
    if book is None:
        print("Could not fetch order book.")
        return 1
    print(book.describe())
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    setup_logging(getattr(args, "verbose", False))
    config = load_config(getattr(args, "env_file", ".env"))

    # Apply CLI overrides where relevant.
    if getattr(args, "command", None) == "run":
        if args.max_iterations is not None:
            config.max_iterations = args.max_iterations
        if args.interval is not None:
            config.poll_interval = args.interval
        if args.live:
            config.dry_run = False
            LOG.warning("LIVE mode requested via --live: dry-run disabled!")

    bot = PolymarketBot(config)

    command = getattr(args, "command", None)
    if command == "status":
        return cmd_status(bot)
    if command == "markets":
        return cmd_markets(bot, args.limit)
    if command == "book":
        return cmd_book(bot, args.token_id)
    if command == "run":
        bot.connect()
        bot.run()
        return 0

    # No subcommand: print help.
    parser.print_help()
    print()
    print("Tip: start with `python 928818.py status`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
