"""
Builds a Discord embed per asset and keeps exactly ONE OI + Funding message
in the channel: each run posts the new message first and only then deletes
the previous one (see replace_message).
"""
import logging
import re
import time
from zoneinfo import ZoneInfo

import requests

import config
import storage

logger = logging.getLogger(__name__)

GREEN = 0x2ECC71
RED = 0xE74C3C


def _format_usd(value):
    if value is None:
        return "N/A"
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    return f"${value:,.2f}"


def _format_pct(value):
    if value is None:
        return "N/A"
    sign = "+" if value >= 0 else ""
    return f"{sign}{value:.2f}%"


def _format_rate(value):
    if value is None:
        return "N/A"
    sign = "+" if value >= 0 else ""
    return f"{sign}{value * 100:.4f}%"


def _tf_value(changes, timeframe, field):
    """Safely pull changes[timeframe][field], returning None if that
    timeframe isn't available yet."""
    if not changes or changes.get(timeframe) is None:
        return None
    return changes[timeframe].get(field)


# Regime thresholds: a change smaller than this (in percentage points) counts
# as "Flat" rather than Up/Down. Tune here if OI/price noise needs a wider band.
REGIME_PRICE_FLAT_PCT = 0.3
REGIME_OI_FLAT_PCT = 0.5

# Timeframes to try for the OI-change figure and the Regime line, longest
# first: a 24H move is more telling for "positioning" than 1H noise, and it's
# usually the first one with enough history anyway.
REGIME_TIMEFRAMES = ("24h", "4h", "1h")

# OI direction -> Price direction -> short, descriptive tag. Purely
# descriptive (never a trading signal): new longs/shorts entering, covering,
# liquidation/closing, or a quiet/building market.
_REGIME_TAGS = {
    ("Up", "Up"): "New Longs Entering",
    ("Up", "Flat"): "Positioning Build-up",
    ("Up", "Down"): "New Shorts Entering",
    ("Flat", "Up"): "Short Covering / Low Conviction",
    ("Flat", "Flat"): "Quiet Market",
    ("Flat", "Down"): "Long Covering / Low Conviction",
    ("Down", "Up"): "Short Covering",
    ("Down", "Flat"): "Position Unwind",
    ("Down", "Down"): "Long Liquidation / Closing",
}


def _direction(value, flat_threshold):
    if value > flat_threshold:
        return "Up"
    if value < -flat_threshold:
        return "Down"
    return "Flat"


def _pick_regime_timeframe(changes):
    """First timeframe (24h -> 4h -> 1h) where BOTH oi_pct and price_pct are
    available, so the two halves of the regime always describe the same
    window. None if no timeframe has both yet."""
    for tf in REGIME_TIMEFRAMES:
        if _tf_value(changes, tf, "oi_pct") is not None and _tf_value(changes, tf, "price_pct") is not None:
            return tf
    return None


def _regime_line(changes):
    tf = _pick_regime_timeframe(changes)
    if tf is None:
        return "N/A (belum cukup histori)"
    oi_dir = _direction(changes[tf]["oi_pct"], REGIME_OI_FLAT_PCT)
    price_dir = _direction(changes[tf]["price_pct"], REGIME_PRICE_FLAT_PCT)
    tag = _REGIME_TAGS[(oi_dir, price_dir)]
    return f"OI {oi_dir} + Price {price_dir} ({tag})"


def _funding_side(funding_rate):
    if funding_rate > 0:
        return "Longs pay Shorts"
    if funding_rate < 0:
        return "Shorts pay Longs"
    return "Neutral"


def build_embed(label, data, changes, now_utc):
    """data: dict from exchanges.get_market_data, or None if every exchange
    failed. changes: dict from storage.compute_changes, or None."""
    local_time = now_utc.astimezone(ZoneInfo(config.DISPLAY_TIMEZONE))
    timestamp_str = local_time.strftime("%d %b %Y • %H:%M WIB")

    if data is None:
        return {
            "title": f"⚠️ {label} PERPETUAL MARKET DATA",
            "description": (
                "Semua sumber data (Bybit, OKX, Binance) gagal diambil untuk "
                "update ini. Tidak ada angka yang dikirim supaya tidak "
                "menampilkan data palsu -- cek log run ini di GitHub Actions."
            ),
            "color": RED,
            "footer": {"text": f"Updated: {timestamp_str}"},
        }

    # OI change: same "longest available first" timeframe as the Regime line,
    # so the two lines are always consistent with each other.
    oi_tf = _pick_regime_timeframe(changes) or next(
        (tf for tf in REGIME_TIMEFRAMES if _tf_value(changes, tf, "oi_pct") is not None), None)
    oi_change = (f"{oi_tf.upper()}: {_format_pct(_tf_value(changes, oi_tf, 'oi_pct'))}"
                if oi_tf else "N/A")

    symbol = data.get("symbol") or label
    header = f"{symbol} ({data['exchange']}) • ${data['price']:,.2f}"
    divider = "─" * 40
    body = "\n".join([
        header,
        divider,
        f"{'Open Interest':<14}: {_format_usd(data['open_interest_usd'])} ({oi_change})",
        f"{'Funding Rate':<14}: {_format_rate(data['funding_rate'])} ({_funding_side(data['funding_rate'])})",
        f"{'Regime':<14}: {_regime_line(changes)}",
        divider,
        timestamp_str,
    ])

    color = GREEN if data["funding_rate"] >= 0 else RED

    return {
        "color": color,
        "description": f"```\n{body}\n```",
    }


def _redact(text):
    """The webhook token is a secret, and requests' error messages contain the
    full URL path. Never let it reach the logs (Actions logs can be public)."""
    text = str(text)
    token = (config.DISCORD_WEBHOOK_URL or "").rstrip("/").rsplit("/", 1)[-1]
    return text.replace(token, "***") if len(token) >= 8 else text


def _webhook_id(url):
    match = re.search(r"/webhooks/(\d+)/", url or "")
    return match.group(1) if match else None


def _retry_after(response, default):
    """Seconds to wait after HTTP 429: Discord puts retry_after in the JSON
    body; a Retry-After header is the fallback. Capped at 60s."""
    value = None
    try:
        value = response.json().get("retry_after")
    except (ValueError, AttributeError):
        pass
    if value is None:
        value = response.headers.get("Retry-After")
    try:
        return min(max(float(value), 0.0), 60.0)
    except (TypeError, ValueError):
        return default


def post_message(embeds):
    """Post a NEW message and return its id, or None if it was not (surely) posted.

    ?wait=true makes Discord return the created message -- the only way to
    learn its id. We retry only when we KNOW nothing was posted (HTTP 429, or
    the connection could not even be opened). Anything ambiguous (read timeout,
    HTTP 5xx) is NOT retried: a retry could create a second message whose id
    we would never learn. The next scheduled run is the retry.
    """
    if not config.DISCORD_WEBHOOK_URL:
        raise RuntimeError("DISCORD_WEBHOOK_URL is not set")

    payload = {"embeds": embeds}
    for attempt in range(1, config.MAX_RETRIES_PER_EXCHANGE + 1):
        wait = config.RETRY_BACKOFF_SECONDS * attempt
        try:
            response = requests.post(
                config.DISCORD_WEBHOOK_URL,
                params={"wait": "true"},
                json=payload,
                timeout=config.REQUEST_TIMEOUT_SECONDS,
            )
        except requests.exceptions.ConnectTimeout as exc:
            logger.warning("Could not connect to Discord (attempt %d): %s", attempt, _redact(exc))
            time.sleep(wait)
            continue
        except requests.exceptions.RequestException as exc:
            logger.error(
                "Webhook request failed; NOT retrying because the message may "
                "already have been posted: %s", _redact(exc))
            return None

        if response.status_code == 429:
            delay = _retry_after(response, wait)
            logger.warning("Discord rate limited, waiting %.1fs", delay)
            time.sleep(delay)
            continue

        if response.status_code == 200:
            try:
                message_id = str(response.json().get("id"))
            except (ValueError, AttributeError):
                message_id = None
            if storage.valid_message_id(message_id):
                logger.info("New message posted (id %s).", message_id)
                return message_id
            logger.error("Discord answered 200 but no usable message id; cannot track it.")
            return None

        logger.error("Webhook rejected the message: HTTP %s %s (not retried)",
                     response.status_code, _redact(response.text[:200]))
        return None

    logger.error("Webhook failed after %d attempts (rate limit / connection).",
                 config.MAX_RETRIES_PER_EXCHANGE)
    return None


def delete_message(message_id):
    """Delete one message this bot posted. True when it is gone (404 counts:
    the goal "not in the channel" is already met), False when it may remain.

    Discord's webhook-delete endpoint only removes messages created by that
    same webhook, and we only ever pass ids from our own state file, so no
    other message in the channel can be touched. DELETE is idempotent, so
    retrying is safe.
    """
    if not storage.valid_message_id(message_id):
        logger.warning("Ignoring invalid message id in state: %r", message_id)
        return True
    url = f"{config.DISCORD_WEBHOOK_URL.rstrip('/')}/messages/{message_id}"
    for attempt in range(1, config.MAX_RETRIES_PER_EXCHANGE + 1):
        wait = config.RETRY_BACKOFF_SECONDS * attempt
        try:
            response = requests.delete(url, timeout=config.REQUEST_TIMEOUT_SECONDS)
        except requests.exceptions.RequestException as exc:
            logger.warning("Delete request error (attempt %d): %s", attempt, _redact(exc))
            time.sleep(wait)
            continue
        if response.status_code in (200, 204, 404):
            return True
        if response.status_code == 429:
            time.sleep(_retry_after(response, wait))
            continue
        if response.status_code >= 500:
            logger.warning("Delete attempt %d failed: HTTP %s", attempt, response.status_code)
            time.sleep(wait)
            continue
        logger.warning("Could not delete message %s: HTTP %s (will retry next run)",
                       message_id, response.status_code)
        return False
    logger.warning("Could not delete message %s after retries (will retry next run)", message_id)
    return False


def replace_message(embeds):
    """Post the new OI + Funding message, then remove the previous one.

    Order is what keeps the channel from ever being empty:
      1. post the NEW message first. If that fails, nothing else happens and
         the old message stays exactly as it was.
      2. record the new id (and the old one as "pending delete") on disk BEFORE
         deleting anything, so a crash between steps can't lose track of a message.
      3. delete the old message(s); any that fail stay in pending_delete and
         are retried next run.
    Returns True when the new message was posted.
    """
    webhook_id = _webhook_id(config.DISCORD_WEBHOOK_URL)
    state = storage.load_message_state()
    if state["webhook_id"] and state["webhook_id"] != webhook_id:
        logger.warning("The webhook changed since the last run; messages posted by the "
                       "old webhook cannot be deleted through the new one. Forgetting them.")
        state = {"webhook_id": None, "current": None, "pending_delete": []}

    new_id = post_message(embeds)
    if new_id is None:
        return False  # old message untouched, state untouched

    to_delete = list(state["pending_delete"])
    if state["current"]:
        to_delete.append(state["current"])
    to_delete = [i for i in dict.fromkeys(to_delete) if i != new_id]
    to_delete = to_delete[-config.MAX_PENDING_DELETES:]

    new_state = {"webhook_id": webhook_id, "current": new_id, "pending_delete": to_delete}
    try:
        storage.save_message_state(new_state)
    except OSError as exc:
        # Without a saved id we must not delete the old one: it is the only
        # message we still know about.
        logger.error("Could not save message state (%s); skipping deletion of the old message.", exc)
        return True

    remaining = [i for i in to_delete if not delete_message(i)]
    if remaining != to_delete:
        new_state["pending_delete"] = remaining
        try:
            storage.save_message_state(new_state)
        except OSError as exc:
            logger.error("Could not update message state after deleting (%s)", exc)
    if remaining:
        logger.warning("%d old message(s) still pending deletion.", len(remaining))
    return True
