"""
Adapters for fetching perpetual-futures market data (price, open interest,
funding rate) from public exchange APIs. None of these endpoints need an
API key.

Order of attempts (see FALLBACK_CHAIN / get_market_data): Bybit -> OKX ->
Binance.

Why this order, and why Binance is last:
Binance's futures API (fapi.binance.com) is documented to return
HTTP 451 "Unavailable For Legal Reasons" from many cloud/datacenter IP
ranges -- including GitHub Actions runners -- because Binance geo-blocks
certain locations at the network level, independent of whether the request
itself is valid. This is a known, widely reported issue (not specific to
this bot), so relying on Binance alone from GitHub Actions is risky.
Bybit and OKX don't carry that same widely-documented blanket restriction,
so they're tried first. Binance is kept as a last-resort fallback in case
it happens to work from the runner handling a given run.

To add another fallback exchange later: write a function with the same
return shape as the ones below (a dict with exchange/price/
open_interest_usd/funding_rate), then add it to FALLBACK_CHAIN.
"""
import logging
import math
import time

import requests

import config

logger = logging.getLogger(__name__)


class ExchangeError(Exception):
    """Raised when an exchange adapter can't produce valid data."""


def _get_json(url, params=None):
    """GET a URL and return parsed JSON, with timeout + retry + backoff.

    Raises ExchangeError if every attempt fails.
    """
    last_error = None
    for attempt in range(1, config.MAX_RETRIES_PER_EXCHANGE + 1):
        try:
            response = requests.get(
                url, params=params, timeout=config.REQUEST_TIMEOUT_SECONDS
            )
        except requests.exceptions.RequestException as exc:
            last_error = exc
            logger.warning("Request error (attempt %d) on %s: %s", attempt, url, exc)
            time.sleep(config.RETRY_BACKOFF_SECONDS * attempt)
            continue

        if response.status_code == 429:
            retry_after = float(
                response.headers.get("Retry-After", config.RETRY_BACKOFF_SECONDS * attempt)
            )
            logger.warning("Rate limited (429) on %s, waiting %.1fs", url, retry_after)
            time.sleep(retry_after)
            continue

        if response.status_code != 200:
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
            logger.warning("Bad status (attempt %d) on %s: %s", attempt, url, last_error)
            time.sleep(config.RETRY_BACKOFF_SECONDS * attempt)
            continue

        try:
            return response.json()
        except ValueError as exc:
            last_error = exc
            logger.warning("Invalid JSON (attempt %d) on %s: %s", attempt, url, exc)
            time.sleep(config.RETRY_BACKOFF_SECONDS * attempt)

    raise ExchangeError(
        f"All {config.MAX_RETRIES_PER_EXCHANGE} attempts failed for {url}: {last_error}"
    )


def fetch_bybit(asset):
    """Bybit v5 public API. One call gives price + OI + funding rate.
    Docs: https://bybit-exchange.github.io/docs/v5/market/tickers
    """
    data = _get_json(
        "https://api.bybit.com/v5/market/tickers",
        params={"category": "linear", "symbol": asset["bybit_symbol"]},
    )

    if data.get("retCode") != 0:
        raise ExchangeError(f"Bybit retCode={data.get('retCode')}: {data.get('retMsg')}")

    rows = data.get("result", {}).get("list", [])
    if not rows:
        raise ExchangeError("Bybit returned an empty ticker list")

    row = rows[0]
    try:
        return {
            "exchange": "Bybit",
            "symbol": asset["bybit_symbol"],
            "price": float(row["lastPrice"]),
            "open_interest_usd": float(row["openInterestValue"]),
            "funding_rate": float(row["fundingRate"]),
        }
    except (KeyError, ValueError, TypeError) as exc:
        raise ExchangeError(f"Bybit response missing/invalid fields: {exc}")


def fetch_okx(asset):
    """OKX v5 public API. Needs 3 calls (ticker, open interest, funding rate).
    Docs: https://www.okx.com/docs-v5/en/#public-data-rest-api
    """
    inst_id = asset["okx_inst_id"]

    ticker = _get_json("https://www.okx.com/api/v5/market/ticker", params={"instId": inst_id})
    oi = _get_json("https://www.okx.com/api/v5/public/open-interest", params={"instId": inst_id})
    funding = _get_json("https://www.okx.com/api/v5/public/funding-rate", params={"instId": inst_id})

    for name, payload in (("ticker", ticker), ("open-interest", oi), ("funding-rate", funding)):
        if payload.get("code") != "0":
            raise ExchangeError(f"OKX {name} code={payload.get('code')}: {payload.get('msg')}")

    try:
        price = float(ticker["data"][0]["last"])
        oi_in_coin = float(oi["data"][0]["oiCcy"])
        funding_rate = float(funding["data"][0]["fundingRate"])
        return {
            "exchange": "OKX",
            "symbol": asset["okx_inst_id"],
            "price": price,
            # OKX's public open-interest endpoint reports OI in the
            # underlying coin (oiCcy), not USD, so it's converted here
            # using the price from the same snapshot.
            "open_interest_usd": oi_in_coin * price,
            "funding_rate": funding_rate,
        }
    except (KeyError, IndexError, ValueError, TypeError) as exc:
        raise ExchangeError(f"OKX response missing/invalid fields: {exc}")


def fetch_binance(asset):
    """Binance USD-M Futures public API. Needs 2 calls.
    Docs: https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data
    See the module docstring for why this is tried last.
    """
    symbol = asset["binance_symbol"]

    premium = _get_json(
        "https://fapi.binance.com/fapi/v1/premiumIndex", params={"symbol": symbol}
    )
    oi = _get_json(
        "https://fapi.binance.com/fapi/v1/openInterest", params={"symbol": symbol}
    )

    try:
        price = float(premium["markPrice"])
        oi_in_coin = float(oi["openInterest"])
        funding_rate = float(premium["lastFundingRate"])
        return {
            "exchange": "Binance",
            "symbol": asset["binance_symbol"],
            "price": price,
            "open_interest_usd": oi_in_coin * price,
            "funding_rate": funding_rate,
        }
    except (KeyError, ValueError, TypeError) as exc:
        raise ExchangeError(f"Binance response missing/invalid fields: {exc}")


# Order matters -- see module docstring.
FALLBACK_CHAIN = [fetch_bybit, fetch_okx, fetch_binance]


MAX_ABS_FUNDING_RATE = 0.1  # 10% per funding interval: far beyond anything real


def validate_market_data(data):
    """Reject values that must never be posted (and must never replace the
    previous Discord message): NaN/inf, non-positive price or OI, absurd
    funding. Raises ExchangeError so get_market_data tries the next exchange."""
    name = data.get("exchange", "?")
    for key in ("price", "open_interest_usd", "funding_rate"):
        value = data.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ExchangeError(f"{name}: {key} is not a finite number ({value!r})")
    if data["price"] <= 0 or data["open_interest_usd"] <= 0:
        raise ExchangeError(f"{name}: non-positive price/open interest")
    if abs(data["funding_rate"]) > MAX_ABS_FUNDING_RATE:
        raise ExchangeError(f"{name}: implausible funding rate {data['funding_rate']!r}")


def get_market_data(asset):
    """Try each exchange in FALLBACK_CHAIN until one succeeds.

    Returns a dict: {"exchange", "price", "open_interest_usd", "funding_rate"}
    Raises ExchangeError if every exchange in the chain fails.
    """
    errors = []
    for fetch_fn in FALLBACK_CHAIN:
        try:
            result = fetch_fn(asset)
            validate_market_data(result)
            logger.info("%s: got data from %s", asset["label"], result["exchange"])
            return result
        except ExchangeError as exc:
            logger.warning("%s: %s failed (%s)", asset["label"], fetch_fn.__name__, exc)
            errors.append(f"{fetch_fn.__name__}: {exc}")

    raise ExchangeError(f"All exchanges failed for {asset['label']}: " + " | ".join(errors))
